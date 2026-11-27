"""Public Python surface for installed XBot plugins."""

from dataclasses import dataclass
from typing import Any, Callable, Generic, TypeVar

from pydantic import BaseModel
from xcore.api.context import Context
from xcore.api.services import ServiceKey

from XBotv2.agentloop.api.contracts import TOOLS, ToolsPort
from XBotv2.core.api.tools import Tool, ToolOutcome, succeeded_text

ConfigT = TypeVar("ConfigT", bound=BaseModel)


@dataclass(frozen=True, eq=False, slots=True)
class PluginFacet(Generic[ConfigT]):
    """Declare one lifecycle facet and its typed configuration and services."""

    name: str
    Config: type[ConfigT]
    apply: Callable[[Context, ConfigT], object]
    inject: tuple[ServiceKey[Any], ...] = ()
    provide: tuple[ServiceKey[Any], ...] = ()
    supports_subagents: bool = False
    required_in_subagents: bool = False


__all__ = [
    "Context", "PluginFacet", "ServiceKey", "TOOLS", "Tool", "ToolOutcome", "ToolsPort",
    "succeeded_text",
]
