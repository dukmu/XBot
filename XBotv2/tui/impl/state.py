"""The session reducer: the only writer of conversation and status state.

``reduce(state, event)`` is the single entry point. It performs no IO, imports no
Textual, and is the only place any status fact is assigned -- the old client wrote
its status string from nineteen call sites, which is how a running turn ended up
displayed as Ready.

Validated domain events reach the reducer directly; client-owned events carry
only the additional state needed by the UI.

Invariants this module is responsible for:

* a streamed assistant entry is always the *suffix* of the timeline, and a user
  interjection commits that suffix before landing, so streamed text can never be
  appended into an entry that sits above the user's message;
* entries are only ever addressed by their stable id, so nothing is rewritten
  because a list position moved;
* nothing the server sends is dropped without a visible trace: unknown events
  raise, and a rejected frame is a rejection rather than a skip.
"""

from __future__ import annotations

import time
import json
from dataclasses import dataclass, field, replace
from typing import ClassVar, Mapping, Sequence
from XBotv2.compact.api.protocol import (
    COMPACTION_STATUS_SLOT,
    CompactionCompleted,
    CompactionFailed,
    CompactionStarted,
)
from XBotv2.agentloop.api.context import RequestContext
from XBotv2.agentloop.api.outputs import (
    AssistantReasoningDelta,
    AssistantTextDelta,
    LoopError,
    LoopTurnStarted,
    ModelStepStarted,
    ModelStreamRestarted,
    UsageObserved,
    ToolCallsStarted,
    TurnCancelled as CancelledOutcome,
)
from XBotv2.todolist.api.events import TaskChanged
from XBotv2.jobs.api.protocol import JobCompletedEvent, JobListResponse, JobUpdatedEvent
from XBotv2.usage.api.events import UsageUpdated
from XBotv2.session.api.events import (
    AgentConfiguredEvent,
    HistoryUpdatedEvent,
    InputConsumedEvent,
    QueueReplacedEvent,
)
from XBotv2.interactions.api.models import ClientNotice, UserInputRecorded, UserInputRequest
from XBotv2.agentloop.api.turns import LoopTurnEnded
from XBotv2.core.api.domain import (
    Cursor,
    ReasoningGenerationMode,
    ResolvedRuntimeSelection,
    UsageSnapshot,
)
from XBotv2.jobs.api.contracts import ACTIVE_JOB_STATES, JobView
from XBotv2.permissions.api.models import PermissionRequest, ToolPermission
from XBotv2.permissions.api.protocol import PermissionResponseRecorded, PermissionReviewStatus
from XBotv2.agentloop.api.models import PendingInputData
from XBotv2.session.api.records import (
    AssistantRecord,
    DisplayBody,
    DisplayRecord,
    CompactionSummaryRecord,
    ConversationRecord,
    HumanInputRecord,
    RuntimeNoticeRecord,
    ToolRecord,
)
from XBotv2.core.api.parts import MediaPart, TextPart
from XBotv2.core.api.tools import ToolCancelled, ToolDenied, ToolFailed, ToolSucceeded
from XBotv2.session.api.contracts import ThreadSummary
from XBotv2.session.api.protocol import OpenSessionResponse
from XBotv2.tui.impl.events import (
    ArchivedThreadOpened,
    DisplayHistoryLoaded,
    HistoryPrepended,
    DelegatedApprovals,
    ConnectionChanged,
    InteractionOpened,
    InteractionRequest,
    InteractionResolved,
    InterruptAsked,
    InterruptFailed,
    InterruptSettled,
    LocalNotice,
    TranscriptCleared,
    StreamGapDetected,
    TurnCancelled,
    TurnFinished,
    UiEvent,
    UserInputFailed,
    UserInputSubmitted,
    UserInputAccepted,
)
from XBotv2.tui.impl.turn_metrics import TurnMetrics
from XBotv2.tui.impl.status import Interaction, Interrupt, ServerTurn, StatusFacts
from XBotv2.tui.impl.timeline import (
    OPEN_TOOL_STATUSES,
    AssistantEntry,
    Delivery,
    Entry,
    ErrorEntry,
    NoticeEntry,
    Timeline,
    ToolEntry,
    ToolStatus,
    UserEntry,
)

# ``ThreadSummary.kind`` is the authority for these two words
# (``tests/tui/test_reuse.py`` pins them to the wire's Literal).
MAIN_THREAD_KIND = "main"
SUBAGENT_THREAD_KIND = "subagent"

@dataclass(frozen=True)
class HistoryComplete:
    """The client holds the beginning of the conversation."""


@dataclass(frozen=True)
class HistoryKnown:
    """The server cursor for the page before the current window."""

    cursor: Cursor


@dataclass(frozen=True)
class HistoryAvailable(HistoryKnown):
    """Older messages exist and can be loaded."""


#: The archive page before the current window, if one exists.
OlderHistory = HistoryComplete | HistoryAvailable


