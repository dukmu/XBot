"""Typed notifications owned by the active Agent capability."""

from __future__ import annotations

from dataclasses import dataclass, field
from collections.abc import Callable
from pydantic import JsonValue
from xcore.api.events import EventKey
from XBotv2.core.api.domain import ResolvedRuntimeSelection
from XBotv2.session.api.contracts import SessionKey

@dataclass(frozen=True, slots=True)
class AgentConfigured:
    runtime_selection: ResolvedRuntimeSelection
    session_key: SessionKey


AGENT_CONFIGURED = EventKey[AgentConfigured]("agent/configured")

@dataclass(slots=True)
class AgentPluginSettings:
    validators: dict[str, Callable[[dict[str, JsonValue]], object]] = field(default_factory=dict)


COLLECT_AGENT_PLUGIN_SETTINGS = EventKey[AgentPluginSettings]("agent/collect-plugin-settings")

__all__ = ["AGENT_CONFIGURED", "AgentConfigured", "AgentPluginSettings", "COLLECT_AGENT_PLUGIN_SETTINGS"]
