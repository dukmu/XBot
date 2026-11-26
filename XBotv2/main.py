"""Command-line entry point for the XBot runtime and clients."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import subprocess
import sys
import webbrowser
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING
from traceback import format_exception_only
from uuid import uuid4
from xcore.api.errors import ServiceNotFoundError
from XBotv2.core.api.errors import OperationError
from XBotv2.core.api.paths import RuntimePaths
from XBotv2.loader.api.contracts import LoadError
from XBotv2.loader.api.tree import OverlayYamlError
from XBotv2.agentloop.api.outputs import (
    AssistantCompleted,
    ExecutionEnded,
    LoopError,
    LoopTurnEnded,
    ToolCompleted,
    TurnCancelled,
)
from XBotv2.core.api.parts import TextPart
from XBotv2.core.api.tools import ToolCall, ToolCancelled, ToolDenied, ToolFailed, ToolSucceeded
from XBotv2.interactions.api.models import ClientNotice

if TYPE_CHECKING:
    from XBotv2.persistence.api.shared_store import InterruptedInput

__version__ = "0.2.0"


_COMMANDS = {"serve", "tui", "web", "once", "acp", "session", "doctor"}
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
    serve.set_defaults(command="serve")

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

    doctor = commands.add_parser("doctor", parents=[common], help="check local Agent startup configuration")
    doctor.add_argument("--json", action="store_true", help="emit the startup check as JSON")

    session = commands.add_parser("session", parents=[common], help="manage a conversation store or portable workset")
    session.add_argument(
        "action",
        choices=["init", "list", "backup", "upgrade", "verify", "export", "import", "migrate"],
    )
    session.add_argument("archive", nargs="?", type=Path, help="shared store directory or workset JSON file")
    session.add_argument(
        "destination", nargs="?", type=Path, help="new data directory for migrate plan/apply"
    )

    acp = commands.add_parser(
        "acp", parents=[common], help="run the Agent Client Protocol adapter"
    )
    acp.set_defaults(command="acp")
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

    from XBotv2.log_output import setup_logging

    try:
        data_root = RuntimePaths.from_data_dir(args.data_dir).data_dir
        if args.command == "doctor":
            from XBotv2.doctor import run_doctor

            return run_doctor(args, data_root, _workspace_root(args), __version__)
        shared = (data_root / "store.json").exists()
        if args.command == "session":
            if args.action == "migrate":
                from XBotv2.session_migrate import run_migration

                return asyncio.run(run_migration(args, data_root, open_runtime))
            if args.destination is not None:
                raise ValueError("Unexpected second session argument")
            if args.action == "list":
                if args.archive is not None:
                    raise ValueError("Use --data-dir with session list")
                return asyncio.run(_list_sessions(data_root, shared=shared))
            if args.action == "backup":
                from XBotv2.persistence.api.migration import backup_shared_store

                if args.archive is None or args.session:
                    raise ValueError(
                        "Use session backup DESTINATION --data-dir SOURCE for the whole store"
                    )
                report = backup_shared_store(data_root, args.archive)
                print(
                    f"Backup verified: {report.sessions} session(s), {report.records} record(s), "
                    f"{report.objects} object(s)."
                )
                if report.pending:
                    print(f"{report.pending} pending operation(s) will be recovered when opened.")
                return 0
            if args.action == "upgrade":
                from XBotv2.persistence.api.shared_store import upgrade_store

                if args.archive is not None:
                    raise ValueError("Use --data-dir with session upgrade")
                upgrade_store(data_root)
                return 0
            if args.action == "verify":
                from XBotv2.persistence.api.shared_store import verify_store

                if args.archive is not None:
                    raise ValueError("Use --data-dir with session verify")
                report = verify_store(data_root, args.session or None)
                print(
                    f"Verified {report.sessions} session(s), {report.records} record(s), {report.objects} object(s)."
                )
                if report.pending:
                    print(f"{report.pending} pending operation(s) will be recovered when opened.")
                return 0
            if args.archive is None:
                raise ValueError(f"Session {args.action} requires a path")
            if args.action == "init":
                from XBotv2.persistence.api.shared_store import init_store

                init_store(args.archive)
                return 0
            if shared and args.action == "import":
                return asyncio.run(_import_shared_session(args, data_root))
        if shared and args.command not in {"tui", "once", "serve"}:
            raise ValueError(
                "Use xbot tui, once, serve or session list with a shared conversation store"
            )
        setup_logging(data_dir=data_root, level=args.log_level, log_file=args.log_file)
        if (
            not shared
            and args.command in {"tui", "once"}
            and args.session
            and not getattr(args, "server", None)
        ):
            _bind_native_workspace(args, data_root)
        if args.command == "serve":
            _run_server(args, shared_root=data_root if shared else None)
        elif args.command == "tui":
            if shared:
                return asyncio.run(_run_shared_tui(args, data_root))
            _run_tui(args)
        elif args.command == "web":
            _run_web(args)
        elif args.command == "once":
            return asyncio.run(_run_shared_once(args, data_root) if shared else _run_once(args))
        elif args.command == "acp":
            asyncio.run(_run_acp(args))
        elif args.command == "session":
            return asyncio.run(_run_session_exchange(args))
        else:
            parser.print_help()
    except OverlayYamlError as exc:
        if args.command == "tui" and sys.stdin.isatty() and sys.stdout.isatty():
            from XBotv2.tui.api.service import repair_overlay

            return 0 if asyncio.run(repair_overlay(exc)) else 2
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


def _run_server(args, *, shared_root: Path | None = None) -> None:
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
        import uvicorn
    except ImportError as exc:
        print(f"Error: uvicorn not installed: {exc}", file=sys.stderr)
        sys.exit(2)

    asyncio.run(_serve(args) if shared_root is None else _serve_shared(args, shared_root))


async def _serve(args) -> None:
    """Keep plugin resources, HTTP serving and teardown on the same loop."""
    import uvicorn

    from XBotv2.loader.api.contracts import PluginOverlay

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
        await _listen(args, root_ctx)
    finally:
        await root_ctx.close()


async def _listen(args, host) -> None:
    from XBotv2.server.api.contracts import HTTP_LISTENER

    uds = None
    if args.uds:
        path = Path(args.uds).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
        uds = str(path)
    await host.require(HTTP_LISTENER).serve(host=args.bind, port=args.port, uds=uds)


async def _serve_shared(args, root: Path) -> None:
    async with _open_shared_interactive(args, root) as (
        host,
        key,
        _,
        _,
        interrupted,
        jobs,
        interactions,
        _,
        shared,
        _,
    ):
        print(f"Session {key.session_id}", file=sys.stderr)
        if notice := _recovery_notice(
            interrupted,
            jobs=jobs,
            interactions=interactions,
            children=shared.recovered_child_inputs,
        ):
            print(notice, file=sys.stderr)
        await _listen(args, host)


def _run_tui(args) -> None:
    """Run the Textual TUI; auto-spawn server on Unix socket unless --server is given."""

    from XBotv2.tui.api.service import LocalSessionNavigation, repair_overlay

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

    def reload(session, thread, workspace, current_draft, unactivated):
        nonlocal pending, draft
        pending = session, thread, workspace, unactivated
        draft = current_draft

    while True:
        pending = None
        navigation = (
            LocalSessionNavigation(reload=reload, draft=draft, preserve_unactivated=True,
                                   open_unactivated=open_unactivated)
            if not args.server else None
        )
        try:
            server_url, uds_path, spawned_server = _local_server(args, "xbotv2")
            try:
                overrides = _terminal_overlay(args, server_url, uds_path)
                asyncio.run(
                    run_terminal(
                        paths=RuntimePaths.from_data_dir(args.data_dir),
                        overrides=overrides,
                        local_navigation=navigation,
                    )
                )
            finally:
                _cleanup_spawned_server(spawned_server, uds_path)
        except OverlayYamlError as exc:
            if not reloading:
                raise
            if not asyncio.run(repair_overlay(exc)):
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


def _terminal_overlay(args, server_url, uds_path, *, startup_notice="", model_warning=""):
    from XBotv2.loader.api.contracts import PluginOverlay

    tui_config = {"thread_id": args.thread}
    if startup_notice:
        tui_config["startup_notice"] = startup_notice
    if model_warning:
        tui_config["model_warning"] = model_warning
    if args.workspace is not None:
        tui_config["workspace"] = str(_workspace_root(args))
    for key, value in (
        ("session_id", args.session), ("agent", args.agent),
        ("history_window", args.history_window),
        ("history_retention", args.history_retention),
        ("fullscreen", args.fullscreen),
    ):
        if value is not None:
            tui_config[key] = value
    return PluginOverlay.parse([
        {"id": "client-transport", "config": {"base_url": server_url, "uds_path": uds_path}},
        {"id": "textual-tui", "config": tui_config},
    ])


def _run_web(args) -> None:
    """Serve the compiled Web client and proxy its API requests."""
    static_root = _WEB_STATIC_ROOT
    if not (static_root / "index.html").is_file() or not (
        static_root / "assets"
    ).is_dir():
        raise SystemExit(
            f"Error: compiled Web client not found at {static_root}; "
            "install a distribution containing the Web assets, or build the "
            "frontend in a source checkout before building the wheel"
        )
    if args.web_bind != "127.0.0.1":
        raise SystemExit("Error: Web mode only supports --web-bind 127.0.0.1")

    api_url, uds_path, spawned_server = _local_server(args, "xbotv2-web")

    try:
        import uvicorn
    except ImportError as exc:
        raise SystemExit("Error: uvicorn is required for `xbotv2 web`") from exc

    from XBotv2.web_server import create_web_app

    web_url = f"http://{args.web_bind}:{args.web_port}"
    app = create_web_app(static_root, api_url=api_url, uds_path=uds_path)
    try:
        print(f"XBot Web: {web_url}")
        if not args.no_open:
            webbrowser.open(web_url)
        uvicorn.run(
            app,
            host=args.web_bind,
            port=args.web_port,
            log_config=None,
            ws="none",
        )
    finally:
        _cleanup_spawned_server(spawned_server, uds_path)


def _cleanup_spawned_server(
    process: subprocess.Popen | None,
    uds_path: str | None,
) -> None:
    if process is None:
        return
    _stop_process(process)
    _cleanup_socket(uds_path)


def _cleanup_socket(path: str | None) -> None:
    if path and os.path.exists(path):
        try:
            os.unlink(path)
        except OSError:
            pass


def _local_server(
    args: argparse.Namespace,
    socket_prefix: str,
) -> tuple[str, str | None, subprocess.Popen | None]:
    if args.server is not None:
        return args.server, args.uds, None
    uds_path = args.uds or (
        f"{_DEFAULT_STATE_DIR}/{socket_prefix}-{os.getpid()}.sock"
    )
    args.uds = uds_path
    process = _spawn_server(args)
    if _wait_for_health("http://localhost", timeout=15.0, uds_path=uds_path, process=process):
        return "http://localhost", uds_path, process
    error = b""
    if process.poll() is not None:
        _, error = process.communicate(timeout=1)
    _stop_process(process)
    _cleanup_socket(uds_path)
    if args.command == "tui":
        from XBotv2.loader.api.tree import read_overlay_yaml

        try:
            read_overlay_yaml(
                RuntimePaths.from_data_dir(args.data_dir).config_dir / "plugins.yaml", "global"
            )
        except OSError:
            pass
    if error:
        print(error.decode("utf-8", errors="replace"), file=sys.stderr)
    raise SystemExit(
        f"Error: spawned server at {uds_path} did not become healthy"
    )


def _stop_process(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def _spawn_server(args) -> subprocess.Popen:
    """Launch a server as a subprocess and return the Popen handle."""

    env = os.environ.copy()
    env["PYTHONPATH"] = _spawn_pythonpath()
    cmd = [
        sys.executable, "-m", "XBotv2.main",
        "serve",
        "--data-dir", args.data_dir,
        "--workspace", str(_workspace_root(args)),
        "--log-level", args.log_level,
    ]
    if args.provider is not None:
        cmd.extend(["--provider", args.provider])
    uds = getattr(args, "uds", None)
    if uds:
        cmd.extend(["--uds", uds])
    else:
        cmd.extend(["--bind", args.bind, "--port", str(args.port)])
    if args.log_file:
        cmd.extend(["--log-file", args.log_file])
    if args.no_plugins:
        cmd.append("--no-plugins")
    logging.getLogger("xbotv2").info("spawning server subprocess cmd=%s", cmd)
    return subprocess.Popen(
        cmd, env=env,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )


def _wait_for_health(
    url: str,
    *,
    timeout: float,
    uds_path: str | None = None,
    path: str = "/health",
    process: subprocess.Popen | None = None,
) -> bool:
    """Poll an HTTP endpoint until it returns 200 or timeout expires."""

    import httpx
    import time

    client = (
        httpx.Client(transport=httpx.HTTPTransport(uds=uds_path))
        if uds_path
        else httpx.Client()
    )
    end = time.time() + timeout
    while time.time() < end:
        if process is not None and process.poll() is not None:
            break
        try:
            response = client.get(f"{url}{path}", timeout=1.0)
            if response.status_code == 200:
                client.close()
                return True
        except Exception:
            pass
        time.sleep(0.1)
    client.close()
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
    from XBotv2.session.api.storage import saved_workspace

    recorded = saved_workspace(RuntimePaths(data_root).session(args.session))
    if recorded is None:
        return
    workspace = recorded.expanduser().resolve()
    if args.workspace is not None and _workspace_root(args) != workspace:
        raise ValueError(f"Session belongs to workspace {workspace}")
    if not workspace.is_dir():
        raise ValueError(f"Workspace does not exist: {workspace}")
    args.workspace = str(workspace)


async def _run_session_exchange(args) -> int:
    from XBotv2.agentloop.api.storage import ARCHIVE

    if args.action == "export" and not args.session:
        raise ValueError("Session export requires --session")
    paths = RuntimePaths.from_data_dir(args.data_dir)
    host = await open_runtime(paths=paths)
    try:
        archive = host.require(ARCHIVE)
        if args.action == "export":
            await archive.export_workset(args.session, args.thread, args.archive)
        else:
            recovered = await archive.import_workset(args.archive, _workspace_root(args), args.provider)
            print(recovered)
    except OSError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    finally:
        await host.stop()
    return 0


async def _list_sessions(root: Path, *, shared: bool) -> int:
    if shared:
        from XBotv2.persistence.api.shared_store import list_sessions

        for session_id in list_sessions(root):
            print(session_id)
        return 0

    from XBotv2.session.api.contracts import SESSIONS

    if not (root / "sessions").is_dir():
        return 0
    host = await open_runtime(paths=RuntimePaths(root))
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
        await host.stop()


async def _open_conversation_runtime(args, paths, workspace, *, pinned=None, child_threads=False):
    from XBotv2.loader.api.contracts import PluginOverlay

    return await open_runtime(
        paths=paths,
        pinned=pinned,
        child_threads=child_threads,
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


async def _run_once(args) -> int:
    """Run a single prompt and exit."""
    paths = RuntimePaths.from_data_dir(args.data_dir)
    workspace = _workspace_root(args)
    host = await _open_conversation_runtime(args, paths, workspace)
    try:
        return await _run_once_input(
            host, args, args.session, args.workspace if args.session else str(workspace),
            bool(args.session), f"input-{uuid4().hex}", print,
        )
    finally:
        await host.stop()


async def _run_shared_once(args, root: Path) -> int:
    from XBotv2.agentloop.api.storage import ARCHIVE
    from XBotv2.persistence.api.shared_store import open_session
    from XBotv2.session.api.contracts import SessionKey
    from XBotv2.shared_runtime import (
        SharedChildren,
        bind_goal_state,
        bind_interaction_history,
        bind_job_history,
        bind_task_board,
        bind_teams,
        bind_thread_selection,
        bind_tool_checkpoints,
        bind_tool_recovery,
        shared_open_selection,
    )

    if args.thread != "main":
        raise ValueError("A shared text session uses thread main")
    if args.prompt.lstrip().startswith("/"):
        raise ValueError("A shared text session accepts conversation prompts")
    with open_session(root, args.session) as shared:
        if notice := _recovery_notice(
            shared.interrupted,
            jobs=shared.interrupted_jobs,
            interactions=shared.interrupted_interactions,
            children=shared.recovered_child_inputs,
        ):
            print(notice, file=sys.stderr)
        workspace = Path(args.workspace or shared.workspace or Path.cwd()).expanduser().resolve()
        if not workspace.is_dir():
            raise ValueError(f"Workspace does not exist: {workspace}")
        workset, agent, effort, rebuild = shared_open_selection(shared, args.provider, args.agent)
        seed_selection = bool(args.agent or args.provider or args.workspace)
        args = argparse.Namespace(**{**vars(args), "agent": agent})
        projection, current = shared.projection(
            "python",
            rebuild=rebuild
            or (
                shared.selection_enabled
                and bool(args.workspace)
                and str(workspace) != shared.workspace
            ),
        )
        host = await _open_conversation_runtime(
            args,
            RuntimePaths(projection, settings_root=root),
            workspace,
            pinned=SessionKey(shared.identity, "main"),
            child_threads=shared.child_threads_enabled,
        )
        try:
            bind_goal_state(host, shared)
            bind_task_board(host, shared)
            bind_teams(host, shared)
            bind_interaction_history(host, shared)
            bind_job_history(host, shared)
            bind_tool_recovery(host, shared)
            archive = host.require(ARCHIVE)
            children = SharedChildren(shared, archive, workspace)
            children.bind(host)
            if not current and workset is not None:
                await archive.install_workset(
                    workset,
                    workspace,
                    args.provider,
                    shared.identity,
                    shared.objects,
                    allow_empty=True,
                    effort=effort,
                )
            shared.invalidate_projection(projection)
            input_id = shared.accept(
                args.prompt,
                projection.name,
                "python",
                target="next-turn" if shared.tool_checkpoints else None,
            )
            shared.start_input(input_id)
            bind_tool_checkpoints(host, shared)
            if not args.session:
                print(f"Session {shared.identity}", file=sys.stderr)
            answers = []

            async def prepare(thread):
                await children.restore(thread, current=current)
                bind_thread_selection(thread, shared, seed=seed_selection)

            try:
                result = await _run_once_input(
                    host,
                    args,
                    shared.identity,
                    str(workspace),
                    current or workset is not None,
                    input_id,
                    answers.append,
                    on_open=prepare,
                )
                if result == 0:
                    workset = await archive.read_workset(shared.identity, "main", shared.objects)
            except asyncio.CancelledError:
                shared.finish(input_id, "cancelled")
                raise
            except Exception:
                shared.finish(input_id, "failed")
                raise
            if result == 0:
                shared.commit(input_id, workset, workspace)
                if children.can_reuse_projection():
                    shared.remember_projection(projection)
                for answer in answers:
                    print(answer)
            else:
                shared.finish(input_id, "cancelled" if result == 130 else "failed")
            return result
        finally:
            await host.stop()


@asynccontextmanager
async def _open_shared_interactive(args, root: Path, *, repair_model: bool = False,
                                   preview_history: bool = False):
    from XBotv2.agentloop.api.storage import ARCHIVE
    from XBotv2.llm.api.contracts import model_selection_failure
    from XBotv2.persistence.api.shared_store import INTERACTIVE_FEATURE, open_session, read_manifest
    from XBotv2.session.api.contracts import OpenSession, SESSIONS, SessionKey
    from XBotv2.shared_runtime import (
        SharedChildren,
        SharedConversation,
        bind_goal_state,
        bind_interaction_history,
        bind_job_history,
        bind_task_board,
        bind_teams,
        bind_thread_selection,
        bind_tool_recovery,
        shared_open_selection,
    )

    if args.thread != "main":
        raise ValueError("A shared text session uses thread main")
    if INTERACTIVE_FEATURE not in read_manifest(root):
        raise ValueError("Enable interactive sessions with xbot session upgrade --data-dir PATH")
    if args.workspace and not Path(args.workspace).expanduser().is_dir():
        raise ValueError(f"Workspace does not exist: {args.workspace}")
    with open_session(root, args.session) as shared:
        workspace = Path(args.workspace or shared.workspace or Path.cwd()).expanduser().resolve()
        if not workspace.is_dir():
            raise ValueError(f"Workspace does not exist: {workspace}")
        workset, agent, effort, rebuild = shared_open_selection(shared, args.provider, args.agent)
        projection, current = shared.projection(
            "python",
            rebuild=rebuild
            or (
                shared.selection_enabled
                and bool(args.workspace)
                and str(workspace) != shared.workspace
            ),
        )
        paths = RuntimePaths(projection, settings_root=root)
        key = SessionKey(shared.identity, "main")
        host = await _open_conversation_runtime(
            args, paths, workspace, pinned=key, child_threads=shared.child_threads_enabled
        )
        adapter = None
        try:
            bind_goal_state(host, shared)
            bind_task_board(host, shared)
            bind_teams(host, shared)
            bind_interaction_history(host, shared)
            bind_job_history(host, shared)
            bind_tool_recovery(host, shared)
            archive = host.require(ARCHIVE)
            children = SharedChildren(shared, archive, workspace)
            children.bind(host)
            model_warning = ""
            prepare = None
            try:
                if not current and workset is not None:
                    await archive.install_workset(
                        workset,
                        workspace,
                        args.provider,
                        key.session_id,
                        shared.objects,
                        allow_empty=True,
                        effort=effort,
                    )
                thread = await host.require(SESSIONS).open(
                    OpenSession(
                        session_id=key.session_id,
                        thread_id=key.thread_id,
                        workspace_root=str(workspace),
                        provider_name=args.provider,
                        mode="resume" if current or workset is not None else "new",
                        no_plugins=args.no_plugins,
                        selected_agent=agent,
                    )
                )
            except Exception as exc:
                failure = model_selection_failure(exc) if repair_model else None
                if failure is None:
                    raise
                model_warning = str(failure)
                logging.getLogger("xbotv2.llm").warning("Session model unavailable: %s", failure)
            else:
                async def finish_restore():
                    nonlocal adapter
                    await children.restore(thread, current=current)
                    bind_thread_selection(
                        thread, shared, seed=bool(args.agent or args.provider or args.workspace)
                    )
                    adapter = SharedConversation(shared, archive, workspace, projection, children)
                    adapter.bind(host, thread)

                if preview_history and not current and shared.children:
                    prepare = finish_restore
                else:
                    await finish_restore()
            yield (
                host,
                key,
                paths,
                workspace,
                shared.interrupted,
                shared.interrupted_jobs,
                shared.interrupted_interactions,
                model_warning,
                shared,
                prepare,
            )
        finally:
            await host.close()
            if adapter is not None:
                adapter.close()


async def _run_shared_tui(args, root: Path) -> int:
    from XBotv2.tui.api.service import repair_overlay

    launch = args
    drafts = {}
    previous = ""
    notice = ""
    while True:
        try:
            handoff = await _open_shared_terminal(args, root, drafts, notice)
        except OverlayYamlError as exc:
            if not previous:
                raise
            if not await repair_overlay(exc):
                return 2
            continue
        except (ValueError, OSError, OperationError, LoadError) as exc:
            if not previous:
                raise
            notice = f"Could not open the selected session: {exc}"
            args = argparse.Namespace(
                **{
                    **vars(launch),
                    "session": previous,
                    "workspace": None,
                    "provider": None,
                    "agent": None,
                }
            )
            previous = ""
            continue
        if handoff is None:
            return 0
        previous, workspace, target = handoff
        reloading = target == previous
        inherit = target is None or reloading
        source = args if reloading else launch
        notice = ""
        args = argparse.Namespace(
            **{
                **vars(launch),
                "session": target,
                "workspace": workspace if inherit else None,
                "provider": source.provider if inherit else None,
                "agent": source.agent if inherit else None,
            }
        )


async def _open_shared_terminal(args, root: Path, drafts, notice: str):
    from tempfile import gettempdir

    from XBotv2.agentloop.api.storage import ARCHIVE
    from XBotv2.core.api.history import HistoryPage
    from XBotv2.persistence.api.shared_store import (
        check_shared_session_switch,
        shared_session_catalog,
    )
    from XBotv2.server.api.contracts import HTTP_LISTENER
    from XBotv2.session.api.contracts import SessionSummary
    from XBotv2.tui.api.service import (
        LocalSessionNavigation, LocalSessionStartup, resolve_local_workspace,
    )

    if args.server:
        raise ValueError("Shared Textual sessions use a local server")
    socket = Path(
        args.uds or Path(gettempdir()) / f"xbot-shared-{os.getpid()}-{uuid4().hex[:8]}.sock"
    ).resolve()
    if os.path.lexists(socket):
        raise ValueError(f"Local server socket already exists: {socket}")
    socket.parent.mkdir(parents=True, exist_ok=True)
    server = None
    handoff = None
    try:
        async with _open_shared_interactive(args, root, repair_model=True, preview_history=True) as (
            host,
            key,
            paths,
            workspace,
            interrupted,
            jobs,
            interactions,
            model_warning,
            shared,
            prepare,
        ):
            url = "http://localhost"

            async def start_listener():
                nonlocal server
                if prepare is not None:
                    await prepare()
                server = asyncio.create_task(host.require(HTTP_LISTENER).serve(uds=str(socket)))
                if not await asyncio.to_thread(
                    _wait_for_health, url, timeout=15.0, uds_path=str(socket)
                ):
                    if server.done():
                        await server
                    raise OperationError(
                        "server_start_failed", f"Local server did not start at {socket}"
                    )

            startup = None
            if prepare is None:
                await start_listener()
            else:
                page = await host.require(ARCHIVE).display_page(
                    key.session_id, key.thread_id, limit=args.history_window or 50
                )
                startup = LocalSessionStartup(HistoryPage(page.items, None), start_listener)
            local_args = argparse.Namespace(
                **{**vars(args), "session": key.session_id, "workspace": str(workspace)}
            )
            overrides = _terminal_overlay(
                local_args,
                url,
                str(socket),
                startup_notice=_recovery_notice(
                    interrupted,
                    previews=True,
                    jobs=jobs,
                    interactions=interactions,
                    children=shared.recovered_child_inputs,
                ),
                model_warning=model_warning,
            )

            def catalog():
                return tuple(
                    SessionSummary(
                        session_id=item.session_id,
                        title=item.title,
                        workspace_root=item.workspace,
                        status="active" if item.session_id == key.session_id else "inactive",
                        blank=not item.title,
                    )
                    for item in shared_session_catalog(root)
                )

            def request(target, draft, selected_workspace=None):
                nonlocal handoff
                if shared.has_live_work():
                    raise OperationError("session_busy", "Finish or interrupt active work first.")
                if target is not None and target != key.session_id:
                    check_shared_session_switch(root, target)
                workdir = (
                    resolve_local_workspace(workspace, selected_workspace)
                    if selected_workspace is not None
                    else workspace
                )
                if draft.text or draft.attachments:
                    drafts[key.session_id] = draft
                else:
                    drafts.pop(key.session_id, None)
                handoff = (key.session_id, str(workdir), target)

            await run_terminal(
                paths=paths,
                overrides=overrides,
                local_navigation=LocalSessionNavigation(
                    catalog=catalog,
                    request=request,
                    draft=drafts.get(key.session_id),
                    notice=notice,
                    startup=startup,
                    reload=lambda _session, _thread, _workspace, draft, _unactivated: request(
                        key.session_id, draft
                    ),
                ),
            )
    finally:
        try:
            if server is not None:
                await server
        finally:
            _cleanup_socket(str(socket))
    return handoff


def _recovery_notice(
    interrupted_inputs: tuple[InterruptedInput, ...],
    *,
    previews=False,
    jobs: int = 0,
    interactions: int = 0,
    children: int = 0,
) -> str:
    job_notice = (
        f"Recovered {jobs} interrupted background {'job' if jobs == 1 else 'jobs'}. Use /jobs history to review."
        if jobs
        else ""
    )
    interaction_notice = (
        f"Closed {interactions} interrupted {'interaction' if interactions == 1 else 'interactions'}. "
        "Use /recover-interactions to review."
        if interactions
        else ""
    )
    child_notice = (
        f"Recovered {children} interrupted child {'input' if children == 1 else 'inputs'}. "
        "Use /recover-children to review."
        if children
        else ""
    )
    extra = [notice for notice in (job_notice, interaction_notice, child_notice) if notice]
    if not interrupted_inputs:
        return " ".join(extra)
    count = len(interrupted_inputs)
    noun = "input" if count == 1 else "inputs"
    lines = [f"Recovered {count} interrupted {noun}."]
    queued = [item for item in interrupted_inputs if item.phase == "queued"]
    started = sum(item.phase == "started" for item in interrupted_inputs)
    unknown = count - len(queued) - started
    if queued:
        lines.append(f"Queued before interruption: {len(queued)}.")
    if started:
        lines.append(f"Entered a turn: {started}.")
    if unknown:
        lines.append(f"Execution phase unavailable: {unknown}.")
    if started or unknown:
        lines.append("Check previous tool effects before retrying.")
    tools = sum(item.tool_count for item in interrupted_inputs)
    if tools:
        unresolved = sum(item.unresolved_tools for item in interrupted_inputs)
        lines.append(f"Tool checkpoints: {tools}. Outcomes unavailable: {unresolved}.")
        if previews:
            lines.append("Use /recover-tools to review.")
    lines.extend(extra)
    summary = " ".join(lines)
    if not previews:
        return summary
    drafts = [item for item in queued if item.plain_text and item.text.strip()]
    if drafts:
        summary += " Use /recover to recall queued text."
    for item in drafts[:3]:
        text = " ".join(item.text.split())
        text = "".join(char for char in text if char.isprintable())
        summary += "\nQueued: " + (text if len(text) <= 140 else text[:140] + "…")
    return summary


async def _import_shared_session(args, root: Path) -> int:
    from XBotv2.agentloop.impl.workset_exchange import read_transfer_workset
    from XBotv2.persistence.api.shared_store import HISTORY_FEATURE, open_session, read_manifest

    if HISTORY_FEATURE not in read_manifest(root):
        raise ValueError("Enable shared history with xbot session upgrade --data-dir PATH")
    workspace = _workspace_root(args)
    if not workspace.is_dir():
        raise ValueError(f"Workspace does not exist: {workspace}")
    source = await read_transfer_workset(args.archive.expanduser().resolve())
    with open_session(root, None) as shared:
        document = source.model_dump(mode="json")
        document.update(source_session=shared.identity, source_thread="main")
        if args.provider and args.provider != source.provider:
            document.update(provider=args.provider, model="")
        shared.replace_history("import", document, workspace)
        print(shared.identity)
    return 0


async def _run_once_input(
    host, args, session_id, workspace, resume, input_id, write_answer, *, on_open=None
):
    from XBotv2.session.api.contracts import SESSIONS, OpenSession, THREAD_EVENTS, THREAD_INFO
    from XBotv2.agentloop.api.contracts import AGENT_LOOP
    from XBotv2.commands.api.contracts import COMMANDS, EXECUTE_COMMAND, ExecuteCommand

    scope = await host.require(SESSIONS).open(OpenSession(
        session_id=session_id,
        thread_id=args.thread,
        provider_name=args.provider,
        workspace_root=workspace,
        selected_agent=args.agent,
        mode="resume" if resume else "new",
        no_plugins=args.no_plugins,
        interactive=False,
    ))
    runtime = scope.require(AGENT_LOOP)
    if on_open is not None:
        await on_open(scope)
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
                    write_answer(result.message)
                else:
                    print(f"Error: {result.message}", file=sys.stderr)
            return 0 if result.status == "ok" else 1
    events = scope.require(THREAD_EVENTS).subscribe()
    try:
        final_answer = None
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
                        write_answer(final_answer[1])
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
    from XBotv2.loader.api.contracts import PluginOverlay
    root = await open_runtime(paths=RuntimePaths.from_data_dir(args.data_dir), profile="acp", overrides=PluginOverlay.parse([{"id": "acp", "config": {"provider_name": args.provider, "no_plugins": args.no_plugins, "selected_agent": args.agent}}]))
    try:
        await root.require(ACP_SERVER).serve()
    finally:
        await root.close()


async def open_runtime(
    *,
    paths: RuntimePaths,
    profile: str = "server",
    overrides=None,
    plugin_dirs=(),
    pinned=None,
    child_threads=False,
    local_navigation=None,
):
    """CLI composition: one XCore root, shared resources and loader."""
    from xcore.api.context import Context
    from XBotv2.loader.api.tree import load_process_tree
    from XBotv2.loader.api.service import LOADER
    from XBotv2.loader.api.service import create_loader
    from XBotv2.core.api.runtime_logging import DEFAULT_RUNTIME_LOG
    from XBotv2.session.api.contracts import PINNED_CHILD_THREADS, PINNED_SESSION

    tree = load_process_tree(
        paths=paths, profile=profile, overrides=overrides, plugin_dirs=plugin_dirs
    )
    ctx = Context(data_dir=paths.data_dir)
    ctx.set("runtime_paths", paths)
    ctx.set("runtime_log", DEFAULT_RUNTIME_LOG)
    ctx.set("client_profile", profile == "client")
    if pinned is not None:
        ctx.provide(PINNED_SESSION, pinned)
    if child_threads:
        ctx.provide(PINNED_CHILD_THREADS, True)
    if local_navigation is not None:
        from XBotv2.tui.api.service import LOCAL_SESSION_NAVIGATION

        ctx.provide(LOCAL_SESSION_NAVIGATION, local_navigation)
    loader = create_loader(plugin_dirs=plugin_dirs)
    ctx.dispose(loader.close)
    ctx.set("plugin_dirs", tuple(plugin_dirs))
    ctx.provide(LOADER, loader)
    await loader.mount(ctx, tree, kind="process")
    return ctx


async def run_terminal(*, paths, overrides, local_navigation=None):
    from XBotv2.tui.api.service import TERMINAL_CLIENT

    ctx = await open_runtime(
        paths=paths, profile="client", overrides=overrides, local_navigation=local_navigation
    )
    try:
        await ctx.require(TERMINAL_CLIENT).run()
    finally:
        await ctx.close()


if __name__ == "__main__":
    sys.exit(main())
