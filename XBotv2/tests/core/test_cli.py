"""Command-line parsing and entrypoint tests."""

import argparse
import os
import types
import webbrowser
from pathlib import Path

import pytest

import XBotv2.main as cli


def parse(argv: list[str]) -> argparse.Namespace:
    return cli._parse_args(argv)[1]


def test_default_command_is_tui():
    args = parse([])

    assert args.command == "tui"
    assert args.provider is None
    assert args.thread == "main"


@pytest.mark.parametrize("command", ["serve", "tui", "web"])
def test_named_commands(command):
    args = parse([command, "--provider", "minimax", "--workspace", "work"])

    assert args.command == command
    assert args.provider == "minimax"
    assert args.workspace == "work"


def test_tui_has_server_defaults_for_auto_spawn():
    args = parse(["tui"])

    assert args.bind == "127.0.0.1"
    assert args.port == 4096


def test_tui_display_options():
    assert parse(["tui"]).fullscreen is None
    assert parse(["tui", "--fullscreen"]).fullscreen is True
    assert parse(["tui", "--inline"]).fullscreen is False
    with pytest.raises(SystemExit):
        parse(["tui", "--fullscreen", "--inline"])




def test_workspace_defaults_to_startup_directory(monkeypatch, tmp_path):
    monkeypatch.setenv("XBOT_WORKSPACE", "/ignored/environment/workspace")
    monkeypatch.chdir(tmp_path)

    args = parse(["tui"])

    assert args.workspace is None
    assert cli._workspace_root(args) == tmp_path.resolve()


def test_once_requires_and_preserves_prompt():
    args = parse(["once", "review this repository"])

    assert args.command == "once"
    assert args.prompt == "review this repository"


def test_once_resumes_a_mock_session_without_remote_credentials(monkeypatch, tmp_path, capsys):
    monkeypatch.delenv("MINIMAX_API_TOKEN", raising=False)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("XBOT_PROVIDER", raising=False)
    data_dir = tmp_path / "data"
    args = ["once", "--data-dir", str(data_dir), "--no-plugins"]

    assert cli.main([*args, "--workspace", str(tmp_path), "--provider", "mock", "first prompt"]) == 0
    assert "Mock: first prompt" in capsys.readouterr().out
    assert cli.main(["session", "list", "--data-dir", str(data_dir)]) == 0
    line, = capsys.readouterr().out.splitlines()
    session_id, _title = line.split("\t", 1)

    other_workspace = tmp_path / "other-workspace"
    other_workspace.mkdir()
    monkeypatch.chdir(other_workspace)
    assert cli.main([*args, "--session", session_id, "next prompt"]) == 0
    assert "Mock: next prompt" in capsys.readouterr().out


@pytest.mark.parametrize("finished", [True, False])
def test_once_stdout_contains_only_a_completed_answer(tmp_path, capsys, finished):
    data_dir = tmp_path / "data"
    config_dir = data_dir / "config"
    config_dir.mkdir(parents=True)
    config = """\
plugins:
  - id: llm
    config:
      providers:
        mock:
          models:
            - model: mock
              max_output_tokens: 4096
              mock_responses:
                - content: Reading the file.
                  tool_calls:
                    - name: read
                      args: {path: note.txt}
"""
    if finished:
        config += "                - content: Final answer\n"
    (config_dir / "plugins.yaml").write_text(config, encoding="utf-8")
    (tmp_path / "note.txt").write_text("Tool evidence", encoding="utf-8")

    result = cli.main(["once", "--provider", "mock", "--data-dir", str(data_dir),
                       "--workspace", str(tmp_path), "--no-plugins", "run a tool"])

    captured = capsys.readouterr()
    assert "Reading the file." in captured.err
    assert "Tool evidence" in captured.err
    if finished:
        assert result == 0
        assert captured.out == "Final answer\n"
    else:
        assert result == 1
        assert captured.out == ""
        assert "MockLLM exhausted" in captured.err


def test_xbot_environment_defaults(monkeypatch):
    monkeypatch.setenv("XBOT_PROVIDER", "current")
    monkeypatch.setenv("XBOT_PORT", "4200")

    args = parse(["serve"])

    assert args.provider == "current"
    assert args.port == 4200


def compiled_web_root(monkeypatch, tmp_path):
    root = tmp_path / "web_dist"
    (root / "assets").mkdir(parents=True)
    (root / "index.html").write_text("<main>XBot</main>", encoding="utf-8")
    monkeypatch.setattr(cli, "_WEB_STATIC_ROOT", root)


