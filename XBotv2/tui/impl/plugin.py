"""Provide Textual as the terminal client in the client plugin profile."""

from __future__ import annotations
from XBotv2.commands.api.contracts import COMMANDS
from XBotv2.tui.api.service import LOCAL_SESSION_NAVIGATION, TERMINAL_CLIENT

from xcore.api.context import Context
from XBotv2.tui.impl.commands import register_client_commands
from XBotv2.tui.impl.config import TextualTuiConfig
from XBotv2.tui.impl.terminal import TextualTerminalClient


class TextualTuiPlugin:
    name = "xbot.textual_tui"
    Config = TextualTuiConfig
    inject = {
        "required": ["client_api", COMMANDS],
        "optional": [LOCAL_SESSION_NAVIGATION, "runtime_paths"],
    }

    def apply(
        self,
        ctx: Context,
        config: TextualTuiConfig,
    ) -> None:
        paths = ctx.get("runtime_paths", strict=False)
        terminal = TextualTerminalClient(
            backend=ctx.require("client_api"),
            commands=ctx.require(COMMANDS),
            config=config,
            local_navigation=ctx.get(LOCAL_SESSION_NAVIGATION, strict=False),
            status_line_path=paths.config_dir / "textual-statusline.json" if paths else None,
        )
        register_client_commands(ctx.require(COMMANDS), terminal.app)
        ctx.set(TERMINAL_CLIENT, terminal)


def mount_process(ctx, config):
    TextualTuiPlugin().apply(ctx, config)


mount_process.inject = getattr(TextualTuiPlugin, "inject", ())
mount_process.provide = ('terminal_client',)
mount_process.Config = getattr(TextualTuiPlugin, "Config", None)
