"""Configuration contracts shared with plugin owners."""

from __future__ import annotations

from xcore.api.services import ServiceKey
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol
from pydantic import Field, JsonValue
import XBotv2.core.api.domain as domain
from XBotv2.core.api.domain import StrictModel
from XBotv2.loader.api.contracts import PluginTree
from XBotv2.agentloop.api.contracts import AllTools, ToolSelection


class ConfigPluginConfig(StrictModel):
    """Configuration owned by the configuration plugin itself."""

    user: domain.UserContext = Field(default_factory=domain.UserContext)
    instructions: str = ""


class PluginConfig(StrictModel):
    enabled: bool = True
    config: dict[str, JsonValue] = Field(default_factory=dict)


class RuntimeConfig(StrictModel):
    """Resolved scalar inputs consumed while constructing a runtime selection."""

    enabled_tools: ToolSelection = Field(default_factory=AllTools)
    instructions: str = ""


PluginConfigScope = Literal["global", "workspace", "session"]


class PluginConfigDescriptor(StrictModel):
    """One plugin configuration declaration projected for a generic client."""

    plugin_id: str
    name: str
    editable: bool
    config_schema: dict[str, JsonValue] | None = None
    scope_config: dict[str, JsonValue] = Field(default_factory=dict)
    effective_config: dict[str, JsonValue] = Field(default_factory=dict)
    unavailable_reason: str = ""


class PluginConfigCatalog(StrictModel):
    scope: PluginConfigScope
    workspace_root: str
    revision: str
    applies_to: Literal["new_sessions", "current_session"] = "new_sessions"
    plugins: list[PluginConfigDescriptor] = Field(default_factory=list)


class PluginConfigConflict(RuntimeError):
    """The caller attempted to write an obsolete overlay revision."""


class PluginConfigUnavailable(ValueError):
    """The selected plugin has no generic, producer-declared schema."""


class PatchPluginConfig(StrictModel):
    scope: PluginConfigScope
    revision: str = Field(min_length=1)
    config: dict[str, JsonValue] = Field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class SessionPluginConfig:
    effective: dict[str, JsonValue]
    overrides: dict[str, JsonValue]
    revision: str


class SettingsPort(Protocol):
    """Session-bound configuration service mounted as ``ctx.settings``."""

    def user_context(self) -> domain.UserContext: ...
    def load_plugin_tree(
        self,
        workspace: Path,
        session_id: str,
        thread_id: str | None = None,
    ) -> PluginTree: ...
    def memory(self) -> str: ...
    def plugin_config(self, plugin_id: str) -> SessionPluginConfig: ...
    async def replace_plugin_config(
        self, plugin_id: str, revision: str, overrides: dict[str, JsonValue]
    ) -> None: ...


__all__ = [
    "ConfigPluginConfig",
    "PluginConfig",
    "PatchPluginConfig",
    "PluginConfigCatalog",
    "PluginConfigConflict",
    "PluginConfigDescriptor",
    "PluginConfigScope",
    "PluginConfigUnavailable",
    "RuntimeConfig",
    "SessionPluginConfig",
    "SettingsPort",
]

SETTINGS = ServiceKey[SettingsPort]("settings")
