"""Adapt the Textual app to the generic async terminal-client contract."""

from __future__ import annotations

import asyncio
import gc
from pathlib import Path

from textual._xterm_parser import XTermParser
from textual.app import App, ComposeResult
from textual.widgets import Static

from XBotv2.commands.api.contracts import CommandsPort
from XBotv2.config.api.overlay import PluginOverlayDocument, read_overlay_file, write_overlay_file
from XBotv2.config.api.protocol import OVERLAY_RESOURCE
from XBotv2.config.api.resources import (
    ConfigurationCatalog,
    ConfigurationDocument,
    ConfigurationResource,
)
from XBotv2.loader.api.tree import OverlayYamlError
from XBotv2.tui.api.service import LocalSessionNavigation, TerminalLaunch
from XBotv2.tui.impl.app import TuiApp
from XBotv2.tui.impl.config import TextualTuiConfig
from XBotv2.tui.impl.preferences import read_status_line
from XBotv2.tui.impl.transport import (
    SessionBackend,
    TransportConfig,
)
from XBotv2.tui.impl.view.settings import SettingsPanel


class TextualTerminalClient:
    def __init__(
        self,
        *,
        backend: SessionBackend,
        commands: CommandsPort,
        config: TextualTuiConfig,
        launch: TerminalLaunch | None = None,
        local_navigation: LocalSessionNavigation | None = None,
        history_path: Path | None = None,
        status_line_path: Path | None = None,
    ) -> None:
        session_id = config.session_id
        launch = launch or TerminalLaunch()
        self.app = TuiApp(
            backend=backend,
            commands=commands,
            config=TransportConfig(
                session_id=session_id or "",
                thread_id=config.thread_id,
                agent=launch.agent,
                history_window=config.history_window,
                history_retention=config.history_retention,
                workspace_root=launch.workspace,
                mode=(
                    "resume" if session_id and not (local_navigation and local_navigation.open_unactivated)
                    else "new"
                ),
            ),
            workspace=launch.workspace or "",
            status_line=read_status_line(status_line_path, config.status_line) if status_line_path else config.status_line,
            status_line_path=status_line_path,
            history_path=history_path,
            transcript_limit=config.transcript_limit,
            expanded_block_lines=config.expanded_block_lines,
            render_interval=config.render_interval,
            local_navigation=local_navigation,
        )
        self.fullscreen = config.fullscreen

    async def run(self) -> None:
        await _run_app(self.app, inline=not self.fullscreen, inline_no_clear=not self.fullscreen)

    def request_stop(self, reason: str) -> None:
        self.app.exit(message=reason)


class OverlayRepairApp(App[None]):
    CSS = "#problem { height: auto; padding: 0 1; color: $warning; }"

    def __init__(self, error: OverlayYamlError) -> None:
        super().__init__()
        self.error = error
        self.saved = False
        resource = ConfigurationResource(
            id=OVERLAY_RESOURCE,
            title="Plugin overlay",
            scopes=(error.scope,),
            format="yaml",
            description="Reopen XBot to apply the change.",
        )
        self.editor = SettingsPanel(
            ConfigurationCatalog(resources=(resource,)),
            read=self._read,
            save=self._save,
        )
        self.editor.on_result = lambda _: self.exit()

    def compose(self) -> ComposeResult:
        yield Static(f"warning(config) {self.error}", id="problem", markup=False)
        yield self.editor

    async def _read(self, resource_id, *, scope) -> ConfigurationDocument:
        draft = read_overlay_file(self.error.path, self.error.scope)
        return ConfigurationDocument(
            id=resource_id,
            scope=scope,
            revision=draft.revision,
            content=draft.text,
            source=str(self.error.path),
        )

    async def _save(self, document: ConfigurationDocument) -> ConfigurationDocument:
        if not isinstance(document.content, str):
            raise ValueError("The plugin overlay expects YAML text")
        saved = write_overlay_file(
            self.error.path,
            PluginOverlayDocument(self.error.scope, document.revision, document.content),
        )
        self.saved = True
        return document.model_copy(update={"revision": saved.revision, "content": saved.text})


async def _run_app(app: App, **options) -> None:
    loop = asyncio.get_running_loop()
    task_factory = loop.get_task_factory()
    parse_mouse_code = XTermParser.parse_mouse_code

    def parse_mouse(parser: XTermParser, code: str):
        # A tmux resize can report zero pixels. Textual 8.2.8 divides by
        # that size on the input thread. Use cell coordinates until a valid report.
        pixel_size = getattr(parser, "terminal_pixel_size", None)
        if pixel_size is not None and min(pixel_size) <= 0:
            parser.terminal_pixel_size = None
        return parse_mouse_code(parser, code)

    XTermParser.parse_mouse_code = parse_mouse
    thresholds = gc.get_threshold()
    # One Textual layout can create thousands of short-lived geometry objects.
    # Let them die within a frame before the collector promotes them.
    tune_gc = 0 < thresholds[0] < 12_000 and gc.isenabled()
    try:
        if tune_gc:
            gc.set_threshold(12_000, *thresholds[1:])
        await app.run_async(**options)
    finally:
        if tune_gc:
            gc.set_threshold(*thresholds)
        XTermParser.parse_mouse_code = parse_mouse_code
        # Textual changes the task factory while it owns the event loop.
        loop.set_task_factory(task_factory)


async def repair_overlay_file(error: OverlayYamlError) -> bool:
    app = OverlayRepairApp(error)
    await _run_app(app)
    return app.saved


__all__ = ["TextualTerminalClient"]
