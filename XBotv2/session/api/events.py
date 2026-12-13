"""Session-owned events published by one live runtime."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue
from xcore.api.events import EventKey

from XBotv2.core.api.domain import InboxTarget, MessageId, ResolvedRuntimeSelection, UsageSnapshot
from XBotv2.agentloop.api.models import HistoryMutation, PendingInputData
from XBotv2.session.api.records import InputRecordPayload
from XBotv2.session.api.contracts import SessionKey


class _SessionEventModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class AgentConfiguredEvent(_SessionEventModel):
    kind: Literal["agent_configured"] = "agent_configured"
    runtime_selection: ResolvedRuntimeSelection


class HistoryUpdatedEvent(_SessionEventModel):
    kind: Literal["history_updated"] = "history_updated"
    operation: str = Field(min_length=1)
    mutation: HistoryMutation


class MessagePublishedEvent(_SessionEventModel):
    kind: Literal["message"] = "message"
    record: InputRecordPayload


class QueueReplacedEvent(_SessionEventModel):
    kind: Literal["queue_updated"] = "queue_updated"
    items: tuple[PendingInputData, ...] = ()


class InputAcceptedEvent(_SessionEventModel):
    kind: Literal["input_accepted"] = "input_accepted"
    message_ids: tuple[MessageId, ...] = Field(min_length=1)
    target: InboxTarget


class InputClaimedEvent(_SessionEventModel):
    kind: Literal["input_claimed"] = "input_claimed"
    message_ids: tuple[MessageId, ...] = Field(min_length=1)


class InputConsumedEvent(_SessionEventModel):
    kind: Literal["input_consumed"] = "input_consumed"
    message_ids: tuple[MessageId, ...] = Field(min_length=1)


@dataclass(slots=True)
class CollectUsage:
    session_id: str
    thread_id: str
    live: bool = False
    value: UsageSnapshot = field(default_factory=UsageSnapshot)


@dataclass(slots=True)
class CollectPendingInteractions:
    values: list[dict[str, JsonValue]] = field(default_factory=list)


@dataclass(slots=True)
class StatusSlots:
    values: dict[str, str] = field(default_factory=dict)

    def add(self, name: str, value: str) -> None:
        name, value = str(name).strip(), str(value).strip()
        if name and value:
            self.values[name] = value


@dataclass(slots=True)
class CollectCatalogCursor:
    value: int = 0


COLLECT_USAGE: EventKey[CollectUsage] = EventKey("session/collect-usage")
COLLECT_PENDING_INTERACTIONS: EventKey[CollectPendingInteractions] = EventKey(
    "session/collect-pending-interactions"
)
COLLECT_STATUS_SLOTS: EventKey[StatusSlots] = EventKey("session/collect-status-slots")
COLLECT_CATALOG_CURSOR: EventKey[CollectCatalogCursor] = EventKey("session/collect-catalog-cursor")
# Handlers return a reason while owned work prevents an idle unload.
DEFER_IDLE_UNLOAD: EventKey[SessionKey] = EventKey("session/defer-idle-unload")
