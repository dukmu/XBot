"""Provide Textual as the terminal client in the client plugin profile."""

from __future__ import annotations
from XBotv2.commands.api.contracts import COMMANDS
from XBotv2.tui.api.service import LOCAL_SESSION_NAVIGATION, TERMINAL_CLIENT

from xcore.api.context import Context
from XBotv2.tui.impl.commands import register_client_commands
from XBotv2.tui.impl.config import TextualTuiConfig
from XBotv2.tui.impl.terminal import TextualTerminalClient


def mount_process(ctx: Context, config: TextualTuiConfig) -> None:
    paths = ctx.get("runtime_paths", strict=False)
    commands = ctx.require(COMMANDS)
    terminal = TextualTerminalClient(
        backend=ctx.require("client_api"),
        commands=commands,
        config=config,
        local_navigation=ctx.get(LOCAL_SESSION_NAVIGATION, strict=False),
        status_line_path=paths.config_dir / "textual-statusline.json" if paths else None,
    )
    register_client_commands(commands, terminal.app)
    ctx.set(TERMINAL_CLIENT, terminal)


mount_process.inject = {
    "required": ["client_api", COMMANDS],
    "optional": [LOCAL_SESSION_NAVIGATION, "runtime_paths"],
}
mount_process.provide = (TERMINAL_CLIENT,)
mount_process.Config = TextualTuiConfig
