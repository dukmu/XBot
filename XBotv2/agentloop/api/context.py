"""Public context component contracts owned by Context Builder."""

from __future__ import annotations

from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from typing import Literal, Protocol, TypeAlias

from pydantic import BaseModel, ConfigDict, Field
from xcore.api.services import ServiceKey

from XBotv2.core.api.artifacts import ArtifactStorePort
from XBotv2.core.api.messages import ConversationMessage, RuntimeNoticeMessage
from XBotv2.core.api.provider import ProviderMessage

PromptStage = Literal[
    "system_prefix",
    "system_instructions",
    "system_rules",
    "context_suffix",
]


class RequestContext(BaseModel):
    """Bounded metadata about the latest actual request in a turn."""

    provider: str
    model: str
    turn: int = Field(ge=1)
    step: int = Field(ge=1)
    roles: dict[str, int]
    tools: tuple[str, ...]
    estimated_tokens: int
    context_window: int
    output_reservation: int
    prompt_sources: tuple[str, ...] | None
    compaction_summaries: int | None
    token_breakdown: dict[str, int]
    model_config = ConfigDict(extra="forbid", frozen=True)


@dataclass(frozen=True, slots=True)
class InlinePromptComponent:
    stage: PromptStage
    source: str
    text: str


@dataclass(frozen=True, slots=True)
class FilePromptComponent:
    stage: PromptStage
    source: str
    logical_path: str
    text: str


@dataclass(frozen=True, slots=True)
class HistoryComponent:
    message: ConversationMessage


@dataclass(frozen=True, slots=True)
class RequestNote:
    """Attributed update appended to the working history when its value changes."""

    source: str
    text: str


PromptComponent: TypeAlias = InlinePromptComponent | FilePromptComponent
ContextComponent: TypeAlias = PromptComponent | HistoryComponent | RequestNote


@dataclass(slots=True)
class BuiltContext:
    components: list[ContextComponent]
    _latest: dict[str, str] = field(default_factory=dict)

    def append(self, source: str, text: str) -> None:
        """Append changed context once. An empty value withdraws an earlier contribution."""
        if not source.strip():
            raise ValueError("Context updates require a source")
        self.components.append(RequestNote(source, text))

    def has_update(self, source: str) -> bool:
        """Whether this request already carries a live contribution from ``source``."""
        return source in self._latest


@dataclass(frozen=True, slots=True)
class CompiledContext:
    messages: tuple[ProviderMessage, ...]
    prompt_sources: tuple[str, ...]
    compaction_summaries: int
    canonical_history_count: int = 0
    # Source messages for the compiled history block, in provider message order.
    history_sources: tuple[ConversationMessage, ...] = ()
    additions: tuple[RuntimeNoticeMessage, ...] = ()


class ContextCompiler(Protocol):
    """Compile canonical context components for model requests."""
    async def pin_components(
        self, built_context: BuiltContext, resources: AsyncExitStack, *,
        artifacts: ArtifactStorePort | None = None,
    ) -> None: ...

    def compile_history(self, message: ConversationMessage) -> ProviderMessage: ...


CONTEXT_BUILDER: ServiceKey[ContextCompiler] = ServiceKey("context_builder")