@dataclass(slots=True)
class HistoryWindow:
    session_id: str
    thread_id: str
    timeline: Timeline
    older: OlderHistory
    before_id: str | None = None
    after_id: str | None = None
    newer_cursor: Cursor | None = None
    stream_entry_id: ClassVar[None] = None


@dataclass
class SessionState:
    """Everything the UI needs to render one attached thread.

    Mutable on purpose: the timeline is a long-lived ordered map, and copying it
    per event would reintroduce the per-update cost this rewrite removes.
    ``reduce`` still returns the same object so callers cannot forget to rebind.
    """

    facts: StatusFacts = field(default_factory=StatusFacts)
    timeline: Timeline = field(default_factory=Timeline)
    turn: int = 0
    latest_context: RequestContext | None = None
    compacted_tokens: int | None = None
    stream_entry_id: str | None = None
    queue: tuple[PendingInputData, ...] = ()
    jobs: dict[str, JobView] = field(default_factory=dict)
    # Unanswered prompts by request id. ``facts.interaction`` is derived from
    # this, so several concurrent prompts cannot lose one another.
    pending_interactions: dict[str, InteractionRequest] = field(default_factory=dict)
    delegated_approvals: dict[str, tuple[str, PermissionRequest]] = field(default_factory=dict)
    reviewing_permission: PermissionReviewStatus | None = None
    status_slots: dict[str, str] = field(default_factory=dict)
    runtime_selection: ResolvedRuntimeSelection | None = None
    usage: UsageSnapshot = field(default_factory=UsageSnapshot)
    active_turn_metrics: TurnMetrics | None = None
    last_turn_metrics: TurnMetrics | None = None
    # The client has handed input to the server and is waiting for the message
    # frame that confirms it. It is not a belief about the turn: a queued input
    # stays in flight while the thread is idle.
    pending_submissions: set[str] = field(default_factory=set)
    session_id: str = ""
    thread_id: str = ""
    # The server's own model for the attached thread, as last read. Kept whole
    # rather than field by field: the status report and the read-only rule are
    # both questions about it, and a hand-copied subset would drift.
    thread: ThreadSummary | None = None
    title: str = ""
    # Everything the client knows about the part of the conversation it does not
    # hold, as one value: whether it holds the beginning, where the page before
    # its oldest entry starts, whether one is in flight, and why the last one
    # failed. There is no cursor field to fall back to and none to contradict it.
    older: OlderHistory = field(default_factory=HistoryComplete)
    _local_counter: int = 0


    @property
    def submission_in_flight(self) -> bool:
        return bool(self.pending_submissions)

    @property
    def thread_kind(self) -> str:
        """The wire's word for the attached thread's kind."""
        return self.thread.kind if self.thread is not None else MAIN_THREAD_KIND

    @property
    def agent_name(self) -> str:
        if self.runtime_selection is not None:
            return self.runtime_selection.agent_name
        return self.thread.agent if self.thread else ""

    @property
    def provider(self) -> str:
        if self.runtime_selection is not None:
            return self.runtime_selection.model.route.provider
        return self.thread.provider if self.thread else ""

    @property
    def model(self) -> str:
        if self.runtime_selection is not None:
            return self.runtime_selection.model.route.model
        return self.thread.model if self.thread else ""

    @property
    def model_mode(self) -> str:
        if self.runtime_selection is None:
            return self.thread.model_mode if self.thread else ""
        mode = self.runtime_selection.model.generation.mode
        return mode.effort if isinstance(mode, ReasoningGenerationMode) else ""

    @property
    def context_window(self) -> int:
        if self.runtime_selection is not None:
            return self.runtime_selection.model.context_window
        return self.thread.context_window if self.thread else 0

    @property
    def read_only(self) -> bool:
        """Whether the attached thread accepts typed input.

        A subagent thread is driven by its parent, not by the user, so the
        composer is read-only while one is on screen. The answer comes from the
        server's thread read, never from a local flag that could drift.
        """
        return self.thread_kind == SUBAGENT_THREAD_KIND

    def next_local_id(self, prefix: str) -> str:
        self._local_counter += 1
        return f"local:{prefix}:{self._local_counter}"

    @property
    def human_queue(self) -> tuple[PendingInputData, ...]:
        return tuple(item for item in self.queue if item.kind == "human")

    def window(self, *, size: int, end: str | None = None):
        return self.timeline.window(size=size, end=end)


