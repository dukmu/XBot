"""Notifications for persisted configuration edits."""

from dataclasses import dataclass

from xcore.api.events import EventKey


@dataclass(frozen=True, slots=True)
class PluginConfigChanged:
    plugin_id: str


PLUGIN_CONFIG_CHANGED: EventKey[PluginConfigChanged] = EventKey("config/plugin-changed")
