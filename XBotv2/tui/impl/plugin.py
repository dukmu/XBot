"""Provide Textual as the terminal client in the client plugin profile."""

from __future__ import annotations

from xcore.api.context import Context

from XBotv2.commands.api.contracts import COMMANDS
from XBotv2.loader.api.facets import facet
from XBotv2.tui.api.service import LOCAL_SESSION_NAVIGATION, TERMINAL_CLIENT, TERMINAL_LAUNCH
from XBotv2.tui.impl.commands import register_client_commands
from XBotv2.tui.impl.config import TextualTuiConfig
from XBotv2.tui.impl.terminal import TextualTerminalClient


@facet(
    inject=('client_api', COMMANDS),
    optional=(LOCAL_SESSION_NAVIGATION, TERMINAL_LAUNCH, 'runtime_paths'),
    provide=(TERMINAL_CLIENT,),
    config=TextualTuiConfig,
)
def mount_process(ctx: Context, config: TextualTuiConfig) -> None:
    paths = ctx.get("runtime_paths", strict=False)
    commands = ctx.require(COMMANDS)
    terminal = TextualTerminalClient(
        backend=ctx.require("client_api"),
        commands=commands,
        config=config,
        launch=ctx.get(TERMINAL_LAUNCH, strict=False),
        local_navigation=ctx.get(LOCAL_SESSION_NAVIGATION, strict=False),
        history_path=paths.data_dir / "tui" / "history.json" if paths else None,
        status_line_path=paths.config_dir / "textual-statusline.json" if paths else None,
    )
    register_client_commands(commands, terminal.app)
    ctx.set(TERMINAL_CLIENT, terminal)