def reduce(state: SessionState, event: UiEvent, *, now: float | None = None) -> SessionState:
    """Apply one UI event in place and return the same state."""
    clock = time.monotonic() if now is None else now

    if isinstance(event, ConnectionChanged):
        state.facts = replace(
            state.facts,
            connection=event.connection,
            model_unavailable=event.model_unavailable,
        )

    elif isinstance(event, OpenSessionResponse):
        _adopt_snapshot(state, event)

    elif isinstance(event, ArchivedThreadOpened):
        summary = event.summary
        _reset_thread(state, summary.session_id, summary.thread_id)
        state.thread = summary
        state.title = summary.title
        state.runtime_selection = None
        state.status_slots = dict(summary.status_slots)
        state.usage = summary.usage
        state.turn = summary.session_stats.turns
        state.queue = ()
        state.facts = replace(state.facts, server_turn=ServerTurn.IDLE, turn_open=False)

    elif isinstance(event, HistoryPrepended):
        state.timeline = event.timeline
        state.older = _older_from_cursor(event.older_cursor)

    elif isinstance(event, DisplayHistoryLoaded):
        state.timeline = display_timeline(event.payload.items)
        if compaction := event.payload.active_compaction:
            state.timeline.upsert(_compaction_notice(compaction.id, compaction.fields["summary"]))
        saved = next((item.turn_end for item in reversed(event.payload.items) if item.turn_end and item.turn_end.duration_ms is not None), None)
        if saved is not None:
            state.last_turn_metrics = _restored_turn_metrics(saved)
        state.stream_entry_id = None
        state.older = _older_from_cursor(event.payload.older_cursor)

    elif isinstance(event, AgentConfiguredEvent):
        state.runtime_selection = event.runtime_selection

    elif isinstance(event, ThreadSummary):
        turn_status = ServerTurn(event.turn_status)
        state.thread = event
        state.title = event.title
        if event.status == "inactive":
            state.usage = event.usage
        if event.status == "inactive" or "status_slots" in event.model_fields_set:
            state.status_slots = _visible_status_slots(event.status_slots)
        # Use the canonical turn count on attach, resume, undo, and compaction.
        state.turn = event.session_stats.turns
        state.facts = replace(
            state.facts,
            server_turn=turn_status,
            turn_open=turn_status is ServerTurn.RUNNING,
            compaction=COMPACTION_STATUS_SLOT in event.status_slots,
        )
        if turn_status is not ServerTurn.RUNNING:
            # The server says this thread is not running, so anything still open
            # belongs to a turn that ended -- most likely a terminal frame that
            # was lost. Leaving it running would show a tool that never finishes.
            _close_stream(state)
            _finalize_open_tools(state, "cancelled", clock)

    elif isinstance(event, UsageUpdated):
        state.usage = event.snapshot
        if event.snapshot.latest_turn_observation is not None:
            state.compacted_tokens = None

    elif isinstance(event, (CompactionStarted, CompactionCompleted, CompactionFailed)):
        _apply_compaction(state, event)

    elif isinstance(event, QueueReplacedEvent):
        state.queue = tuple(event.items)
        for item in state.queue:
            state.pending_submissions.discard(item.message_id)
            entry = state.timeline.get(item.message_id)
            if isinstance(entry, UserEntry) and entry.delivery is Delivery.PENDING:
                state.timeline.remove(item.message_id)

    elif isinstance(event, ClientNotice):
        state.timeline.upsert(
            NoticeEntry(
                id=state.next_local_id("client_message"),
                notice_kind="client_message",
                text=event.message,
                level=event.level,
                source=event.source,
            ),
        )

    elif isinstance(event, TranscriptCleared):
        state.timeline = Timeline()
        state.stream_entry_id = None

    elif isinstance(event, LocalNotice):
        title, detail = event.text, ""
        if event.notice_kind == "goal" and event.level == "info" and "\n" in event.text:
            title = "Goal · " + event.text.partition("\n")[0]
            detail = event.text
        state.timeline.upsert(NoticeEntry(
            id=state.next_local_id(f"local:{event.notice_kind}"),
            notice_kind=event.notice_kind,
            text=title, detail=detail, sections=event.sections,
            level=event.level,
        ))

    elif isinstance(event, JobCompletedEvent):
        view = event.view
        _update_job(state, view)
        outcome = view.state.partition("_")[0]
        state.timeline.upsert(NoticeEntry(
            id=f"job:completed:{view.id}",
            notice_kind="completion_notice",
            text=f"Background task {outcome} · {view.label or view.id}",
        ))

    elif isinstance(event, TaskChanged):
        tasks = event.snapshot.tasks
        completed = event.snapshot.completed_count
        state.timeline.upsert(NoticeEntry(
            id="tasks:active",
            notice_kind="tasks",
            text=f"Tasks {completed}/{completed + len(tasks)} completed",
        ))

    elif isinstance(event, DelegatedApprovals):
        state.delegated_approvals = {
            request.interaction_id: (thread_id, request) for thread_id, request in event.items
        }
        _refresh_interaction_facts(state)

    elif isinstance(event, InteractionOpened):
        state.pending_interactions[str(event.request.interaction_id)] = event.request
        # The interactive panel owns the pending prompt. Only its resolution
        # belongs in the transcript.
        state.timeline.remove(f"permission_review:{event.request.interaction_id}")
        _refresh_interaction_facts(state)

    elif isinstance(event, PermissionReviewStatus):
        if event.status == "reviewing":
            state.reviewing_permission = event
        elif state.reviewing_permission and state.reviewing_permission.interaction_id == event.interaction_id:
            state.reviewing_permission = None
        origin = f"{event.thread_id} · " if state.thread_id and event.thread_id != state.thread_id else ""
        review_id = f"permission_review:{event.interaction_id}"
        if event.status == "needs_human":
            state.timeline.remove(review_id)
        else:
            outcome = "Reviewing · Esc for manual approval" if event.status == "reviewing" else event.status.capitalize()
            state.timeline.upsert(NoticeEntry(
                id=review_id, notice_kind="permission_review",
                text=f"Auto-review · {origin}{event.subject} · {outcome}", detail=event.reason,
                level="error" if event.status == "denied" else "info",
            ))

    elif isinstance(event, InteractionResolved):
        opened = state.pending_interactions.pop(event.payload.interaction_id, None)
        if opened is not None:
            entry_id = _interaction_entry_id(opened)
            state.timeline.upsert(NoticeEntry(
                id=entry_id,
                notice_kind=f"interaction:{_interaction_kind(opened)}",
                text=_interaction_text(opened, resolution=event),
            ))
        _refresh_interaction_facts(state)

    elif isinstance(event, StreamGapDetected):
        state.timeline.upsert(NoticeEntry(
            id=state.next_local_id("gap"),
            notice_kind="stream_gap",
            text=(
                f"Missed {event.received - event.expected} event(s) "
                f"(expected {event.expected}, received {event.received}); "
                "the transcript may be incomplete until it is reloaded."
            ),
        ))

    elif isinstance(event, LoopTurnStarted):
        state.turn = event.turn
        state.active_turn_metrics = TurnMetrics(turn=event.turn, started_at=clock)
        state.facts = replace(
            state.facts,
            server_turn=ServerTurn.RUNNING,
            turn_open=True,
            interrupt=Interrupt.NONE,
            last_error=None,
        )

    elif isinstance(event, ModelStreamRestarted):
        if state.stream_entry_id is not None:
            state.timeline.remove(state.stream_entry_id)
            state.stream_entry_id = None

    elif isinstance(event, ModelStepStarted):
        state.latest_context = event.context

    elif isinstance(event, (TurnFinished, TurnCancelled)):
        state.turn = event.payload.turn
        _close_stream(state)
        _finalize_open_tools(state, "cancelled", clock)
        state.facts = replace(
            state.facts,
            server_turn=ServerTurn.IDLE,
            turn_open=False,
            interrupt=Interrupt.NONE,
            compaction=False,
        )

        metrics, state.active_turn_metrics = state.active_turn_metrics, None
        if metrics is not None and metrics.turn != state.turn:
            metrics = None
        duration = event.payload.duration_ms
        usage = event.payload.usage
        if metrics is None and duration is not None:
            metrics = TurnMetrics(turn=state.turn, started_at=clock)
        if metrics is not None:
            elapsed = duration / 1000 if duration is not None else max(0, clock - metrics.started_at)
            metrics.finish(
                elapsed, usage.counters if usage is not None else None,
                event.payload.model_requests,
            )
            state.last_turn_metrics = metrics
            outcome = event.payload.outcome
            interrupted = outcome.reason if isinstance(outcome, CancelledOutcome) else None
            state.timeline.upsert(_turn_summary_entry(metrics, interrupted))
        elif isinstance(event, TurnCancelled):
            outcome = event.payload.outcome
            state.timeline.upsert(NoticeEntry(
                id=state.next_local_id("cancelled"),
                notice_kind="turn_cancelled",
                text=f"Turn interrupted ({outcome.reason})." if isinstance(outcome, CancelledOutcome) else "Turn interrupted.",
            ))

    elif isinstance(event, InterruptAsked):
        state.facts = replace(state.facts, interrupt=Interrupt.REQUESTED)

    elif isinstance(event, InterruptSettled):
        _close_stream(state)
        _finalize_open_tools(state, "cancelled", clock)
        state.facts = replace(
            state.facts, interrupt=Interrupt.NONE, server_turn=ServerTurn.IDLE, turn_open=False,
        )

    elif isinstance(event, InterruptFailed):
        state.facts = replace(state.facts, interrupt=Interrupt.NONE)
        state.timeline.upsert(ErrorEntry(
            id=state.next_local_id("error"), message=event.message,
        ))

    elif isinstance(event, (AssistantTextDelta, AssistantReasoningDelta)):
        if isinstance(event, AssistantReasoningDelta):
            _append_delta(state, "", event.text)
        else:
            _append_delta(state, event.text, "")

    elif isinstance(event, AssistantRecord):
        _complete_assistant(state, event)
        if state.active_turn_metrics is not None:
            state.active_turn_metrics.last_timing = event.timing

    elif isinstance(event, UsageObserved):
        if state.active_turn_metrics is not None:
            state.active_turn_metrics.add_usage(event.usage.counters)

    elif isinstance(event, HistoryUpdatedEvent):
        state.compacted_tokens = None
        state.latest_context = None
        mutation = event.mutation
        _rebuild_from_items(state, mutation.history.items)
        state.older = _older_from_cursor(mutation.history.older_cursor)
        state.turn = mutation.stats.turns

    elif isinstance(event, ToolCallsStarted):
        _start_tool_calls(
            state,
            tuple(item.call for item in event.calls),
            clock,
        )

    elif isinstance(event, ToolRecord):
        _finish_tool_call(state, event, clock)

    elif isinstance(event, LoopError):
        message = event.message or event.code
        state.facts = replace(state.facts, last_error=message)
        _finalize_open_tools(state, "error", clock)
        state.timeline.upsert(ErrorEntry(
            id=state.next_local_id("error"),
            message=message,
        ))

    elif isinstance(event, UserInputSubmitted):
        existing = state.timeline.get(event.input_id)
        if not (isinstance(existing, UserEntry) and existing.delivery is Delivery.ACCEPTED):
            # A message the server has already confirmed must not be pushed back
            # to "sending": the echo can arrive before the local bookkeeping.
            state.timeline.upsert(UserEntry(
                id=event.input_id,
                content=event.content[:512],
                delivery=Delivery.PENDING,
                media_labels=event.media_labels,
            ))
            state.pending_submissions.add(event.input_id)

    elif isinstance(event, UserInputAccepted):
        state.pending_submissions.discard(event.input_id)
        entry = state.timeline.get(event.input_id)
        if isinstance(entry, UserEntry) and entry.delivery is Delivery.PENDING:
            state.timeline.remove(event.input_id)

    elif isinstance(event, InputConsumedEvent):
        for input_id in event.message_ids:
            entry = state.timeline.get(input_id)
            if isinstance(entry, UserEntry) and entry.delivery is Delivery.PENDING:
                state.timeline.remove(input_id)
            state.pending_submissions.discard(input_id)

    elif isinstance(event, UserInputFailed):
        if event.input_id not in state.pending_submissions:
            return state
        state.pending_submissions.discard(event.input_id)
        existing = state.timeline.get(event.input_id)
        if isinstance(existing, UserEntry):
            state.timeline.upsert(replace(existing, delivery=Delivery.FAILED))
        state.facts = replace(state.facts, last_error=event.error)
        state.timeline.upsert(
            ErrorEntry(
                id=state.next_local_id("submit_error"),
                message=f"Message not delivered: {event.error}",
                source="input",
            ),
        )

    elif isinstance(event, HumanInputRecord):
        _publish_user_message(state, event)

    elif isinstance(event, RuntimeNoticeRecord):
        state.timeline.upsert(_context_notice(event))

    elif isinstance(event, JobUpdatedEvent):
        _update_job(state, event.view)

    elif isinstance(event, JobListResponse):
        state.jobs = {job.id: job for job in event.jobs if job.state in ACTIVE_JOB_STATES}
        state.facts = replace(state.facts, jobs_running=len(state.jobs))

    else:  # pragma: no cover - the union is closed
        raise TypeError(f"Unsupported UI event: {event!r}")

    return state


