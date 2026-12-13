"""The selected client profile composes Textual from public services."""

from __future__ import annotations

import asyncio
import threading

import XBotv2.client as client_module
from XBotv2.core.api.paths import RuntimePaths
from XBotv2.runtime import open_runtime
from XBotv2.tui.api.service import TERMINAL_CLIENT, TERMINAL_LAUNCH, TerminalLaunch
from XBotv2.tui.impl.app import TuiApp
from XBotv2.tui.impl.terminal import TextualTerminalClient


async def test_client_profile_provides_one_api_client_and_textual_terminal(
    monkeypatch, tmp_path
) -> None:
    identities = []

    class FakeClient:
        closed = False

        def __init__(self, base_url: str, *, uds_path: str | None) -> None:
            self.base_url = base_url
            self.uds_path = uds_path
            self.identity = (asyncio.get_running_loop(), threading.get_ident())

        async def close(self) -> None:
            self.closed = True
            identities.append(("close", asyncio.get_running_loop(), threading.get_ident()))

    async def run_app(self, *, inline: bool, inline_no_clear: bool) -> None:
        assert inline == inline_no_clear
        identities.append(("run", asyncio.get_running_loop(), threading.get_ident()))

    monkeypatch.setattr(TuiApp, "run_async", run_app)

    monkeypatch.setattr(client_module, "XBotClient", FakeClient)
    paths = RuntimePaths.from_data_dir(tmp_path / "state")
    paths.config_dir.mkdir(parents=True)
    (paths.config_dir / "plugins.yaml").write_text(
        "- id: textual-tui\n"
        "  config:\n"
        "    history_window: 17\n"
        "    session_id: configured-session\n",
        encoding="utf-8",
    )
    context = await open_runtime(
        paths=paths, profile="client", client_url="http://127.0.0.1:4196",
        client_uds_path=str(tmp_path / "client.sock"),
        services={TERMINAL_LAUNCH: TerminalLaunch(workspace=str(tmp_path), agent="Explorer")},
    )
    try:
        api = context.require("client_api")
        terminal = context.require(TERMINAL_CLIENT)
        assert isinstance(api, FakeClient)
        assert isinstance(terminal, TextualTerminalClient)
        commands = context.require("commands")
        local_commands = {command.name for command in commands.all()}
        assert local_commands >= {
            "help",
            "session",
            "thread",
            "export",
            "import",
            "status",
            "statusline",
        }
        assert local_commands.isdisjoint(
            {"provider", "model", "agent", "thinking", "approve", "deny", "answer"}
        )
        assert api.base_url == "http://127.0.0.1:4196"
        assert api.uds_path == str(tmp_path / "client.sock")
        assert terminal.app.transport_config.history_window == 17
        assert terminal.app.transport_config.session_id == "configured-session"
        assert terminal.app.transport_config.workspace_root == str(tmp_path)
        assert terminal.app.transport_config.agent == "Explorer"
        assert not context.has("client_launch")
        assert not api.closed
        await terminal.run()
    finally:
        await context.close()

    assert api.closed
    assert identities == [
        ("run", api.identity[0], api.identity[1]),
        ("close", api.identity[0], api.identity[1]),
    ]
    assert commands.all() == ()
