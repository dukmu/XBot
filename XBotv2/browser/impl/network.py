"""Live search, bounded HTTP retrieval, and URL safety."""

from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import socket
import ssl
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from os import environ
from time import monotonic
from typing import Literal
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit
from urllib.request import getproxies, proxy_bypass
import httpx

from XBotv2.browser.api.models import NetworkPolicy
from XBotv2.core.api.runtime_logging import DEFAULT_RUNTIME_LOG
from XBotv2.core.api.tools import ToolFailed, ToolOutcome, failed_text, succeeded_text


_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_TEXT_TYPES = ("text/", "application/json", "application/xml")
_PROXY_HEADER_LIMIT = 64 * 1024
_PROXY_COPY_SIZE = 64 * 1024
log = DEFAULT_RUNTIME_LOG.bind("browser")
NetworkAuthorizer = Callable[[], Awaitable[str | None]]


async def _blocking_io(function, *args, **kwargs):
    worker = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError as cancelled:
        # DNS/search/extraction workers cannot be stopped by cancelling await.
        while not worker.done():
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not worker.cancelled() and worker.exception() is not None:
            cancelled.add_note(f"Browser worker failed during cancellation: {worker.exception()!r}")
        raise


@dataclass(frozen=True, slots=True)
class CheckedUrl:
    request_url: str
    connection_url: str
    host_header: str
    tls_server_name: str


@dataclass(slots=True)
class FetchProgress:
    host: str | None = None
    route: str | None = None
    status: int | None = None
    stage: str = "resolve"


class DestinationBlocked(ValueError):
    """DNS or a literal address resolved outside the permitted network."""


class ProxyTunnelRejected(Exception):
    def __init__(self, status: int | None):
        self.status = status


class FetchRejected(ValueError):
    """A bounded, user-facing rejection during a download."""


async def validate_url(url: str, policy: NetworkPolicy) -> CheckedUrl:
    """Validate a URL and pin its connection to the checked DNS answer."""
    request_url = url.strip()
    parsed = urlsplit(request_url)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError("URL scheme must be http or https")
    if not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("URL must contain a hostname and no credentials")

    hostname = parsed.hostname.encode("idna").decode("ascii")
    port = parsed.port
    port_suffix = f":{port}" if port is not None else ""
    header_host = f"[{hostname}]" if ":" in hostname else hostname
    host_header = f"{header_host}{port_suffix}"
    try:
        addresses = {ipaddress.ip_address(hostname)}
    except ValueError:
        addresses = await _blocking_io(_resolve_addresses, hostname)
    if not addresses:
        raise ValueError("URL hostname has no resolved addresses")
    if not policy.private_access and any(
        not address.is_global for address in addresses
    ):
        raise DestinationBlocked("Private, local, or non-routable destinations are blocked")

    # Resolve once, validate every answer, and connect to one of those exact
    # addresses. The original authority remains on the HTTP/TLS request.
    address = min(addresses, key=lambda item: (item.version, int(item)))
    connection_host = f"[{address.compressed}]" if address.version == 6 else str(address)
    connection_url = urlunsplit((
        parsed.scheme,
        f"{connection_host}{port_suffix}",
        parsed.path,
        parsed.query,
        parsed.fragment,
    ))
    return CheckedUrl(
        request_url=request_url,
        connection_url=connection_url,
        host_header=host_header,
        tls_server_name=hostname,
    )