def _update_job(state: SessionState, job: JobView) -> None:
    if job.state in ACTIVE_JOB_STATES:
        state.jobs[job.id] = job
    else:
        state.jobs.pop(job.id, None)
    state.facts = replace(state.facts, jobs_running=len(state.jobs))


# --- usage and compaction -------------------------------------------------


def _apply_compaction(state: SessionState, payload: CompactionStarted | CompactionCompleted | CompactionFailed) -> None:
    if isinstance(payload, CompactionStarted):
        state.facts = replace(state.facts, compaction=True)
        return
    state.facts = replace(state.facts, compaction=False)
    if isinstance(payload, CompactionFailed):
        state.timeline.upsert(NoticeEntry(
            id=state.next_local_id("compaction_failed"),
            notice_kind="compaction",
            text=f"Compaction failed: {payload.message}",
            level="error",
        ))
        return
    if not isinstance(payload, CompactionCompleted):  # pragma: no cover - union
        raise TypeError(f"Unsupported compaction payload: {payload!r}")
    if state.timeline.get(payload.summary.id) is not None:
        return
    state.latest_context = None
    state.compacted_tokens = payload.metrics.context_tokens_after_estimate
    state.timeline.upsert(_compaction_notice(payload.summary.id, _preview(payload.summary.summary)))


