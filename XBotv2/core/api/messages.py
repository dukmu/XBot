"""Canonical persisted conversation messages.

Provider roles are produced by the context compiler. These classes model the
conversation itself and contain no transport envelope or provider metadata bag.
"""

from __future__ import annotations

from typing import Literal, TypeAlias
from pydantic import BaseModel, ConfigDict, Field
from XBotv2.core.api.artifacts import ArtifactRef
from XBotv2.core.api.domain import MessageId, ModelExchange, ToolTiming
from XBotv2.core.api.parts import MediaPart, ReasoningPart, TextPart
from XBotv2.core.api.tools import ToolCall, ToolCallRef, ToolFailed, ToolOutcome, ToolSucceeded

TextContent: TypeAlias = TextPart | MediaPart
AssistantContent: TypeAlias = TextPart | ReasoningPart | ToolCall


class HumanInputMessage(BaseModel):
    kind: Literal["human_input"] = "human_input"
    id: MessageId = Field(min_length=1)
    parts: tuple[TextContent, ...]
    artifacts: tuple[ArtifactRef, ...] = ()
    steering: bool = False
    model_config = ConfigDict(extra="forbid", frozen=True)


class RuntimeNoticeMessage(BaseModel):
    kind: Literal["runtime_notice"] = "runtime_notice"
    id: MessageId = Field(min_length=1)
    source: str
    event: str
    parts: tuple[TextContent, ...]
    artifacts: tuple[ArtifactRef, ...] = ()
    model_config = ConfigDict(extra="forbid", frozen=True)


class AssistantMessage(BaseModel):
    kind: Literal["assistant"] = "assistant"
    id: MessageId = Field(min_length=1)
    parts: tuple[AssistantContent, ...]
    exchange: ModelExchange
    model_config = ConfigDict(extra="forbid", frozen=True)


class ToolMessage(BaseModel):
    kind: Literal["tool"] = "tool"
    id: MessageId = Field(min_length=1)
    call: ToolCallRef
    outcome: ToolOutcome
    timing: ToolTiming
    model_config = ConfigDict(extra="forbid", frozen=True)


class CompactionSummaryMessage(BaseModel):
    kind: Literal["compaction_summary"] = "compaction_summary"
    id: MessageId = Field(min_length=1)
    summary: str
    user_excerpts: tuple[str, ...] = Field(default=(), exclude_if=lambda items: not items)
    model_config = ConfigDict(extra="forbid", frozen=True)


ConversationMessage: TypeAlias = (
    HumanInputMessage
    | RuntimeNoticeMessage
    | AssistantMessage
    | ToolMessage
    | CompactionSummaryMessage
)


def message_artifacts(message: ConversationMessage) -> list[ArtifactRef]:
    if isinstance(message, (HumanInputMessage, RuntimeNoticeMessage)):
        content = message
    elif isinstance(message, ToolMessage) and isinstance(
        message.outcome, (ToolSucceeded, ToolFailed)
    ):
        content = message.outcome.output
    else:
        return []
    return [
        *content.artifacts,
        *(part.artifact for part in content.parts if isinstance(part, MediaPart)),
    ]


# Resolve the execution envelope's forward reference after the canonical
# ToolMessage has been declared; the two domain modules otherwise form a
# natural cycle (ToolOutcome belongs to tools, ToolExecution points back to
# the persisted ToolMessage).
from XBotv2.core.api.tools import ToolExecution as _ToolExecution
_ToolExecution.model_rebuild(_types_namespace={"ToolMessage": ToolMessage})
