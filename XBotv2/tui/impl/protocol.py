"""Wire frames become reducer events; bad envelopes are rejected, never skipped.

Two jobs:

* **validate the envelope** -- a frame that belongs to another session or thread,
  or whose type this client does not know, is an error. The old client dispatched
  on a string and ignored anything it did not recognise, which let a whole class
  of server behaviour stay invisible.
* **translate the payload** -- each frame maps to a reducer event through the
  producer's own pydantic payload model, so a version skew fails loudly at the
  boundary instead of half-applying.

The frame table is declarative: a type names its payload model and how it
reaches the reducer. The model validates the payload at the boundary.
Frames the client deliberately does not act on are listed with the reason and a
test each; every other unknown type is rejected.

The server has no public catalogue of its event types, so this table is the
client's declared contract. ``test_protocol.py`` cross-checks it against the
repository's own SSE contract fixture, so a new server frame cannot slip past
unnoticed.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping
from pydantic import BaseModel, ValidationError
from XBotv2.agentloop.api.outputs import (
    AssistantReasoningDelta,
    AssistantTextDelta,
    ExecutionEnded,
    LoopError,
    LoopTurnEnded,
    LoopTurnStarted,
    ModelStepStarted,
    ModelStreamRestarted,
    UsageObserved,
    ToolCallsStarted as LoopToolCallsStarted,
    TurnCancelled as CancelledOutcome,
)
from XBotv2.compact.api.protocol import CompactionCompleted, CompactionFailed, CompactionStarted
from XBotv2.core.api.domain import UsageDelta
from XBotv2.usage.api.events import UsageUpdated
from XBotv2.interactions.api.models import ClientNotice, UserInputRequest, UserInputRecorded
from XBotv2.interactions.api.protocol import PendingSessionInteractions
from XBotv2.jobs.api.protocol import JobCompletedEvent, JobUpdatedEvent
from XBotv2.todolist.api.events import TaskChanged
from XBotv2.permissions.api.models import PermissionRequest
from XBotv2.permissions.api.protocol import PermissionResponseRecorded, PermissionReviewStatus
from XBotv2.protocol.api.models import ServerEvent
from XBotv2.session.api.events import (
    AgentConfiguredEvent,
    HistoryUpdatedEvent,
    InputConsumedEvent,
    QueueReplacedEvent,
)
from XBotv2.session.api.records import (
    AssistantRecord,
    InputRecordPayload,
    ToolRecord,
)
from XBotv2.tui.impl.events import (
    DelegatedApprovals,
    InteractionOpened,
    InteractionResolved,
    TurnCancelled,
    TurnFinished,
    UiEvent,
)


class FrameRejected(Exception):
    """A frame that must not be applied to the session."""


class ForeignFrame(FrameRejected):
    """The frame belongs to a different session or thread."""


class UnsupportedFrame(FrameRejected):
    """The frame type is not part of this client's contract."""


# Frames the client receives but does not act on, each with the frame that
# supersedes it. Anything in neither this table nor ``FRAMES`` is an error.
IGNORED_FRAMES: Mapping[str, str] = {
    "end": "stream terminator; the transport consumes it",
    "agent/inbox/changed": (
        "canonical agent event; input_accepted/queue_updated are the client projections"
    ),
    "input_accepted": "queue_updated carries the resulting queue",
    "input_claimed": "queue_updated and message carry what the UI shows",
    "tool_call_delta": (
        "a tool is shown once tool_calls_started delivers its final arguments"
    ),
}

Payload = Mapping[str, Any]
Builder = Callable[[BaseModel], tuple[UiEvent, ...]]


def _carries(event_cls: type) -> Builder:
    """The common case: the payload model *is* the event's payload."""

    def build(payload: BaseModel) -> tuple[UiEvent, ...]:
        return (event_cls(payload=payload),)

    return build


def _direct(payload: BaseModel) -> tuple[UiEvent, ...]:
    return (payload,)


def _opens() -> Builder:
    def build(payload: BaseModel) -> tuple[UiEvent, ...]:
        return (InteractionOpened(request=payload),)

    return build


def _published_input(payload: InputRecordPayload) -> tuple[UiEvent, ...]:
    return (payload.root,)


# --- one-to-one frames ----------------------------------------------------