def _compaction_notice(identity: str, body: DisplayBody) -> NoticeEntry:
    return NoticeEntry(
        id=identity,
        notice_kind="compaction",
        text="Compacted",
        detail=body.preview,
        body_ref=body,
        body_field="summary",
    )


# --- timeline mutation ----------------------------------------------------


def _append_delta(state: SessionState, content: str, reasoning: str) -> None:
    if not content and not reasoning:
        return
    entry_id = state.stream_entry_id
    existing = state.timeline.get(entry_id) if entry_id is not None else None
    if not isinstance(existing, AssistantEntry):
        entry_id = state.next_local_id("assistant")
        state.stream_entry_id = entry_id
        existing = AssistantEntry(id=entry_id, completed=False)
    state.timeline.upsert(replace(
        existing,
        content=existing.content + content,
        reasoning=existing.reasoning + reasoning,
        streaming=True,
    ))


def _upsert_durable_entry(state: SessionState, entry: Entry, placeholder: str | None) -> None:
    if placeholder is not None and placeholder != entry.id:
        if entry.id not in state.timeline:
            state.timeline.replace_identity(placeholder, entry)
            return
        state.timeline.remove(placeholder)
    state.timeline.upsert(entry)


def _complete_assistant(state: SessionState, record: AssistantRecord) -> None:
    stream_id = state.stream_entry_id
    if stream_id is not None and isinstance(state.timeline.get(stream_id), AssistantEntry):
        entry = AssistantEntry(
            id=record.id, content=record.content, reasoning=record.reasoning, stream_id=stream_id,
        )
        _upsert_durable_entry(state, entry, stream_id)
        state.stream_entry_id = None
    else:
        state.timeline.upsert(_assistant_entry(record))


