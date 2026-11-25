"""Adapt the Textual app to the generic async terminal-client contract."""

from __future__ import annotations

import asyncio

from XBotv2.commands.api.contracts import CommandsPort
from XBotv2.tui.impl.app import TuiApp
from XBotv2.tui.impl.config import TextualTuiConfig
from XBotv2.tui.impl.transport import (
    SessionBackend,
    TransportConfig,
)


class TextualTerminalClient:
    def __init__(
        self,
        *,
        backend: SessionBackend,
        commands: CommandsPort,
        config: TextualTuiConfig,
    ) -> None:
        session_id = config.session_id
        self.app = TuiApp(
            backend=backend,
            commands=commands,
            config=TransportConfig(
                session_id=session_id or "",
                thread_id=config.thread_id,
                agent=config.agent,
                history_window=config.history_window,
                history_retention=config.history_retention,
                workspace_root=config.workspace,
                mode="resume" if session_id else "new",
            ),
            workspace=config.workspace or "",
            startup_notice=config.startup_notice,
            model_warning=config.model_warning,
            status_line=config.status_line,
            transcript_limit=config.transcript_limit,
            render_interval=config.render_interval,
        )
        self.fullscreen = config.fullscreen

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        task_factory = loop.get_task_factory()
        try:
            await self.app.run_async(
                inline=not self.fullscreen,
                inline_no_clear=not self.fullscreen,
            )
        finally:
            # Textual 8.2 sets eager_task_factory on the running loop and leaves
            # it there. The plugin host must not inherit that global mutation.
            loop.set_task_factory(task_factory)

    def request_stop(self, reason: str) -> None:
        self.app.exit(message=reason)


__all__ = ["TextualTerminalClient"]
