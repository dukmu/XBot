"""Static Web client and same-origin API proxy."""

from __future__ import annotations

import mimetypes
from contextlib import asynccontextmanager
from http.cookiejar import CookieJar, DefaultCookiePolicy
from pathlib import Path

import httpx
from anyio import CancelScope
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, StreamingResponse
from starlette.datastructures import Headers
from starlette.types import Receive, Scope, Send

_HOP_BY_HOP = {
    b"connection", b"keep-alive", b"proxy-authenticate", b"proxy-authorization",
    b"proxy-connection", b"te", b"trailer", b"trailers", b"transfer-encoding", b"upgrade",
}
_PROXY_METHODS = ["DELETE", "GET", "HEAD", "OPTIONS", "PATCH", "POST", "PUT"]


def create_web_app(
    static_root: Path, *, api_url: str, uds_path: str | None = None,
) -> FastAPI:
    """Create the local Web app backed by an HTTP or UDS XBot API."""
    static_root = static_root.resolve()
    index_path = static_root / "index.html"
    if not index_path.is_file() or not (static_root / "assets").is_dir():
        raise FileNotFoundError(f"Compiled Web client not found at {static_root}")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        transport = httpx.AsyncHTTPTransport(uds=uds_path) if uds_path else None
        # Browser credentials belong to the incoming request, never the shared pool.
        cookies = CookieJar(DefaultCookiePolicy(allowed_domains=[]))
        async with httpx.AsyncClient(
            base_url=api_url, transport=transport, timeout=None, cookies=cookies,
        ) as client:
            app.state.upstream = client
            yield

    app = FastAPI(title="XBot Web", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    @app.api_route("/api/{path:path}", methods=_PROXY_METHODS)
    async def proxy_api(path: str, request: Request) -> StreamingResponse:
        client = request.app.state.upstream
        body = request.stream() if (
            request.method not in {"GET", "HEAD"}
            or "content-length" in request.headers
            or "transfer-encoding" in request.headers
        ) else None
        upstream = client.build_request(
            request.method, f"/{path}", params=request.query_params.multi_items(),
            headers=_forward_headers(request.headers, {b"host"}), content=body,
        )
        return _UpstreamResponse(await client.send(upstream, stream=True))

    @app.api_route("/{path:path}", methods=["GET", "HEAD"], include_in_schema=False)
    async def web_route(path: str) -> FileResponse:
        candidate = (static_root / path).resolve()
        if not candidate.is_relative_to(static_root) or not candidate.is_file():
            candidate = index_path
        cache = "no-cache" if candidate == index_path else "public, max-age=31536000, immutable"
        media_type = mimetypes.guess_type(candidate.name)[0] or "application/octet-stream"
        return FileResponse(candidate, media_type=media_type, headers={"Cache-Control": cache})

    return app


def _forward_headers(headers: Headers | httpx.Headers, remove: set[bytes]) -> list[tuple[bytes, bytes]]:
    fields = [(name.lower(), value) for name, value in headers.raw]
    excluded = _HOP_BY_HOP | remove
    for name, value in fields:
        if name == b"connection":
            excluded.update(part.strip().lower() for part in value.split(b","))
    return [(name, value) for name, value in fields if name not in excluded]


class _UpstreamResponse(StreamingResponse):
    def __init__(self, response: httpx.Response) -> None:
        super().__init__(response.aiter_raw(), status_code=response.status_code)
        self.raw_headers = _forward_headers(response.headers, {b"date", b"server"})
        self._response = response

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            with CancelScope(shield=True):
                await self._response.aclose()


__all__ = ["create_web_app"]
