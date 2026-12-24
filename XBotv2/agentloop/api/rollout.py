"""Committed mutations and execution facts in the Python thread rollout."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Annotated, Literal, TypeAlias

from pydantic import BaseModel, ConfigDict, Field

from XBotv2.agentloop.api.contracts import InboxMutation
from XBotv2.core.api.domain import ResolvedModelSelection
from XBotv2.agentloop.api.turns import LoopTurnEnded
from XBotv2.core.api.history import DurableEvent
from XBotv2.core.api.messages import ConversationMessage
from XBotv2.core.api.provider import ProviderMessage, ProviderSystem, ToolSchema


class _Event(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class MessagesCommitted(_Event):
    kind: Literal["messages_committed"] = "messages_committed"
    messages: tuple[ConversationMessage, ...] = Field(min_length=1)
    starts_turn: bool = False


class InputPromoted(_Event):
    kind: Literal["input_promoted"] = "input_promoted"
    input_id: str = Field(min_length=1)
    starts_turn: bool = False


class HistoryEdited(_Event):
    kind: Literal["history_edited"] = "history_edited"
    source_ids: tuple[str, ...] = Field(min_length=1)
    messages: tuple[ConversationMessage, ...]
    operation: str
    preserve_transcript: bool


class TransactionRecorded(_Event):
    kind: Literal["transaction_recorded"] = "transaction_recorded"
    event: DurableEvent
    timestamp: datetime


class InboxUpdated(_Event):
    kind: Literal["inbox_updated"] = "inbox_updated"
    change: Annotated[InboxMutation, Field(discriminator="kind")]


class ExecutionStarted(_Event):
    kind: Literal["execution_started"] = "execution_started"
    turn_id: str
    input_ids: tuple[str, ...]


class ExecutionInputsAdded(_Event):
    kind: Literal["execution_inputs_added"] = "execution_inputs_added"
    turn_id: str
    input_ids: tuple[str, ...] = Field(min_length=1)


class ExecutionFinished(_Event):
    kind: Literal["execution_finished"] = "execution_finished"
    turn_id: str
    status: Literal["completed", "failed", "cancelled", "interrupted"]
    final_message_id: str | None = None


class TurnEndedRecorded(_Event):
    kind: Literal["turn_ended_recorded"] = "turn_ended_recorded"
    event: LoopTurnEnded


class ExecutionInterrupted(_Event):
    kind: Literal["execution_interrupted"] = "execution_interrupted"
    turn_ids: tuple[str, ...] = Field(min_length=1)


class ForkProjected(_Event):
    kind: Literal["fork_projected"] = "fork_projected"


class LiteralContext(_Event):
    kind: Literal["literal"] = "literal"
    message: ProviderMessage


class RequestHeaderChanged(_Event):
    kind: Literal["request_header_changed"] = "request_header_changed"
    selection: ResolvedModelSelection
    tools: tuple[ToolSchema, ...]
    deferred_tools: tuple[ToolSchema, ...] = Field(default=(), exclude_if=lambda value: not value)


class SystemPromptChanged(_Event):
    kind: Literal["system_prompt_changed"] = "system_prompt_changed"
    message: ProviderSystem | None


class HistorySpan(_Event):
    """A zero-based, half-open range in the current durable working set."""

    kind: Literal["history_span"] = "history_span"
    start: int = Field(ge=0)
    stop: int = Field(gt=0)


class LiteralSpan(_Event):
    """A half-open range of earlier literal context in definition order."""

    kind: Literal["literal_span"] = "literal_span"
    start: int = Field(ge=0)
    stop: int = Field(gt=0)


RequestComponent: TypeAlias = Annotated[HistorySpan | LiteralContext | LiteralSpan, Field(discriminator="kind")]


class RequestStarted(_Event):
    """Use the preceding request header and leading system message at this log position."""

    kind: Literal["request_started"] = "request_started"
    turn: int = Field(ge=1)
    step: int = Field(ge=1)
    response_id: str
    turn_id: str
    history_revision: int | None = Field(ge=0)
    context: tuple[RequestComponent, ...]
    estimated_input_tokens: int = Field(ge=0)


class ModelRequestFailed(_Event):
    """Diagnostic record. The indexed thread execution has its own outcome."""

    kind: Literal["model_request_failed"] = "model_request_failed"
    response_id: str
    error_type: str


RolloutEvent: TypeAlias = Annotated[
    MessagesCommitted
    | InputPromoted
    | HistoryEdited
    | TransactionRecorded
    | InboxUpdated
    | ExecutionStarted
    | ExecutionInputsAdded
    | ExecutionFinished
    | TurnEndedRecorded
    | ExecutionInterrupted
    | ForkProjected
    | RequestHeaderChanged
    | SystemPromptChanged
    | RequestStarted
    | ModelRequestFailed,
    Field(discriminator="kind"),
]


class RolloutBatch(_Event):
    version: Literal[2] = 2
    sequence: int = Field(gt=0)
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    events: tuple[RolloutEvent, ...] = Field(min_length=1)
