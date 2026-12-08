"""Command-line entry point for the XBot runtime and clients."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from threading import Thread
from time import monotonic
from traceback import format_exception_only

from XBotv2 import __version__


_COMMANDS = {"serve", "tui", "web", "once", "acp", "session"}
_WEB_STATIC_ROOT = Path(__file__).resolve().parent / "web_dist"
# $HOME/.local/state/xbotv2 is the default state dir on Linux
# on Windows, it will be %LOCALAPPDATA%\xbotv2\state
if sys.platform == "win32":
    _DEFAULT_STATE_DIR = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / "xbotv2" / "state"
else:
    _DEFAULT_STATE_DIR = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state")) / "xbotv2" / "state"


def _env(name: str, default: str | None = None) -> str | None:
    """Read one XBot environment setting."""
    return os.environ.get(f"XBOT_{name}", default)


def _default_data_dir() -> str:
    """Runtime data root: ``~/.xbot`` (XDG-style home directory).

    Sessions and memory live here by default; ``XBOT_DATA_DIR`` (or
    ``--data-dir``) overrides.  The initial global user tree
    (``config/plugins.yaml``) is written into this directory on first run;
    provider definitions and user context are plugin tree config.
    """
    return str(Path(os.environ.get("XBOT_HOME") or Path.home() / ".xbot"))


def _common_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument(
        "--data-dir", default=_env("DATA_DIR", _default_data_dir()),
        help="runtime data directory (env: XBOT_DATA_DIR)",
    )
    parser.add_argument(
        "--provider", default=_env("PROVIDER"),
        help="provider configuration name; defaults to the configured provider (env: XBOT_PROVIDER)",
    )
    parser.add_argument("--session", default=_env("SESSION"), help="session to resume")
    parser.add_argument(
        "--workspace", default=None,
        help="Agent workspace; defaults to the current directory",
    )
    parser.add_argument("--thread", default=_env("THREAD", "main"), help="thread ID")
    parser.add_argument("--agent", default=_env("AGENT"), help="Agent definition name")
    parser.add_argument(
        "--no-plugins",
        action="store_true",
        default=str(_env("NO_PLUGINS", "")).lower() in {"1", "true", "yes"},
        help="disable optional Agent capabilities and external plugins",
    )
    parser.add_argument(
        "--log-level",
        default=_env("LOG_LEVEL", "INFO"),
        type=str.upper,
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="runtime log level (env: XBOT_LOG_LEVEL)",
    )
    parser.add_argument(
        "--log-file", default=_env("LOG_FILE"), help="explicit log path"
    )
    return parser


def _build_parser() -> argparse.ArgumentParser:
    common = _common_parser()
    parser = argparse.ArgumentParser(
        prog="xbot",
        description="Readable plugin-extensible client/server Agent runtime",
    )
    parser.add_argument(
        "--version", action="version", version=f"xbot {__version__}"
    )
    commands = parser.add_subparsers(dest="command", required=True)

    tui = commands.add_parser(
        "tui", parents=[common], help="run the Textual client"
    )
    tui.add_argument(
        "--server", default=_env("SERVER"), help="connect to an existing API URL"
    )
    tui.add_argument(
        "--uds", default=_env("UDS"), help="socket for the auto-started server"
    )
    tui.add_argument(
        "--bind", default=_env("BIND", "127.0.0.1"), help=argparse.SUPPRESS
    )
    tui.add_argument(
        "--port", type=int, default=_env("PORT", "4096"), help=argparse.SUPPRESS
    )
    tui.add_argument(
        "--history-window",
        type=int,
        default=None,
        help="conversation entries fetched when attaching and per older page",
    )
    tui.add_argument(
        "--history-retention",
        type=int,
        default=None,
        help="conversation entries kept in memory before released pages are dropped",
    )
    display = tui.add_mutually_exclusive_group()
    display.add_argument(
        "--fullscreen", dest="fullscreen", action="store_true", default=None,
        help="use the alternate screen (default)",
    )
    display.add_argument(
        "--inline", dest="fullscreen", action="store_false",
        help="display inline and keep the output after exit",
    )

    serve = commands.add_parser(
        "serve",
        parents=[common],
        help="run the HTTP/SSE API server",
    )
    serve.add_argument(
        "--bind", default=_env("BIND", "127.0.0.1"), help="API bind address"
    )
    serve.add_argument(
        "--port", type=int, default=_env("PORT", "4096"), help="API port"
    )
    serve.add_argument("--uds", default=_env("UDS"), help="serve over a Unix socket")

    web = commands.add_parser(
        "web", parents=[common], help="run the compiled Web workbench"
    )
    web_api = web.add_mutually_exclusive_group()
    web_api.add_argument(
        "--server", default=_env("SERVER"), help="connect to an existing API URL"
    )
    web_api.add_argument(
        "--uds", default=_env("UDS"), help="socket for the auto-started server"
    )
    web.add_argument(
        "--web-bind",
        default=_env("WEB_BIND", "127.0.0.1"),
        help="Web bind address",
    )
    web.add_argument(
        "--web-port", type=int, default=_env("WEB_PORT", "5173"), help="Web port"
    )
    web.add_argument("--no-open", action="store_true", help="do not open a browser")

    once = commands.add_parser(
        "once", parents=[common], help="run one prompt and exit"
    )
    once.add_argument("prompt", help="prompt to run")

    session = commands.add_parser("session", parents=[common], help="manage conversation sessions")
    session.add_argument("action", choices=["list", "export", "import"])
    session.add_argument("archive", nargs="?", type=Path, help="conversation ZIP package")

    commands.add_parser(
        "acp", parents=[common], help="run the Agent Client Protocol adapter"
    )
    return parser


def _normalize_argv(argv: list[str]) -> list[str]:
    """Default invocations without a named command to TUI mode."""
    if argv in (["-h"], ["--help"], ["--version"]):
        return argv
    if not argv or argv[0] not in _COMMANDS:
        return ["tui", *argv]
    return argv


def _parse_args(
    argv: list[str] | None = None,
) -> tuple[argparse.ArgumentParser, argparse.Namespace]:
    parser = _build_parser()
    raw_args = list(sys.argv[1:] if argv is None else argv)
    args = parser.parse_args(_normalize_argv(raw_args))
    return parser, args


def main(argv: list[str] | None = None) -> int:
    parser, args = _parse_args(argv)

    from xcore.api.errors import ServiceNotFoundError
    from XBotv2.core.api.errors import OperationError
    from XBotv2.core.api.paths import RuntimePaths
    from XBotv2.loader.api.contracts import LoadError
    from XBotv2.loader.api.tree import OverlayYamlError
    from XBotv2.log_output import setup_logging

    try:
        data_root = RuntimePaths.from_data_dir(args.data_dir).data_dir
        if args.command == "session":
            if args.action == "list":
                if args.archive is not None:
                    raise ValueError("Use --data-dir with session list")
                return asyncio.run(_list_sessions(data_root))
            if args.archive is None:
                raise ValueError(f"Session {args.action} requires a path")
        args.log_file = str(setup_logging(
            data_dir=data_root,
            level=args.log_level,
            log_file=args.log_file,
            transport_enabled=args.command not in {"once", "session"},
        ))
        match args.command:
            case "serve":
                _run_server(args)
            case "tui" | "web" | "acp":
                run = {"tui": _run_tui, "web": _run_web, "acp": _run_acp}[args.command]
                _run_with_io_loop(run(args))
            case "once":
                return asyncio.run(_run_once(args))
            case "session":
                return asyncio.run(_run_session_exchange(args))
            case _:
                parser.print_help()
    except OverlayYamlError as exc:
        if args.command == "tui" and sys.stdin.isatty() and sys.stdout.isatty():
            from XBotv2.tui.impl.terminal import repair_overlay_file

            return 0 if _run_with_io_loop(repair_overlay_file(exc)) else 2
        parser.exit(2, f"Error: {exc}\n")
    except (ValueError, LoadError) as exc:
        parser.exit(2, f"Error: {exc}\n")
    except ServiceNotFoundError as exc:
        parser.exit(2, "Error: " + "".join(format_exception_only(exc)))
    except (OperationError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


def _single_io_loop() -> asyncio.AbstractEventLoop:
    loop = asyncio.new_event_loop()
    loop.set_default_executor(ThreadPoolExecutor(max_workers=1, thread_name_prefix="xbot-io"))
    return loop


def _run_with_io_loop(coroutine):
    with asyncio.Runner(loop_factory=_single_io_loop) as runner:
        return runner.run(coroutine)


def _run_server(args) -> None:
    """Run the HTTP/SSE server with uvicorn."""

    if not args.uds:
        logging.getLogger("xbotv2").info(
            "starting server mode data_dir=%s workspace=%s provider=%s bind=%s port=%s",
            args.data_dir, _workspace_root(args), args.provider, args.bind, args.port,
        )
        if args.bind != "127.0.0.1":
            print(
                f"Error: --bind {args.bind} is not supported in v1; "
                "use 127.0.0.1 only (see docs section 10.5.7).",
                file=sys.stderr,
            )
            sys.exit(2)

    try:
        import uvicorn  # noqa: F401 - preflight the optional HTTP server
    except ImportError as exc:
        print(f"Error: uvicorn not installed: {exc}", file=sys.stderr)
        sys.exit(2)

    _run_with_io_loop(_serve(args))


async def _serve(args) -> None:
    """Keep plugin resources, HTTP serving and teardown on the same loop."""
    from XBotv2.core.api.paths import RuntimePaths
    from XBotv2.loader.api.contracts import PluginOverlay
    from XBotv2.runtime import open_runtime
    from XBotv2.server.api.contracts import HTTP_LISTENER

    session_config = {}
    if args.workspace is not None:
        session_config["workspace_root"] = args.workspace
    if args.provider is not None:
        session_config["provider_name"] = args.provider
    if args.no_plugins:
        session_config["no_plugins"] = True
    root_ctx = await open_runtime(
        paths=RuntimePaths.from_data_dir(args.data_dir),
        overrides=PluginOverlay.parse([{"id": "session", "config": session_config}]),
    )
    try:
        path = Path(args.uds).expanduser() if args.uds else None
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
        await root_ctx.require(HTTP_LISTENER).serve(
            host=args.bind, port=args.port, uds=str(path) if path else None,
        )
    finally:
        await root_ctx.close()


async def _run_tui(args) -> None:
    """Run the Textual TUI; auto-spawn server on Unix socket unless --server is given."""

    from XBotv2.core.api.paths import RuntimePaths
    from XBotv2.loader.api.tree import OverlayYamlError
    from XBotv2.tui.api.service import LocalSessionNavigation, TerminalLaunch

    logging.getLogger("xbotv2").info(
        "starting tui mode data_dir=%s workspace=%s provider=%s server=%s log_file=%s log_level=%s",
        args.data_dir,
        _workspace_root(args),
        args.provider,
        args.server,
        args.log_file,
        args.log_level,
    )

    pending = None
    draft = None
    reloading = False
    open_unactivated = False
    paths = RuntimePaths.from_data_dir(args.data_dir)

    def reload(session, thread, workspace, current_draft, unactivated):
        nonlocal pending, draft
        pending = session, thread, workspace, unactivated
        draft = current_draft

    while True:
        pending = None
        navigation = (
            LocalSessionNavigation(reload=reload, draft=draft, preserve_unactivated=True,
                                   open_unactivated=open_unactivated,
                                   launch_workspace=None if reloading else _workspace_root(args))
            if not args.server else None
        )
        try:
            async with _local_server(args) as (server_url, uds_path):
                await run_terminal(
                    paths=paths,
                    overrides=_terminal_overlay(args),
                    local_navigation=navigation,
                    launch=TerminalLaunch(
                        workspace=str(_workspace_root(args)) if args.workspace is not None else None,
                        agent=args.agent,
                    ),
                    client_url=server_url,
                    client_uds_path=uds_path,
                )
        except OverlayYamlError as exc:
            if not reloading:
                raise
            from XBotv2.tui.impl.terminal import repair_overlay_file

            if not await repair_overlay_file(exc):
                raise SystemExit(2)
            continue
        if pending is None:
            return
        reloading = True
        session, thread, workspace, open_unactivated = pending
        args = argparse.Namespace(
            **{
                **vars(args),
                "session": session or None,
                "thread": thread or args.thread,
                "workspace": workspace or args.workspace,
            }
        )


def _terminal_overlay(args):
    from XBotv2.loader.api.contracts import PluginOverlay

    tui_config = {"thread_id": args.thread}
    for key, value in (
        ("session_id", args.session),
        ("history_window", args.history_window),
        ("history_retention", args.history_retention),
        ("fullscreen", args.fullscreen),
    ):
        if value is not None:
            tui_config[key] = value
    return PluginOverlay.parse([{"id": "textual-tui", "config": tui_config}])


async def _run_web(args) -> None:
    """Serve the compiled Web client and proxy its API requests."""
    static_root = _WEB_STATIC_ROOT
    if not (static_root / "index.html").is_file() or not (static_root / "assets").is_dir():
        raise SystemExit(
            f"Error: compiled Web client not found at {static_root}; "
            "install a distribution containing the Web assets, or build the "
            "frontend in a source checkout before building the wheel"
        )
    if args.web_bind != "127.0.0.1":
        raise SystemExit("Error: Web mode only supports --web-bind 127.0.0.1")

    import uvicorn
    from XBotv2.web_server import create_web_app

    web_url = f"http://{args.web_bind}:{args.web_port}"
    async with _local_server(args) as (api_url, uds_path):
        app = create_web_app(static_root, api_url=api_url, uds_path=uds_path)
        config = uvicorn.Config(app, host=args.web_bind, port=args.web_port, log_config=None, ws="none")
        print(f"XBot Web: {web_url}")
        if not args.no_open:
            import webbrowser

            await asyncio.to_thread(webbrowser.open, web_url)
        await uvicorn.Server(config).serve()


@asynccontextmanager
async def _local_server(args):
    if args.server is not None:
        yield args.server, args.uds
        return

    prefix = "xbotv2-web" if args.command == "web" else "xbotv2"
    path = Path(args.uds or _DEFAULT_STATE_DIR / f"{prefix}-{os.getpid()}.sock").expanduser()
    existed = path.exists()
    url = "http://localhost"
    started = monotonic()
    log = logging.getLogger("xbotv2.boot")
    process = _spawn_server(args, path)
    tail = bytearray()
    pipe = process.stderr
    assert pipe is not None
    loop = asyncio.get_running_loop()
    reader = os.name == "posix"
    drainer = None

    def keep_tail(chunk: bytes) -> None:
        tail.extend(chunk)
        del tail[:-8192]

    def drain() -> None:
        try:
            chunk = os.read(pipe.fileno(), 8192)
        except BlockingIOError:
            return
        if chunk:
            keep_tail(chunk)
        else:
            loop.remove_reader(pipe.fileno())

    def drain_pipe() -> None:
        with pipe:
            while chunk := pipe.read1(8192):
                keep_tail(chunk)

    try:
        if reader:
            os.set_blocking(pipe.fileno(), False)
            loop.add_reader(pipe.fileno(), drain)
        else:
            drainer = Thread(target=drain_pipe, name="xbot-server-stderr", daemon=True)
            drainer.start()
        log.info("local_server.spawned pid=%s", process.pid)
        if await _wait_for_health(url, path, process):
            log.info("local_server.ready pid=%s duration_ms=%.1f", process.pid, (monotonic() - started) * 1000)
            yield url, str(path)
            return
    finally:
        try:
            await _stop_process(process)
        finally:
            if reader:
                loop.remove_reader(pipe.fileno())
                with pipe:
                    if not os.get_blocking(pipe.fileno()):
                        drain()
            elif drainer is not None:
                drainer.join(timeout=0.2)
            if not existed:
                with suppress(OSError):
                    path.unlink(missing_ok=True)

    log.error(
        "local_server.unavailable return_code=%s duration_ms=%.1f",
        process.returncode, (monotonic() - started) * 1000,
    )
    if args.command == "tui":
        from XBotv2.core.api.paths import RuntimePaths
        from XBotv2.loader.api.tree import read_overlay_yaml

        try:
            read_overlay_yaml(RuntimePaths.from_data_dir(args.data_dir).config_dir / "plugins.yaml", "global")
        except OSError:
            pass
    if tail:
        print(tail.decode("utf-8", errors="replace"), file=sys.stderr)
    raise SystemExit(f"Error: spawned server at {path} did not become healthy")


async def _stop_process(process: subprocess.Popen) -> None:
    from XBotv2.core.api.process import wait_process

    if process.poll() is not None:
        return
    process.terminate()
    try:
        async with asyncio.timeout(5):
            await wait_process(process)
    except TimeoutError:
        logging.getLogger("xbotv2.boot").warning(
            "local_server.shutdown_forced pid=%s grace_seconds=5", process.pid,
        )
    finally:
        if process.poll() is None:
            process.kill()
            await wait_process(process)


def _spawn_server(args, path: Path) -> subprocess.Popen:
    env = os.environ.copy()
    env["PYTHONPATH"] = _spawn_pythonpath()
    cmd = [
        sys.executable, "-m", "XBotv2.main", "serve",
        "--data-dir", args.data_dir,
        "--workspace", str(_workspace_root(args)),
        "--log-level", args.log_level,
        "--uds", str(path),
    ]
    if args.provider is not None:
        cmd.extend(["--provider", args.provider])
    if args.log_file:
        log = Path(args.log_file)
        cmd.extend(["--log-file", str(log.with_name(log.stem + ".server" + log.suffix))])
    if args.no_plugins:
        cmd.append("--no-plugins")
    return subprocess.Popen(
        cmd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    )


async def _wait_for_health(url: str, path: Path, process: subprocess.Popen) -> bool:
    import httpx

    transport = httpx.AsyncHTTPTransport(uds=str(path))
    async with httpx.AsyncClient(transport=transport, timeout=1.0) as client:
        try:
            async with asyncio.timeout(15):
                while process.poll() is None:
                    try:
                        if (await client.get(f"{url}/health")).status_code == 200:
                            return True
                    except httpx.RequestError:
                        pass
                    await asyncio.sleep(0.05)
        except TimeoutError:
            return False
    return False


def _spawn_pythonpath() -> str:
    """Subprocess import path: repo root + XCore, never XBotv2/.

    XBotv2 is a package root (``XBotv2.<pkg>``); putting the directory itself
    on PYTHONPATH would shadow the installed ``mcp``/``acp`` SDKs with the
    XBot plugin packages of the same names.
    """
    root = Path(__file__).resolve().parent.parent
    paths = [str(root), str(root / "XCore")]
    existing = os.environ.get("PYTHONPATH")
    if existing:
        paths.append(existing)
    return os.pathsep.join(paths)


def _workspace_root(args) -> Path:
    return Path(getattr(args, "workspace", None) or Path.cwd()).expanduser().resolve()


def _bind_native_workspace(args, data_root: Path) -> None:
    from XBotv2.core.api.errors import OperationError
    from XBotv2.core.api.paths import RuntimePaths
    from XBotv2.persistence.impl.store import Store
    from XBotv2.session.impl.storage import read_saved_workspace

    session = RuntimePaths(data_root).session(args.session)
    try:
        with Store.open(data_root, "read_only") as store:
            recorded = read_saved_workspace(store, session.session_id)
    except OperationError as error:
        if error.code == "storage_missing":
            return
        raise
    if recorded is None:
        return
    workspace = recorded.expanduser().resolve()
    if args.workspace is not None and _workspace_root(args) != workspace:
        raise ValueError(f"Session belongs to workspace {workspace}")
    if not workspace.is_dir():
        raise ValueError(f"Workspace does not exist: {workspace}")
    args.workspace = str(workspace)


async def _run_session_exchange(args) -> int:
    from zipfile import BadZipFile
    from XBotv2.agentloop.api.storage import ARCHIVE
    from XBotv2.core.api.paths import RuntimePaths
    from XBotv2.runtime import open_runtime

    if args.action == "export" and not args.session:
        raise ValueError("Session export requires --session")
    paths = RuntimePaths.from_data_dir(args.data_dir)
    host = await open_runtime(paths=paths, profile="agent")
    try:
        archive = host.require(ARCHIVE)
        if args.action == "export":
            await archive.export_rollout(args.session, args.thread, args.archive)
        else:
            recovered = await archive.import_rollout(
                args.archive, workspace_root=_workspace_root(args), provider=args.provider,
            )
            print(recovered)
    except (BadZipFile, KeyError, OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    finally:
        await host.close()
    return 0


async def _list_sessions(root: Path) -> int:
    from XBotv2.core.api.paths import RuntimePaths
    from XBotv2.runtime import open_runtime
    from XBotv2.session.api.contracts import SESSIONS

    host = await open_runtime(paths=RuntimePaths(root), profile="agent")
    try:
        catalog = host.require(SESSIONS)
        cursor = None
        while True:
            page = await catalog.list_sessions(cursor=cursor)
            for entry in page.items:
                print(f"{entry.session_id}\t{entry.title}")
            cursor = page.next_cursor
            if not cursor:
                return 0
    finally:
        await host.close()


async def _run_once(args) -> int:
    """Run a single prompt and exit."""
    from XBotv2.core.api.paths import RuntimePaths
    from XBotv2.loader.api.contracts import PluginOverlay
    from XBotv2.runtime import open_runtime

    workspace = _workspace_root(args)
    host = await open_runtime(
        paths=RuntimePaths.from_data_dir(args.data_dir),
        profile="agent",
        overrides=PluginOverlay.parse(
            [
                {
                    "id": "session",
                    "config": {
                        "provider_name": args.provider,
                        "workspace_root": str(workspace),
                        "no_plugins": args.no_plugins,
                    },
                }
            ]
        ),
    )
    try:
        if args.session and not getattr(args, "server", None):
            _bind_native_workspace(args, host.runtime_paths.data_dir)
        return await _run_once_input(host, args, workspace)
    finally:
        await host.close()


async def _run_once_input(host, args, workspace: Path) -> int:
    from uuid import uuid4

    from XBotv2.agentloop.api.contracts import AGENT_LOOP
    from XBotv2.agentloop.api.outputs import (
        AssistantCompleted, ExecutionEnded, LoopError, LoopTurnEnded, ToolCompleted, TurnCancelled,
    )
    from XBotv2.commands.api.contracts import COMMANDS, EXECUTE_COMMAND, ExecuteCommand
    from XBotv2.core.api.parts import TextPart
    from XBotv2.core.api.tools import ToolCall, ToolCancelled, ToolDenied, ToolFailed, ToolSucceeded
    from XBotv2.interactions.api.models import ClientNotice
    from XBotv2.session.api.contracts import SESSIONS, OpenSession, THREAD_EVENTS, THREAD_INFO

    session_id = args.session
    scope = await host.require(SESSIONS).open(OpenSession(
        session_id=session_id,
        thread_id=args.thread,
        provider_name=args.provider,
        workspace_root=args.workspace if session_id else str(workspace),
        selected_agent=args.agent,
        mode="resume" if session_id else "new",
        no_plugins=args.no_plugins,
        interactive=False,
    ))
    runtime = scope.require(AGENT_LOOP)
    if session_id is None:
        print(f"Session {scope.require(THREAD_INFO).session_id}", file=sys.stderr)
    if args.prompt.startswith("/"):
        name, *arguments = args.prompt.split(maxsplit=1)
        commands = scope.get(COMMANDS, strict=False)
        command = commands.get(name[1:].lower()) if commands else None
        if command is not None and command.kind == "server":
            result = await runtime.invoke(EXECUTE_COMMAND, ExecuteCommand(
                command.name, "server", arguments[0] if arguments else "", command.exclusive,
            ))
            if result.message:
                if result.status == "ok":
                    print(result.message)
                else:
                    print(f"Error: {result.message}", file=sys.stderr)
            return 0 if result.status == "ok" else 1
    events = scope.require(THREAD_EVENTS).subscribe()
    try:
        final_answer = None
        input_id = f"input-{uuid4().hex}"
        await runtime.send_message(args.prompt, input_id, delivery="queue")
        async for frame in events:
            event = frame.event
            if isinstance(event, AssistantCompleted):
                content = "".join(
                    part.text for part in event.message.parts
                    if isinstance(part, TextPart)
                )
                if not any(isinstance(part, ToolCall) for part in event.message.parts):
                    final_answer = (event.message.id, content)
                elif content:
                    print(content, file=sys.stderr)
            elif isinstance(event, ToolCompleted):
                tool = event.execution.message
                outcome = tool.outcome
                if isinstance(outcome, (ToolSucceeded, ToolFailed)):
                    content = "".join(
                        part.text
                        for part in outcome.output.parts
                        if isinstance(part, TextPart)
                    )
                    if isinstance(outcome, ToolFailed):
                        content = f"{outcome.error.message}\n{content}".rstrip()
                elif isinstance(outcome, (ToolDenied, ToolCancelled)):
                    content = outcome.reason
                else:
                    raise TypeError(
                        f"Unsupported tool outcome: {type(outcome).__name__}"
                    )
                print(f"[{tool.call.name} {outcome.kind}] {content[:300]}", file=sys.stderr)
            elif isinstance(event, ClientNotice):
                print(f"[message] {event.message}", file=sys.stderr)
            elif isinstance(event, LoopError):
                print(f"Error: {event.message}", file=sys.stderr)
                return 1
            elif isinstance(event, LoopTurnEnded):
                if isinstance(event.outcome, TurnCancelled):
                    print(f"Cancelled: {event.outcome.reason}", file=sys.stderr)
                    return 130
                if not event.outcome.completed:
                    print(f"Error: {event.outcome.stop_reason}", file=sys.stderr)
                    return 1
            elif isinstance(event, ExecutionEnded) and input_id in event.execution.input_ids:
                if event.execution.status == "completed":
                    if (
                        final_answer
                        and final_answer[0] == event.execution.final_message_id
                        and final_answer[1]
                    ):
                        print(final_answer[1])
                    return 0
                if event.execution.status == "cancelled":
                    return 130
                print("Error: Input execution failed", file=sys.stderr)
                return 1
        print("Error: Session closed before the input completed", file=sys.stderr)
        return 1
    finally:
        await events.aclose()


async def _run_acp(args):
    from XBotv2.acp_plugin.api.contracts import ACP_SERVER
    from XBotv2.core.api.paths import RuntimePaths
    from XBotv2.loader.api.contracts import PluginOverlay
    from XBotv2.runtime import open_runtime

    config = {
        "provider_name": args.provider, "no_plugins": args.no_plugins, "selected_agent": args.agent,
    }
    root = await open_runtime(
        paths=RuntimePaths.from_data_dir(args.data_dir), profile="acp",
        overrides=PluginOverlay.parse([{"id": "acp", "config": config}]),
    )
    try:
        await root.require(ACP_SERVER).serve()
    finally:
        await root.close()


async def run_terminal(
    *, paths, overrides, local_navigation=None, launch=None,
    client_url="http://127.0.0.1:4096", client_uds_path=None,
):
    from XBotv2.runtime import open_runtime
    from XBotv2.tui.api.service import LOCAL_SESSION_NAVIGATION, TERMINAL_CLIENT, TERMINAL_LAUNCH

    services = {}
    if local_navigation is not None:
        services[LOCAL_SESSION_NAVIGATION] = local_navigation
    if launch is not None:
        services[TERMINAL_LAUNCH] = launch
    ctx = await open_runtime(
        paths=paths, profile="client", overrides=overrides,
        client_url=client_url, client_uds_path=client_uds_path,
        services=services,
    )
    try:
        await ctx.require(TERMINAL_CLIENT).run()
    finally:
        await ctx.close()


if __name__ == "__main__":
    sys.exit(main())