async def test_web_missing_assets_reports_install_or_source_build(monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "_WEB_STATIC_ROOT", tmp_path / "missing-web")
    with pytest.raises(SystemExit, match="install a distribution containing the Web assets"):
        await cli._run_web(None)


async def test_web_runs_compiled_client_with_auto_uds_then_cleans_up(
    monkeypatch,
    tmp_path,
):
    compiled_web_root(monkeypatch, tmp_path)
    class Process:
        def __init__(self):
            self.returncode = None
            self.terminated = False
            self.pid = 123
            read, write = os.pipe()
            os.close(write)
            self.stderr = os.fdopen(read, "rb")

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            self.returncode = 0
            return 0

        def terminate(self):
            self.terminated = True
            self.returncode = 0

        def kill(self):
            self.returncode = -9

    server = Process()
    spawned = {}
    health = {}

    def spawn(args, path):
        spawned["uds"] = path
        return server

    async def wait_for_health(url, path, process):
        health.update(url=url, uds_path=path, process=process)
        return True

    monkeypatch.setattr(cli, "_spawn_server", spawn)
    monkeypatch.setattr(cli, "_wait_for_health", wait_for_health)
    opened = []
    monkeypatch.setattr(webbrowser, "open", opened.append)
    import uvicorn

    served = {}
    class Serve:
        def __init__(self, config):
            self.config = config

        async def serve(self):
            served.update(host=self.config.host, port=self.config.port)

    monkeypatch.setattr(uvicorn, "Server", Serve)

    await cli._run_web(parse(["web", "--web-port", "5180"]))

    uds_path = Path(spawned["uds"])
    assert uds_path.parent == cli._DEFAULT_STATE_DIR
    assert uds_path.name.startswith("xbotv2-web-")
    assert health["url"] == "http://localhost"
    assert health["uds_path"] == spawned["uds"]
    assert served["host"] == "127.0.0.1"
    assert served["port"] == 5180
    assert opened == ["http://127.0.0.1:5180"]
    assert server.terminated


async def test_web_can_use_existing_server_without_spawning(monkeypatch, tmp_path):
    compiled_web_root(monkeypatch, tmp_path)
    monkeypatch.setattr(
        cli,
        "_spawn_server",
        lambda *_args: pytest.fail("external Web server must not spawn an API"),
    )
    monkeypatch.setattr(webbrowser, "open", lambda _url: pytest.fail("--no-open must not open a browser"))
    import uvicorn

    served = {}
    class Serve:
        def __init__(self, config):
            self.config = config

        async def serve(self):
            served.update(app=self.config.app)

    monkeypatch.setattr(uvicorn, "Server", Serve)

    await cli._run_web(parse([
        "web",
        "--server", "http://127.0.0.1:4100",
        "--no-open",
    ]))

    assert served["app"] is not None


def test_web_server_and_uds_are_mutually_exclusive():
    with pytest.raises(SystemExit):
        parse([
            "web",
            "--server", "http://localhost:4096",
            "--uds", "/tmp/xbot.sock",
        ])


def test_server_creates_uds_parent(monkeypatch, tmp_path):
    socket_path = tmp_path / "missing" / "xbot.sock"
    import uvicorn
    from XBotv2.server.impl import http

    class _FakeApp:
        def __init__(self) -> None:
            self.state = types.SimpleNamespace(manager=object())
            self.routes: list[object] = []
            self.exception_handlers: dict[object, object] = {}

        def include_router(self, router: object) -> None:
            self.routes.append(router)

        def exception_handler(self, exc_class: object):
            def _decorate(handler):
                self.exception_handlers[exc_class] = handler
                return handler

            return _decorate

        def add_exception_handler(self, exc_class: object, handler: object) -> None:
            self.exception_handlers[exc_class] = handler

    monkeypatch.setattr(http, "create_app", lambda **_kwargs: _FakeApp())
    served = {}

    class Server:
        def __init__(self, config):
            self.config = config

        async def serve(self):
            served.update(app=self.config.app, uds=self.config.uds)

    monkeypatch.setattr(uvicorn, "Server", Server)

    cli._run_server(parse([
        "serve", "--uds", str(socket_path),
        "--data-dir", str(tmp_path / "data"),
    ]))

    assert socket_path.parent.is_dir()
    assert served["uds"] == str(socket_path)
