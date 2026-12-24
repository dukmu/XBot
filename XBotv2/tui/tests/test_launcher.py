"""The Textual adapter translates generic launch facts into an app run."""

from __future__ import annotations

import asyncio
import gc
import os
import re
import select
import subprocess
import sys
from time import monotonic

import pytest

import XBotv2.tui.impl.terminal as terminal_module
from XBotv2.commands.impl.plugin import CommandsService
from XBotv2.tui.impl.config import TextualTuiConfig
from XBotv2.tui.impl.transport import DEFAULT_HISTORY_RETENTION, DEFAULT_HISTORY_WINDOW


@pytest.mark.skipif(sys.platform != "linux", reason="Requires the Linux terminal driver")
def test_fullscreen_keyboard_keeps_working_after_first_key() -> None:
    import fcntl
    import pty
    import struct
    import termios

    source = (
        "from XBotv2.tui.tests.factories import ScriptedBackend, tui_app\n"
        "tui_app(ScriptedBackend()).run()\n"
    )
    env = dict(os.environ, TERM="xterm-256color")
    env.pop("TEXTUAL_DRIVER", None)
    env.pop("TEXTUAL_DISABLE_KITTY_KEY", None)
    master, slave = pty.openpty()
    output = bytearray()

    def read_until(marker: bytes) -> None:
        deadline = monotonic() + 5
        while marker not in re.sub(rb"\x1b\[[0-?]*[ -/]*[@-~]", b"", output):
            remaining = deadline - monotonic()
            assert remaining > 0 and select.select([master], [], [], remaining)[0], marker
            output.extend(os.read(master, 65536))

    try:
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
        with subprocess.Popen(
            [sys.executable, "-c", source], stdin=slave, stdout=slave, stderr=slave, env=env,
        ) as child:
            try:
                read_until(b"Ask XBot anything")
                negotiation = re.search(rb"\x1b\[>(\d+)u", output)
                assert negotiation is not None
                flags = int(negotiation[1])
                assert not termios.tcgetattr(slave)[3] & termios.ECHO
                output.clear()
                os.write(master, b"q")
                read_until(b"q")
                if flags & 2:
                    os.write(master, b"\x1b[113;1:3u")
                output.clear()
                os.write(master, b"z")
                read_until(b"z")
                assert flags == 1
            finally:
                child.terminate()
                try:
                    child.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    child.kill()
    finally:
        os.close(slave)
        os.close(master)


class FakeBackend:
    async def close(self) -> None:
        pytest.fail("the client transport plugin owns backend disposal")


def commands_port():
    return CommandsService(ownership="caller")


def launch(**overrides) -> TextualTuiConfig:
    return TextualTuiConfig(
        session_id="resume-me",
        thread_id="main",
        **overrides,
    )


class FakeApp:
    def __init__(self, **kwargs) -> None:
        self.kwargs = kwargs
        self.exit_reason = None
        self.run_error = None
        self.factory_after_run = None

    async def run_async(self, **kwargs) -> None:
        self.run_kwargs = kwargs
        self.gc_thresholds = gc.get_threshold()
        loop = asyncio.get_running_loop()
        loop.set_task_factory(lambda _loop, coro, **kwargs: asyncio.Task(coro, **kwargs))
        if self.run_error:
            raise self.run_error
        self.factory_after_run = loop.get_task_factory()

    def exit(self, *, message: str) -> None:
        self.exit_reason = message


@pytest.fixture
def fake_app(monkeypatch):
    apps = []

    def construct(**kwargs):
        app = FakeApp(**kwargs)
        apps.append(app)
        return app

    monkeypatch.setattr(terminal_module, "TuiApp", construct)
    return apps


async def test_adapter_builds_app_from_launch_and_plugin_config(fake_app) -> None:
    backend = FakeBackend()
    adapter = terminal_module.TextualTerminalClient(
        backend=backend,
        commands=commands_port(),
        config=launch(render_interval=0.25, transcript_limit=80),
        launch=terminal_module.TerminalLaunch(workspace="/workspace", agent="Reviewer"),
    )

    await adapter.run()

    assert len(fake_app) == 1
    app = fake_app[0]
    assert app.kwargs["backend"] is backend
    assert app.kwargs["workspace"] == "/workspace"
    assert app.kwargs["render_interval"] == 0.25
    assert app.kwargs["transcript_limit"] == 80
    assert app.run_kwargs == {"inline": False, "inline_no_clear": False}
    transport = app.kwargs["config"]
    assert transport.session_id == "resume-me"
    assert transport.thread_id == "main"
    assert transport.agent == "Reviewer"
    assert transport.workspace_root == "/workspace"
    assert transport.mode == "resume"
    assert transport.history_window == DEFAULT_HISTORY_WINDOW
    assert transport.history_retention == DEFAULT_HISTORY_RETENTION


async def test_adapter_uses_new_session_defaults_and_launch_overrides(fake_app) -> None:
    backend = FakeBackend()
    adapter = terminal_module.TextualTerminalClient(
        backend=backend,
        commands=commands_port(),
        config=TextualTuiConfig(
            session_id="",
            history_window=17,
            history_retention=300,
        ),
    )

    await adapter.run()

    transport = fake_app[0].kwargs["config"]
    assert transport.session_id == ""
    assert transport.mode == "new"
    assert transport.history_window == 17
    assert transport.history_retention == 300


async def test_adapter_uses_inline_when_requested(fake_app) -> None:
    adapter = terminal_module.TextualTerminalClient(
        backend=FakeBackend(), commands=commands_port(),
        config=TextualTuiConfig(fullscreen=False),
    )
    await adapter.run()
    assert fake_app[0].run_kwargs == {"inline": True, "inline_no_clear": True}


@pytest.mark.parametrize("fails", [False, True])
async def test_adapter_restores_event_loop_factory_after_textual_run(
    fake_app, fails: bool
) -> None:
    adapter = terminal_module.TextualTerminalClient(
        backend=FakeBackend(),
        commands=commands_port(),
        config=launch(),
    )
    marker = lambda _loop, coro, **kwargs: asyncio.Task(coro, **kwargs)
    loop = asyncio.get_running_loop()
    thresholds = gc.get_threshold()
    loop.set_task_factory(marker)
    if fails:
        fake_app[0].run_error = RuntimeError("render failed")

    try:
        if fails:
            with pytest.raises(RuntimeError, match="render failed"):
                await adapter.run()
        else:
            await adapter.run()
        assert loop.get_task_factory() is marker
        assert gc.get_threshold() == thresholds
        assert fake_app[0].gc_thresholds[1:] == thresholds[1:]
        assert fake_app[0].gc_thresholds[0] >= thresholds[0]
    finally:
        loop.set_task_factory(None)


async def test_stop_request_is_forwarded_to_textual_app(fake_app) -> None:
    adapter = terminal_module.TextualTerminalClient(
        backend=FakeBackend(),
        commands=commands_port(),
        config=launch(),
    )

    adapter.request_stop("host shutdown")

    assert fake_app[0].exit_reason == "host shutdown"