def _close_stream(state: SessionState) -> None:
    """Commit the streaming suffix without moving it."""
    stream_id = state.stream_entry_id
    if stream_id is None:
        return
    streamed = state.timeline.get(stream_id)
    if isinstance(streamed, AssistantEntry) and streamed.streaming:
        state.timeline.upsert(replace(streamed, streaming=False))
    state.stream_entry_id = None


def _finalize_open_tools(state: SessionState, status: ToolStatus, now: float) -> None:
    for entry in list(state.timeline):
        if isinstance(entry, ToolEntry) and entry.status in OPEN_TOOL_STATUSES:
            state.timeline.upsert(replace(entry, status=status, finished_at=now))


def _start_tool_calls(state: SessionState, calls, now: float) -> None:
    for call in calls:
        args_text = json.dumps(call.args, ensure_ascii=False, indent=2)
        args_ref = _preview(args_text)
        long_args = args_ref.length > len(args_ref.preview)
        text_args = _tool_text_args(call.name, call.args)
        existing = state.timeline.get(call.id)
        if not isinstance(existing, ToolEntry):
            existing = ToolEntry(id=call.id, status="running", started_at=now)
        state.timeline.upsert(replace(
            existing, name=call.name or existing.name, call_id=str(call.id),
            args={} if long_args else dict(call.args), args_ref=args_ref,
            live_args=(call.args[next(iter(text_args))] if text_args else args_text) if long_args else None,
            text_args=text_args,
        ))


def _finish_tool_call(state: SessionState, record: ToolRecord, now: float) -> None:
    call_id = str(record.call.id)
    existing = state.timeline.get(call_id)
    known = isinstance(existing, ToolEntry)
    entry = _tool_entry(
        record,
        args=existing.args if known else {},
        args_ref=existing.args_ref if known else DisplayBody(preview="", length=1),
    )
    entry = replace(
        entry, started_at=existing.started_at if known else now, finished_at=now,
        text_args=existing.text_args if known else {},
    )
    _upsert_durable_entry(state, entry, call_id if known else None)


def _tool_entry(record: ToolRecord, *, args, args_ref: DisplayBody | None) -> ToolEntry:
    outcome = record.outcome
    parts = ()
    artifacts = ()
    if isinstance(outcome, (ToolSucceeded, ToolFailed)):
        parts = outcome.output.parts
        artifacts = outcome.output.artifacts
        body = "".join(part.text for part in parts if isinstance(part, TextPart))
        if isinstance(outcome, ToolFailed) and not body:
            body = outcome.error.message
    elif isinstance(outcome, (ToolDenied, ToolCancelled)):
        body = outcome.reason
    else:  # pragma: no cover - ToolOutcome is closed
        raise TypeError(f"Unsupported tool outcome: {type(outcome).__name__}")
    result = _preview(body)
    return ToolEntry(
        id=record.id, name=record.call.name, call_id=str(record.call.id),
        args=args, args_ref=args_ref, status=_tool_status(outcome.kind),
        result=result.preview, result_ref=result, artifacts=artifacts,
        media=tuple(part.artifact for part in parts if isinstance(part, MediaPart)),
    )


def _tool_status(outcome: str) -> ToolStatus:
    return {"succeeded": "success", "failed": "error"}.get(outcome, outcome)


def _tool_text_args(name: str, args) -> dict[str, DisplayBody]:
    key = "command" if name in {"shell", "start_shell"} else "patch" if name == "edit" else ""
    value = args.get(key)
    return {key: _preview(value)} if isinstance(value, str) else {}


def _preview(body: str) -> DisplayBody:
    return DisplayBody(preview=body[:512], length=len(body))


