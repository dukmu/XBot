"""Save a configuration overlay with session ownership and notifications."""

import logging
from pathlib import Path

from XBotv2.config.api.events import PLUGIN_CONFIG_CHANGED, PluginConfigChanged
from XBotv2.config.api.contracts import PluginConfigConflict
from XBotv2.config.api.overlay import (
    PluginOverlayDocument,
    validate_overlay_document,
)
from XBotv2.config.impl.plugin_catalog import (
    read_overlay_document,
    write_overlay_document,
)
from XBotv2.core.api.paths import RuntimePaths
from XBotv2.core.api.file_io import run_file_io
from XBotv2.core.api.errors import OperationError
from XBotv2.session.api.contracts import SessionsPort


logger = logging.getLogger(__name__)


async def save_overlay(
    paths: RuntimePaths,
    workspace: Path | str,
    document: PluginOverlayDocument,
    session_id: str,
    thread_id: str,
    sessions: SessionsPort,
    *,
    changed_plugins: tuple[str, ...] = (),
) -> PluginOverlayDocument:
    if document.scope != "session":
        return await run_file_io(write_overlay_document, paths, workspace, document, session_id)

    validate_overlay_document(document.text)
    async with sessions.hold_session_writer(session_id, thread_id) as thread:
        current = await run_file_io(read_overlay_document, paths, workspace, "session", session_id)
        if current.revision != document.revision:
            raise PluginConfigConflict("Plugin overlay changed on disk; reload before saving.")
        saved = current
        if not changed_plugins or document.text != current.text:
            # Ensure a saved file remains reachable after a crash or an immediate close.
            await thread.ensure()
            saved = await run_file_io(write_overlay_document, paths, workspace, document, session_id)
        if changed_plugins:
            failed = False
            for scope in await sessions.scopes(session_id):
                for plugin in changed_plugins:
                    try:
                        await scope.emit(PLUGIN_CONFIG_CHANGED, PluginConfigChanged(plugin))
                    except Exception:
                        failed = True
                        logger.exception("Could not refresh %s in %s", plugin, scope.name)
            if failed:
                raise OperationError(
                    "configuration_refresh_failed",
                    "Configuration was saved. Retry to refresh active threads.",
                    retryable=True,
                    details={"revision": saved.revision},
                )
        return saved