async def _connect_proxy(proxy: str, host: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    upstream = urlsplit(proxy)
    tls = upstream.scheme == "https"
    reader, writer = await asyncio.open_connection(
        upstream.hostname, upstream.port or (443 if tls else 80),
        ssl=ssl.create_default_context() if tls else None,
    )
    try:
        authority = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
        headers = [f"CONNECT {authority} HTTP/1.1", f"Host: {authority}"]
        if upstream.username is not None:
            credentials = f"{unquote(upstream.username)}:{unquote(upstream.password or '')}"
            token = base64.b64encode(credentials.encode()).decode("ascii")
            headers.append(f"Proxy-Authorization: Basic {token}")
        writer.write(("\r\n".join(headers) + "\r\n\r\n").encode("ascii"))
        await writer.drain()
        status_line = (await reader.readuntil(b"\r\n\r\n")).split(b"\r\n", 1)[0]
        status = status_line.split(b" ", 2)
        code = int(status[1]) if len(status) >= 2 and status[1].isdigit() else None
        if code != 200:
            raise ProxyTunnelRejected(code)
        return reader, writer
    except BaseException:
        writer.close()
        raise


async def _allow_network() -> None:
    return None


class BrowserProxy:
    """Pin Chromium's HTTP and HTTPS connections to policy-checked DNS."""

    def __init__(
        self, policy: NetworkPolicy, *, authorize_network: NetworkAuthorizer, upstream_proxy: str | None = None,
    ) -> None:
        self._policy = policy
        self._authorize_network = authorize_network
        self._upstream_proxy = upstream_proxy
        self._server: asyncio.Server | None = None
        self._port: int | None = None
        self._writers: set[asyncio.StreamWriter] = set()
        self._requests: set[asyncio.Task] = set()
        self._closing = False

    async def start(self) -> str:
        if self._server is not None:
            raise RuntimeError("Browser proxy is already running")
        self._closing = False
        self._server = await asyncio.start_server(
            self._handle,
            host="127.0.0.1",
            port=0,
            limit=_PROXY_HEADER_LIMIT,
        )
        address = self._server.sockets[0].getsockname()
        self._port = address[1]
        return f"http://127.0.0.1:{self._port}"

    async def close(self) -> None:
        self._closing = True
        server = self._server
        self._server = None
        self._port = None
        if server is not None:
            server.close()
        for writer in tuple(self._writers):
            writer.close()
        if server is not None:
            await server.wait_closed()
        requests = [task for task in self._requests if task is not asyncio.current_task()]
        for task in requests:
            task.cancel()
        if requests:
            await asyncio.gather(*requests, return_exceptions=True)
        if self._writers:
            await asyncio.gather(
                *(writer.wait_closed() for writer in tuple(self._writers)),
                return_exceptions=True,
            )
        self._writers.clear()

    async def _handle(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        if self._closing:
            writer.close()
            await writer.wait_closed()
            return
        task = asyncio.current_task()
        self._requests.add(task)
        self._writers.add(writer)
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            if len(head) > _PROXY_HEADER_LIMIT:
                raise ValueError("Proxy request headers exceed the size limit")
            request_line, *header_lines = head[:-4].split(b"\r\n")
            method, target, version = request_line.decode("latin-1").split(" ", 2)
            headers = [self._parse_header(line) for line in header_lines]
            if method.upper() == "CONNECT":
                await self._tunnel(target, reader, writer)
            else:
                await self._forward_http(
                    method,
                    target,
                    version,
                    headers,
                    reader,
                    writer,
                )
        except ProxyTunnelRejected:
            await self._error_response(writer, 502, "Upstream proxy could not establish the connection")
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        except ValueError:
            # A policy denial must fail the navigation, not become a readable
            # HTTP page that BrowserSession could report as a successful open.
            pass
        except Exception as exc:
            log.warning("web.proxy.failed", error_type=type(exc).__name__)
            await self._error_response(writer, 502, "Browser network proxy failed")
        finally:
            self._requests.discard(task)
            self._writers.discard(writer)
            writer.close()
            try:
                await writer.wait_closed()
            except ConnectionError:
                pass

    async def _tunnel(
        self,
        authority: str,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
    ) -> None:
        _checked, remote_reader, remote_writer = await self._connect(
            f"https://{authority}/"
        )
        client_writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        await client_writer.drain()
        try:
            await asyncio.gather(
                self._pipe(client_reader, remote_writer),
                self._pipe(remote_reader, client_writer),
                return_exceptions=True,
            )
        finally:
            remote_writer.close()
            try:
                await remote_writer.wait_closed()
            except ConnectionError:
                pass

    async def _forward_http(
        self,
        method: str,
        target: str,
        version: str,
        headers: list[tuple[str, str]],
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
    ) -> None:
        checked, remote_reader, remote_writer = await self._connect(target)
        try:
            request = urlsplit(checked.request_url)
            path = request.path or "/"
            if request.query:
                path += f"?{request.query}"
            forwarded_headers = [
                (name, value)
                for name, value in headers
                if name.lower() not in {
                    "connection",
                    "host",
                    "keep-alive",
                    "proxy-authorization",
                    "proxy-connection",
                }
            ]
            forwarded_headers.extend([
                ("Host", checked.host_header),
                ("Connection", "close"),
            ])
            header = [f"{method} {path} {version}\r\n"]
            header.extend(f"{name}: {value}\r\n" for name, value in forwarded_headers)
            remote_writer.write(("".join(header) + "\r\n").encode("latin-1"))
            await remote_writer.drain()

            content_lengths = [
                value.strip()
                for name, value in headers
                if name.lower() == "content-length"
            ]
            transfer_encodings = [
                value.strip().lower()
                for name, value in headers
                if name.lower() == "transfer-encoding"
            ]
            if content_lengths and transfer_encodings:
                raise ValueError("Conflicting HTTP body framing headers")
            if content_lengths:
                lengths = {int(value) for value in content_lengths}
                if len(lengths) != 1 or next(iter(lengths)) < 0:
                    raise ValueError("Invalid HTTP Content-Length")
                await self._copy_exactly(
                    client_reader,
                    remote_writer,
                    next(iter(lengths)),
                )
            elif transfer_encodings:
                if transfer_encodings != ["chunked"]:
                    raise ValueError("Unsupported HTTP transfer encoding")
                await self._copy_chunked(client_reader, remote_writer)
            await remote_writer.drain()

            while chunk := await asyncio.wait_for(
                remote_reader.read(_PROXY_COPY_SIZE),
                timeout=self._policy.timeout,
            ):
                client_writer.write(chunk)
                await client_writer.drain()
        finally:
            remote_writer.close()
            try:
                await remote_writer.wait_closed()
            except ConnectionError:
                pass

    async def _connect(
        self,
        url: str,
    ) -> tuple[CheckedUrl, asyncio.StreamReader, asyncio.StreamWriter]:
        if denial := await self._authorize_network():
            raise ValueError(denial)
        checked = await validate_url(url, self._policy)
        target = urlsplit(checked.connection_url)
        port = target.port or (443 if target.scheme == "https" else 80)
        if port == self._port and ipaddress.ip_address(target.hostname).is_loopback:
            raise ValueError("Browser proxy cannot connect to itself")
        connect = (
            _connect_proxy(self._upstream_proxy, target.hostname, port) if self._upstream_proxy
            else asyncio.open_connection(target.hostname, port)
        )
        try:
            reader, writer = await asyncio.wait_for(connect, timeout=self._policy.timeout)
        except (OSError, ProxyTunnelRejected) as exc:
            if not self._upstream_proxy:
                raise
            status = exc.status if isinstance(exc, ProxyTunnelRejected) else None
            log.warning(
                "web.proxy.connect_failed", host=checked.tls_server_name,
                error_type=type(exc).__name__, upstream_status=status,
            )
            raise ProxyTunnelRejected(status) from exc
        return checked, reader, writer

    @staticmethod
    def _parse_header(line: bytes) -> tuple[str, str]:
        name, separator, value = line.decode("latin-1").partition(":")
        if not separator or not name.strip():
            raise ValueError("Malformed HTTP proxy header")
        return name.strip(), value.strip()

    @staticmethod
    async def _copy_exactly(
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        length: int,
    ) -> None:
        remaining = length
        while remaining:
            chunk = await reader.readexactly(min(remaining, _PROXY_COPY_SIZE))
            writer.write(chunk)
            remaining -= len(chunk)

    @classmethod
    async def _copy_chunked(
        cls,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        while True:
            line = await reader.readline()
            writer.write(line)
            size = int(line.split(b";", 1)[0].strip(), 16)
            if size == 0:
                while trailer := await reader.readline():
                    writer.write(trailer)
                    if trailer == b"\r\n":
                        break
                return
            await cls._copy_exactly(reader, writer, size + 2)

    @staticmethod
    async def _pipe(
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        while chunk := await reader.read(_PROXY_COPY_SIZE):
            writer.write(chunk)
            await writer.drain()
        if writer.can_write_eof():
            writer.write_eof()
            await writer.drain()

    @staticmethod
    async def _error_response(
        writer: asyncio.StreamWriter,
        status: int,
        message: str,
    ) -> None:
        body = message.encode("utf-8", errors="replace")
        response = (
            f"HTTP/1.1 {status} Error\r\n"
            "Connection: close\r\n"
            "Content-Type: text/plain; charset=utf-8\r\n"
            f"Content-Length: {len(body)}\r\n\r\n"
        ).encode("ascii") + body
        try:
            writer.write(response)
            await writer.drain()
        except ConnectionError:
            pass


class WebAccess:
    """Own the HTTP client used by read-only Web tools."""

    def __init__(self, policy: NetworkPolicy) -> None:
        self.policy = policy
        self._proxies = getproxies()
        self._clients: dict[str, httpx.AsyncClient] = {}
        self._bridges: dict[str, BrowserProxy] = {}
        self._client = self._new_client()
        self._proxy_lock = asyncio.Lock()

    def _new_client(self, proxy: str | None = None) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=self.policy.timeout, follow_redirects=False, proxy=proxy, trust_env=False,
            limits=httpx.Limits(max_keepalive_connections=0),
            headers={"User-Agent": "XBotv2/0.2 web research tool"},
        )

    def _proxy_for(self, url: str) -> str | None:
        parsed = urlsplit(url)
        if proxy_bypass(parsed.netloc):
            return None
        proxy = self._proxies.get("socks") or self._proxies.get(parsed.scheme) or self._proxies.get("all")
        if proxy and "://" not in proxy:
            return f"http://{proxy}"
        if proxy and proxy.startswith("socks://"):
            return "socks5://" + proxy.removeprefix("socks://")
        return proxy

    async def _fetch_client(self, checked: CheckedUrl) -> tuple[httpx.AsyncClient, str]:
        proxy = self._proxy_for(checked.request_url)
        if not proxy:
            return self._client, "direct"
        async with self._proxy_lock:
            if proxy not in self._clients:
                address = proxy
                if proxy.startswith(("http://", "https://")):
                    bridge = BrowserProxy(self.policy, authorize_network=_allow_network, upstream_proxy=proxy)
                    address = await bridge.start()
                    self._bridges[proxy] = bridge
                self._clients[proxy] = self._new_client(address)
            return self._clients[proxy], "http_proxy" if proxy in self._bridges else "socks_proxy"

    async def close(self) -> None:
        for client in [self._client, *self._clients.values()]:
            await client.aclose()
        for bridge in self._bridges.values():
            await bridge.close()

    async def search(
        self,
        query: str,
        *,
        max_results: int,
        freshness: Literal["day", "week", "month", "year"] | None,
        backend: str,
        region: str,
        safesearch: str,
    ) -> ToolOutcome:
        query = query.strip()
        if not query:
            return failed_text("invalid_query", "Search query must not be empty")
        if max_results < 1:
            return failed_text("invalid_arguments", "max_results must be positive")
        timelimit = {
            "day": "d",
            "week": "w",
            "month": "m",
            "year": "y",
        }.get(freshness)
        from ddgs import DDGS
        from ddgs.engines import ENGINES
        from ddgs.exceptions import DDGSException, TimeoutException

        aliases = {"bing": "yahoo", "all": "auto"}
        names = (name.strip() for name in backend.split(","))
        sources = list(dict.fromkeys(aliases.get(name, name) for name in names))
        invalid = set(sources) - {*ENGINES["text"], "auto"}
        if invalid:
            return failed_text("invalid_search_source", f"Unknown search source: {', '.join(sorted(invalid))}")
        # Yahoo's DDGS adapter has no region or SafeSearch control.
        if "yahoo" in sources and (region != "wt-wt" or safesearch == "strict"):
            log.debug("web.search.source_skipped", source="yahoo", reason="unsupported_filters", region=region)
            sources = [name for name in sources if name != "yahoo"]
        if not sources:
            return failed_text("unsupported_search_filters", "The selected source cannot apply this region or strict SafeSearch.")
        started = monotonic()
        source = sources[0]
        failures: list[str] = []
        try:
            async with asyncio.timeout(self.policy.timeout):
                timeout = max(1, int(self.policy.timeout / len(sources)))
                for source in sources:
                    engine = ENGINES["text"].get(source)
                    proxy = self._proxy_for(engine.search_url if engine else "https://search.yahoo.com")
                    attempt = log.bind(
                        source=source,
                        region=region,
                        proxy_configured=bool(proxy or environ.get("DDGS_PROXY")),
                    )
                    attempt_started = monotonic()
                    try:
                        results = await _blocking_io(
                            DDGS(timeout=timeout, proxy=proxy).text,
                            query, region=region, safesearch=safesearch,
                            timelimit=timelimit, max_results=max_results, backend=source,
                        )
                    except Exception as exc:
                        detail = exc.args[0] if exc.args else None
                        if isinstance(exc, TimeoutException):
                            failure = "timeout"
                        elif isinstance(exc, DDGSException):
                            failure = type(detail).__name__ if isinstance(detail, Exception) else "no_results"
                        else:
                            failure = type(exc).__name__
                    else:
                        lines = self._search_results(results)
                        if lines:
                            attempt.info(
                                "web.search.completed", results=len(lines),
                                duration_ms=int((monotonic() - started) * 1000),
                            )
                            return succeeded_text("\n".join([f"[Untrusted Web search results via {source}]", *lines]))
                        failure = "no_usable_results"
                    failures.append(failure)
                    attempt.info(
                        "web.search.source_failed", reason=failure,
                        duration_ms=int((monotonic() - attempt_started) * 1000),
                    )
        except TimeoutError:
            log.warning(
                "web.search.failed", source=source, region=region, reason="timeout",
                duration_ms=int((monotonic() - started) * 1000),
            )
            return failed_text("search_timeout", "Web search exceeded the configured timeout.")
        except Exception as exc:
            log.warning(
                "web.search.failed", source=source, region=region, reason=type(exc).__name__,
                duration_ms=int((monotonic() - started) * 1000),
            )
            return failed_text("search_failed", f"Search source {source} failed.")
        log.warning(
            "web.search.exhausted", sources=sources, reasons=failures, region=region,
            duration_ms=int((monotonic() - started) * 1000),
        )
        if failures and all(failure == "timeout" for failure in failures):
            return failed_text("search_timeout", "All selected search sources timed out.")
        if any(failure not in {"no_results", "no_usable_results"} for failure in failures):
            return failed_text("search_failed", f"Search sources could not return results: {', '.join(sources)}.")
        return failed_text("search_no_results", f"No usable results from {', '.join(sources)}.")

    @staticmethod
    def _search_results(results: list[dict]) -> list[str]:
        lines = []
        seen: set[str] = set()
        for item in results:
            if not isinstance(item, dict):
                continue
            url = item.get("href") or item.get("url")
            if not isinstance(url, str) or not url.startswith(("http://", "https://")) or url in seen:
                continue
            seen.add(url)
            date = f" ({item['date']})" if item.get("date") else ""
            title = item.get("title") or ""
            snippet = item.get("body") or item.get("snippet") or ""
            lines.append(f"{len(seen)}. {title}{date}\n   URL: {url}\n   {snippet}")
        return lines

    async def fetch(
        self, url: str, *, authorize_redirect: Callable[[str], Awaitable[str | None]] | None = None,
    ) -> ToolOutcome:
        started = monotonic()
        progress = FetchProgress()

        def reject(code: str, message: str, *, error_type: str | None = None) -> ToolFailed:
            log.warning(
                "web.fetch.failed", host=progress.host, route=progress.route, status=progress.status,
                stage=progress.stage, reason=code, error_type=error_type,
                duration_ms=int((monotonic() - started) * 1000),
            )
            return failed_text(code, message)

        try:
            final_url, response, body = await self._download(url, progress, authorize_redirect=authorize_redirect)
            progress.stage = "extract"
            content_type = response.headers.get("content-type", "").split(";", 1)[0]
            if content_type == "text/html" or not content_type:
                content, metadata = await _blocking_io(
                    _extract_html, body, final_url
                )
            elif content_type.startswith(_TEXT_TYPES):
                content = _decode(body, response.encoding)
                metadata = {}
                if content_type == "application/json":
                    try:
                        content = json.dumps(
                            json.loads(content), ensure_ascii=False, indent=2
                        )
                    except json.JSONDecodeError:
                        pass
            else:
                return reject(
                    "unsupported_content_type",
                    f"Unsupported Web content type: {content_type or 'unknown'}",
                )
        except DestinationBlocked as exc:
            return reject(
                "web_destination_blocked",
                f"{exc}. Use a public source whose DNS resolves to public addresses. Report this if the site should be public.",
            )
        except httpx.HTTPStatusError as exc:
            return reject("web_http_status", f"Web server returned HTTP {exc.response.status_code}.")
        except httpx.TimeoutException:
            return reject("web_timeout", "The Web server did not respond before the request timeout.")
        except httpx.ProxyError:
            return reject("web_proxy_error", "The inherited proxy could not establish the connection.")
        except socket.gaierror:
            return reject("web_dns_error", "The destination hostname could not be resolved.")
        except PermissionError as exc:
            return reject("network_disabled", str(exc))
        except FetchRejected as exc:
            return reject("fetch_failed", str(exc))
        except Exception as exc:
            return reject("fetch_failed", "Web fetch could not complete.", error_type=type(exc).__name__)
        if not content.strip():
            return reject("empty_content", "The page contained no readable text")
        log.info(
            "web.fetch.completed", host=progress.host, route=progress.route, status=progress.status, bytes=len(body),
            duration_ms=int((monotonic() - started) * 1000),
        )
        data = {
            "url": final_url,
            "status": response.status_code,
            "content_type": content_type or "text/html",
            "untrusted": True,
            **metadata,
        }
        return succeeded_text(
            f"[Untrusted content fetched from {final_url}]\n\n{content.strip()}\n\n{json.dumps(data, ensure_ascii=False)}",
        )

    async def _download(
        self, url: str, progress: FetchProgress, *, authorize_redirect: Callable[[str], Awaitable[str | None]] | None,
    ) -> tuple[str, httpx.Response, bytes]:
        for hop in range(6):
            progress.stage = "resolve"
            progress.host = urlsplit(url).hostname
            progress.route = None
            progress.status = None
            current = await validate_url(url, self.policy)
            progress.stage = "connect"
            client, route = await self._fetch_client(current)
            progress.route = route
            log.debug("web.fetch.request", host=current.tls_server_name, route=route, hop=hop)
            async with client.stream(
                "GET",
                current.request_url if route == "http_proxy" else current.connection_url,
                headers={"Host": current.host_header},
                extensions={"sni_hostname": current.tls_server_name},
            ) as response:
                progress.status = response.status_code
                if response.status_code in _REDIRECT_STATUSES:
                    progress.stage = "redirect"
                    location = response.headers.get("location")
                    if not location:
                        raise FetchRejected("Redirect response has no Location header")
                    url = urljoin(current.request_url, location)
                    if authorize_redirect is not None:
                        if denial := await authorize_redirect(url):
                            raise PermissionError(denial)
                    continue
                progress.stage = "read"
                response.raise_for_status()
                expected = int(response.headers.get("content-length") or 0)
                if expected > self.policy.max_bytes:
                    raise FetchRejected("Response exceeds the configured size limit")
                chunks: list[bytes] = []
                size = 0
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > self.policy.max_bytes:
                        raise FetchRejected("Response exceeds the configured size limit")
                    chunks.append(chunk)
                return current.request_url, response, b"".join(chunks)
        raise FetchRejected("Too many redirects")


def _resolve_addresses(hostname: str) -> set[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    records = socket.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
    return {ipaddress.ip_address(record[4][0]) for record in records}


def _decode(content: bytes, encoding: str | None) -> str:
    return content.decode(encoding or "utf-8", errors="replace")


def _extract_html(content: bytes, url: str) -> tuple[str, dict[str, str]]:
    import trafilatura

    html = trafilatura.load_html(content)
    extracted = trafilatura.extract(
        html,
        url=url,
        output_format="markdown",
        include_links=True,
        include_tables=True,
    ) or ""
    metadata = trafilatura.extract_metadata(html, default_url=url)
    values = {
        "title": getattr(metadata, "title", None),
        "author": getattr(metadata, "author", None),
        "date": getattr(metadata, "date", None),
        "site_name": getattr(metadata, "sitename", None),
    }
    return extracted, {key: value for key, value in values.items() if value}


def network_disabled(reason: str) -> ToolFailed:
    return failed_text("network_disabled", reason)
