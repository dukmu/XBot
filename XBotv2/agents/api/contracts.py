"""Typed session operations owned by the Agent capability."""

from __future__ import annotations

from dataclasses import dataclass
from xcore.api.services import ServiceKey
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol, TypeAlias
from XBotv2.core.api.operations import EmptyRequest, Operation
from XBotv2.core.api.providers import Provider
from XBotv2.core.api.variables import RuntimeVariables
from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator
from XBotv2.core.api.domain import (
    AgentExecutionLimits, GenerationMode, ModelRoute, ResolvedModelSelection,
)
from XBotv2.agentloop.api.contracts import AllTools

if TYPE_CHECKING:
    from XBotv2.agentloop.api.contracts import AgentLoopPort
    from XBotv2.session.api.contracts import ThreadInfo
    from XBotv2.config.api.contracts import RuntimeConfig
    from XBotv2.llm.api.contracts import EffortSelection, ModelSelectionOverride, ProviderSelection

AgentMode = Literal["primary", "subagent", "all"]


class InheritRoute(BaseModel):
    kind: Literal["inherit"] = "inherit"
    model_config = ConfigDict(extra="forbid", frozen=True)


class InheritGeneration(BaseModel):
    kind: Literal["inherit"] = "inherit"
    model_config = ConfigDict(extra="forbid", frozen=True)


class AgentModelPolicy(BaseModel):
    route: ModelRoute | InheritRoute = Field(default_factory=InheritRoute)
    generation: GenerationMode | InheritGeneration = Field(
        default_factory=InheritGeneration
    )
    temperature: float | None = Field(default=None, ge=0)
    max_output_tokens: int | None = Field(default=None, gt=0)
    context_window: int | None = Field(default=None, gt=0)
    model_config = ConfigDict(extra="forbid", frozen=True)


class AgentToolPolicy(BaseModel):
    enabled: tuple[str, ...] | AllTools = Field(default_factory=AllTools)
    disabled: tuple[str, ...] = ()
    model_config = ConfigDict(extra="forbid", frozen=True)


class AgentDefinition(BaseModel):
    name: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
    description: str = Field(min_length=1)
    mode: AgentMode = "subagent"
    prompt: str = ""
    model_policy: AgentModelPolicy = Field(default_factory=AgentModelPolicy)
    limits: AgentExecutionLimits = Field(default_factory=AgentExecutionLimits)
    plugin_config: dict[str, dict[str, JsonValue]] = Field(default_factory=dict)
    tool_policy: AgentToolPolicy = Field(default_factory=AgentToolPolicy)
    hidden: bool = False

    model_config = ConfigDict(extra="forbid", frozen=True)

    @field_validator("description")
    @classmethod
    def _description_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Agent description must not be empty")
        return value

    def supports_thread(self, *, subagent: bool) -> bool:
        return self.mode in ("all", "subagent" if subagent else "primary")


@dataclass(frozen=True, slots=True)
class AgentCreateOptions:
    provider_name: str | None = None
    selected_agent: str | None = None
    agent_definition: AgentDefinition | None = None
    model_override: Provider | None = None
    parent_model: ResolvedModelSelection | None = None
    selection_override: ModelSelectionOverride | None = None


@dataclass(frozen=True, slots=True)
class AgentCatalog:
    active: str
    agents: tuple[AgentDefinition, ...]


class AgentCatalogPort(Protocol):
    def get(self, name: str) -> AgentDefinition | None: ...
    def definitions(self) -> tuple[AgentDefinition, ...]: ...
    def register(self, definition: AgentDefinition, *, overlay: bool = False) -> str: ...
    def register_markdown(
        self,
        directory: Path,
        *,
        variables: RuntimeVariables | None = None,
        overlay: bool = True,
        owner: str | None = None,
    ) -> tuple[str, ...]: ...
    def unregister_owned(
        self,
        owner: str | None = None,
        *,
        overlay: bool = True,
    ) -> list[str]: ...


class AgentRuntimePort(Protocol):
    async def bind(
        self,
        options: AgentCreateOptions,
        launch: ThreadInfo,
    ) -> None: ...
    def active_definition(self) -> AgentDefinition | None: ...
    def current_selection(self) -> AgentSelection: ...
    def runtime_config(self) -> RuntimeConfig: ...
    async def select(self, name: str) -> AgentSelection: ...
    async def select_provider(
        self,
        name: str,
        model: str | None = None,
    ) -> ProviderSelection: ...
    async def select_effort(self, value: str) -> EffortSelection: ...


@dataclass(frozen=True, slots=True)
class SelectAgent:
    name: str


@dataclass(frozen=True, slots=True)
class AgentSelection:
    active: str
    provider: str
    model: str
    model_mode: str
    context_window: int


LIST_AGENTS = Operation(
    "agents/list",
    EmptyRequest,
    AgentCatalog,
)
SELECT_AGENT = Operation(
    "agents/select",
    SelectAgent,
    AgentSelection,
    exclusive=True,
)
__all__ = [
    "AgentCatalog",
    "AgentCatalogPort",
    "AgentCreateOptions",
    "AgentDefinition",
    "AgentMode",
    "AgentModelPolicy",
    "AgentToolPolicy",
    "InheritGeneration",
    "InheritRoute",
    "AgentRuntimePort",
    "AgentSelection",
    "LIST_AGENTS",
    "SELECT_AGENT",
    "SelectAgent",
]

AGENT_CATALOG = ServiceKey[AgentCatalogPort]("agent_catalog")
AGENT_RUNTIME = ServiceKey[AgentRuntimePort]("agent_runtime")
