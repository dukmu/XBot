"""Session configuration service (``ctx.settings``).

Provides the user context resolved by the config plugin from its tree config
and path-bound runtime config parsing for applications.  Provider
definitions are not read here — they live in the ``llm`` plugin's tree
config and are served through ``ctx.llm``.
"""

from __future__ import annotations

import logging
from pathlib import Path
from pydantic import JsonValue

from XBotv2.config.api.tree import load_plugin_tree as resolve_plugin_tree

logger = logging.getLogger("xbotv2.config")

from XBotv2.config.api.contracts import (
    ConfigPluginConfig,
    PluginConfigConflict,
    SessionPluginConfig,
    SettingsPort,
)
from XBotv2.config.api.overlay import read_overlay_file
from XBotv2.config.impl.plugin_catalog import edit_plugin_overrides, overrides_from
from XBotv2.config.impl.session_overlay import save_overlay
from XBotv2.core.api.file_io import run_file_io
from XBotv2.loader.api.contracts import PluginOverlay, PluginTree
from XBotv2.core.api.domain import UserContext
from XBotv2.core.api.runtime_logging import RuntimeLog
from XBotv2.core.api.paths import RuntimePaths
from XBotv2.session.api.contracts import SESSIONS
from xcore.api.context import Context


class ConfigService(SettingsPort):
    """Path-bound configuration reader with a resolved user context."""

    def __init__(
        self,
        paths: RuntimePaths,
        *,
        session_id: str,
        thread_id: str = "main",
        workspace_root: Path,
        events: Context,
        runtime_log: RuntimeLog,
        extra_plugins: list[dict[str, JsonValue]] | None = None,
        plugin_dirs: list[Path | str] | None = None,
        no_plugins: bool = False,
        runtime_overrides: PluginOverlay | None = None,
    ) -> None:
        self.paths = paths
        self.session_id = session_id
        self.thread_id = thread_id
        self.workspace_root = workspace_root
        self.events = events
        self._log = runtime_log.bind("config", session_id=session_id)
        self._extra_plugins = extra_plugins or []
        self._plugin_dirs = plugin_dirs or []
        self._no_plugins = no_plugins
        self._runtime_overrides = runtime_overrides

    def user_context(self) -> UserContext:
        """Read the user identity from the live resolved Config declaration."""
        tree = self.load_plugin_tree(self.workspace_root, self.session_id)
        entry = tree.entry("config")
        if entry is None or entry.disabled:
            raise RuntimeError(
                "The resolved plugin tree has no enabled 'config' entry; "
                "cannot resolve the user context"
            )
        return ConfigPluginConfig.model_validate(entry.config).user

    def load_plugin_tree(
        self, workspace: Path, session_id: str, thread_id: str | None = None
    ) -> PluginTree:
        return resolve_plugin_tree(
            self.paths,
            workspace,
            session_id,
            thread_id=self.thread_id if thread_id is None else thread_id,
            extra_plugins=self._extra_plugins,
            plugin_dirs=self._plugin_dirs,
            no_plugins=self._no_plugins,
            runtime_overrides=self._runtime_overrides,
        )

    def memory(self) -> str:
        if not self.paths.memory_file.exists():
            return ""
        return self.paths.memory_file.read_text(encoding="utf-8")

    def plugin_config(self, plugin_id: str) -> SessionPluginConfig:
        path = self.paths.session(self.session_id).config_file
        source = read_overlay_file(path, "session")
        entry = self.load_plugin_tree(self.workspace_root, self.session_id).entry(plugin_id)
        if entry is None or entry.disabled:
            raise ValueError(f"Plugin {plugin_id!r} is inactive for this thread")
        return SessionPluginConfig(
            dict(entry.config), overrides_from(source, plugin_id), source.revision
        )

    async def replace_plugin_config(
        self, plugin_id: str, revision: str, overrides: dict[str, JsonValue]
    ) -> None:
        path = self.paths.session(self.session_id).config_file
        document = await run_file_io(read_overlay_file, path, "session")
        if document.revision != revision:
            raise PluginConfigConflict("Plugin overlay changed on disk; reload before saving.")
        draft = await run_file_io(edit_plugin_overrides, document, plugin_id, overrides)
        await save_overlay(
            self.paths, self.workspace_root, draft, self.session_id, self.thread_id,
            self.events.require(SESSIONS), changed_plugin=plugin_id,
        )



__all__ = ["ConfigService"]