def _assistant_entry(record: AssistantRecord) -> AssistantEntry:
    body, reasoning = _preview(record.content), _preview(record.reasoning)
    return AssistantEntry(
        id=record.id, content=body.preview, reasoning=reasoning.preview,
        body_ref=body, reasoning_ref=reasoning,
    )


def _user_entry(record: HumanInputRecord) -> UserEntry:
    body = _preview(record.content)
    return UserEntry(
        id=record.id, content=body.preview, body_ref=body, delivery=Delivery.ACCEPTED,
        media=record.media, artifacts=record.artifacts,
    )


def _publish_user_message(state: SessionState, event: HumanInputRecord) -> None:
    _close_stream(state)
    existing = state.timeline.get(event.id)
    if isinstance(existing, UserEntry) and existing.delivery is Delivery.PENDING:
        # Other messages may have been committed since the local echo.
        state.timeline.remove(event.id)
    state.timeline.upsert(_user_entry(event))
    state.pending_submissions.discard(event.id)


# --- baseline adoption ----------------------------------------------------


def _visible_status_slots(slots: Mapping[str, str]) -> dict[str, str]:
    return {name: value for name, value in slots.items() if name != COMPACTION_STATUS_SLOT}


def _adopt_snapshot(state: SessionState, snapshot: OpenSessionResponse) -> None:
    """Adopt a session descriptor as the new baseline.

    A reattach to the same thread retains its turn status until the thread read.
    """
    opened = snapshot.data
    metadata = opened.metadata
    _reset_thread(state, opened.key.session_id, opened.key.thread_id)
    state.thread = None
    state.title = metadata.title
    state.runtime_selection = metadata.runtime_selection
    state.status_slots = _visible_status_slots(opened.status_slots)
    state.facts = replace(state.facts, compaction=COMPACTION_STATUS_SLOT in opened.status_slots)
    state.usage = opened.usage
    state.queue = tuple(opened.pending_inputs)
    # Unanswered prompts arrive as ``pending_interactions``; the transport
    # replays each one as an ``InteractionOpened`` event so a reconnecting
    # client rebuilds the dialog through the same path as a live one.
    _rebuild_from_items(state, opened.history.items)
    state.older = _older_from_cursor(opened.history.older_cursor)


def _reset_thread(state: SessionState, session_id: str, thread_id: str) -> None:
    changed = (state.session_id, state.thread_id) != (session_id, thread_id)
    switched = changed and bool(state.session_id)
    state.compacted_tokens = None
    state.session_id = session_id
    state.thread_id = thread_id
    state.pending_submissions.clear()
    state.pending_interactions.clear()
    state.delegated_approvals.clear()
    state.reviewing_permission = None
    state.facts = replace(state.facts, interaction=Interaction.NONE)
    if changed:
        state.turn = 0
        state.jobs.clear()
        state.latest_context = None
        state.active_turn_metrics = None
        state.last_turn_metrics = None
        state.facts = replace(
            state.facts, compaction=False, interrupt=Interrupt.NONE,
            jobs_running=0, last_error=None,
        )
    if switched:
        state.facts = replace(state.facts, server_turn=ServerTurn.UNKNOWN, turn_open=False)


def _rebuild_from_items(
    state: SessionState,
    items: tuple[ConversationRecord, ...],
) -> None:
    """Replace the timeline with a server-authored baseline.

    A snapshot or an explicit history rewrite is a fresh start, not a window
    move: entries the client had are superseded, and any open stream target is
    dropped so a later delta cannot be appended into a stale entry.
    """
    state.timeline = Timeline()
    state.stream_entry_id = None
    tool_args = _tool_args_in(items)
    for item in items:
        state.timeline.upsert(_entry_from_history_item(item, tool_args))


def _restored_turn_metrics(end: LoopTurnEnded) -> TurnMetrics:
    metrics = TurnMetrics(turn=end.turn, started_at=0.0)
    metrics.finish(end.duration_ms / 1000, end.usage.counters if end.usage else None, end.model_requests)
    return metrics


def _turn_summary_entry(metrics: TurnMetrics, interrupted: str | None) -> NoticeEntry:
    return NoticeEntry(
        id=f"local:turn-summary:{metrics.turn}", notice_kind="turn_summary",
        text=_turn_summary_text(metrics, interrupted),
    )


def _turn_summary_text(metrics: TurnMetrics, interrupted: str | None) -> str:
    if interrupted is not None:
        return f"{metrics.summary(verb='Turn interrupted after')} · {interrupted}"
    return metrics.summary()