_FRAMES: dict[str, tuple[type[BaseModel], Builder]] = {
    "model_stream_restarted": (ModelStreamRestarted, _direct),
    "model_step_started": (ModelStepStarted, _direct),
    "assistant_text_delta": (AssistantTextDelta, _direct),
    "assistant_reasoning_delta": (
        AssistantReasoningDelta,
        _direct,
    ),
    "tool_completed": (ToolRecord, _direct),
    "error": (LoopError, _direct),
    # The turn's UI state is already settled by turn_ended; this is the
    # archive completion fact published after the execution lock is released.
    "execution_ended": (ExecutionEnded, lambda _payload: ()),
    "message": (InputRecordPayload, _published_input),
    "input_consumed": (InputConsumedEvent, _direct),
    "agent_configured": (AgentConfiguredEvent, _direct),
    "usage_updated": (UsageUpdated, _direct),
    "queue_updated": (QueueReplacedEvent, _direct),
    "history_updated": (HistoryUpdatedEvent, _direct),
    "tool_calls_started": (LoopToolCallsStarted, _direct),
    "compaction_started": (CompactionStarted, _direct),
    "compaction_completed": (CompactionCompleted, _direct),
    "compaction_failed": (CompactionFailed, _direct),
    "job_updated": (JobUpdatedEvent, _direct),
    "client_message": (ClientNotice, _direct),
    "job_completed": (JobCompletedEvent, _direct),
    "task_changed": (TaskChanged, _direct),
    "permission_request": (PermissionRequest, _opens()),
    "permission_review": (PermissionReviewStatus, _direct),
    "user_input_required": (UserInputRequest, _opens()),
}


# --- frames that need more than a payload swap ----------------------------


def _turn_ended(payload: LoopTurnEnded) -> tuple[UiEvent, ...]:
    if isinstance(payload.outcome, CancelledOutcome):
        return (TurnCancelled(payload=payload),)
    return (TurnFinished(payload=payload),)


def _turn_usage(payload: UsageDelta) -> tuple[UiEvent, ...]:
    return (UsageObserved(usage=payload),)


_SPECIAL: Mapping[str, tuple[type[BaseModel], Builder]] = {
    "turn_started": (LoopTurnStarted, _direct),
    "turn_ended": (LoopTurnEnded, _turn_ended),
    "assistant_completed": (AssistantRecord, _direct),
    "usage": (UsageDelta, _turn_usage),
    "permission_response_recorded": (
        PermissionResponseRecorded,
        _carries(InteractionResolved),
    ),
    "user_input_recorded": (UserInputRecorded, _carries(InteractionResolved)),
}

FRAMES: Mapping[str, tuple[type[BaseModel], Builder]] = {**_FRAMES, **_SPECIAL}

_INTERACTION_FRAMES: Mapping[str, tuple[type[BaseModel], Builder]] = {
    "permission_request": (PermissionRequest, _opens()),
    "user_input_required": (UserInputRequest, _opens()),
}


@dataclass(frozen=True)
class FrameTranslator:
    """Translates frames for one attached session and thread."""

    session_id: str = ""
    thread_id: str = ""

    def translate(self, frame: ServerEvent) -> tuple[UiEvent, ...]:
        if frame.session_id and self.session_id and frame.session_id != self.session_id:
            raise ForeignFrame(
                f"frame for session {frame.session_id!r}, attached to {self.session_id!r}"
            )
        if frame.thread_id and self.thread_id and frame.thread_id != self.thread_id:
            raise ForeignFrame(
                f"frame for thread {frame.thread_id!r}, attached to {self.thread_id!r}"
            )
        entry = FRAMES.get(frame.kind)
        if entry is None:
            if frame.kind in IGNORED_FRAMES:
                return ()
            raise UnsupportedFrame(f"unsupported frame kind: {frame.kind!r}")
        return _apply(entry, frame.payload)


def replay_pending_interactions(
    items: Iterable[Payload],
) -> tuple[UiEvent, ...]:
    """Rebuild unanswered dialogs from a session snapshot.

    A live prompt exists only in the event stream, so a reconnecting client
    replays the snapshot's pending interactions through the same translation as a
    live frame; the reducer then cannot tell the two apart.
    """
    events: list[UiEvent] = []
    for item in items:
        kind = item.get("kind")
        entry = _INTERACTION_FRAMES.get(kind) if isinstance(kind, str) else None
        if entry is None:
            raise UnsupportedFrame(f"unsupported pending interaction: {kind!r}")
        events.extend(_apply(entry, item))
    return tuple(events)


def translate_delegated_approvals(
    response: PendingSessionInteractions, thread_id: str,
) -> DelegatedApprovals:
    return DelegatedApprovals(tuple(
        (item.thread_id, event.request)
        for item in response.items
        if item.thread_id != thread_id and item.request.get("kind") == "permission_request"
        for event in replay_pending_interactions((item.request,))
        if isinstance(event, InteractionOpened) and isinstance(event.request, PermissionRequest)
    ))


def _apply(
    entry: tuple[type[BaseModel], Builder],
    data: Payload,
) -> tuple[UiEvent, ...]:
    model, build = entry
    try:
        return tuple(build(model.model_validate(data)))
    except ValidationError as exc:
        raise FrameRejected(f"malformed payload: {exc}") from exc


__all__ = [
    "FRAMES",
    "IGNORED_FRAMES",
    "ForeignFrame",
    "FrameRejected",
    "FrameTranslator",
    "UnsupportedFrame",
    "replay_pending_interactions",
    "translate_delegated_approvals",
]