def display_timeline(items: Sequence[DisplayRecord]) -> Timeline:
    timeline = Timeline()
    for item in items:
        fields = item.fields
        if item.kind == "human_input":
            body = fields["content"]
            entry = UserEntry(id=item.id, content=body.preview, delivery=Delivery.ACCEPTED, body_ref=body, media=item.media, artifacts=item.artifacts)
        elif item.kind == "assistant":
            body, reasoning = fields["content"], fields["reasoning"]
            entry = AssistantEntry(id=item.id, content=body.preview, reasoning=reasoning.preview, body_ref=body, reasoning_ref=reasoning)
        elif item.kind == "tool":
            args, result = fields["args"], fields["result"]
            text_args = {key.removeprefix("argument:"): value for key, value in fields.items() if key.startswith("argument:")}
            entry = ToolEntry(id=item.id, name=item.tool_name, call_id=item.call_id, status=_tool_status(item.outcome), result=result.preview, args_ref=args, result_ref=result, artifacts=item.artifacts, media=item.media, finished_at=item.duration_ms / 1000, text_args=text_args)
        elif item.kind == "runtime_notice":
            entry = NoticeEntry(
                id=item.id,
                notice_kind="context",
                text=f"context({item.source}) · {item.event}",
                detail=fields["content"].preview,
                body_ref=fields["content"],
                media=item.media,
                artifacts=item.artifacts,
            )
        else:
            entry = _compaction_notice(item.id, fields["summary"])
        end = item.turn_end
        if end is not None and end.duration_ms is not None:
            reason = end.outcome.reason if isinstance(end.outcome, CancelledOutcome) else None
            entry = replace(entry, turn_footer=_turn_summary_text(_restored_turn_metrics(end), reason))
        timeline.upsert(entry)
    return timeline


def _older_from_cursor(cursor: Cursor | None) -> OlderHistory:
    """What a server cursor means about the conversation before the window.

    A cursor names the page before the oldest entry held; the server sends none
    exactly when that entry is the beginning of the conversation.
    """
    if cursor is None:
        return HistoryComplete()
    return HistoryAvailable(cursor=cursor)


def _context_notice(item: RuntimeNoticeRecord) -> NoticeEntry:
    return NoticeEntry(
        id=item.id,
        notice_kind="context",
        text=f"context({item.source}) · {item.event}",
        detail=item.content[:512],
        body_ref=DisplayBody(preview=item.content[:512], length=len(item.content)),
        media=item.media,
        artifacts=item.artifacts,
    )


def _entry_from_history_item(item: ConversationRecord, tool_args: Mapping[str, Mapping[str, object]]) -> Entry:
    if isinstance(item, RuntimeNoticeRecord):
        return _context_notice(item)
    if isinstance(item, HumanInputRecord):
        return _user_entry(item)
    if isinstance(item, AssistantRecord):
        return _assistant_entry(item)
    if isinstance(item, CompactionSummaryRecord):
        return _compaction_notice(item.id, _preview(item.summary))
    if isinstance(item, ToolRecord):
        args = tool_args.get(str(item.call.id))
        ref = DisplayBody(preview="", length=1) if args is None else _preview(
            json.dumps(args, ensure_ascii=False, indent=2)
        )
        entry = _tool_entry(item, args=args if args is not None and ref.length <= 512 else {}, args_ref=ref)
        return replace(entry, text_args=_tool_text_args(item.call.name, args or {}))
    raise TypeError(f"Unsupported conversation record: {type(item).__name__}")


def _tool_args_in(
    items: tuple[ConversationRecord, ...],
) -> dict[str, Mapping[str, object]]:
    """Index canonical assistant tool calls for the ToolRecord refs in a page."""
    return {
        str(call.id): call.args
        for item in items
        if isinstance(item, AssistantRecord)
        for call in item.tool_calls
    }


# --- interactions ---------------------------------------------------------


def _interaction_entry_id(request: InteractionRequest) -> str:
    return f"interaction:{request.interaction_id}"


def _interaction_kind(request: InteractionRequest) -> str:
    if isinstance(request, PermissionRequest):
        return "permission"
    if isinstance(request, UserInputRequest):
        return "user_input"
    raise TypeError(f"Unsupported interaction request: {request!r}")


def _interaction_text(request: InteractionRequest, resolution: InteractionResolved) -> str:
    payload = resolution.payload
    if isinstance(request, PermissionRequest) and isinstance(payload, PermissionResponseRecorded):
        subject = request.subject
        name = subject.tool_call.name if isinstance(subject, ToolPermission) else subject.tool
        return f"• {name} → {payload.approval.kind}"
    if isinstance(request, UserInputRequest) and isinstance(payload, UserInputRecorded):
        return f"? {request.question} → {payload.resolution.kind}"
    raise TypeError("Interaction response does not match the request")


def _refresh_interaction_facts(state: SessionState) -> None:
    """Derive the blocking-prompt fact from the prompts still unanswered."""
    kinds = {_interaction_kind(request) for request in state.pending_interactions.values()}
    if "permission" in kinds or state.delegated_approvals:
        interaction = Interaction.PERMISSION
    elif "user_input" in kinds:
        interaction = Interaction.USER_INPUT
    else:
        interaction = Interaction.NONE
    state.facts = replace(state.facts, interaction=interaction)


__all__ = ["SessionState", "reduce"]
