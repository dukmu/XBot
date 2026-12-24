"""The controller: the one place that wires transport, reducer, and views.

It owns the session state, applies the incoming event stream, and tells the
views to redraw. Two properties it is responsible for:

* **rendering is coalesced** -- dispatching an event never renders, and a burst of
  events costs one render, so render work cannot pile up behind the stream;
* **the views are told, never asked** -- the controller builds the models
  (status, jobs, composer) from the state, so no view re-derives anything.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
import time
from typing import Any, Awaitable, Callable, Literal, Protocol, Sequence

from XBotv2.core.api.domain import InputDelivery
from XBotv2.jobs.api.contracts import JobView
from XBotv2.interactions.api.models import UserInputRequest
from XBotv2.permissions.api.models import PermissionRequest
from XBotv2.agentloop.api.models import PendingInputData, MediaInput
from XBotv2.agentloop.api.outputs import AssistantReasoningDelta, AssistantTextDelta
from XBotv2.session.api.events import HistoryUpdatedEvent
from XBotv2.session.api.protocol import OpenSessionResponse
from XBotv2.tui.impl.config import DEFAULT_RENDER_INTERVAL
from XBotv2.tui.impl.events import (
    DelegatedApprovals,
    ArchivedThreadOpened,
    DisplayHistoryLoaded,
    HistoryPrepended,
    InteractionRequest,
    LocalNotice,
    TranscriptCleared,
    UiEvent,
)
from XBotv2.tui.impl.state import (
    HistoryKnown,
    HistoryWindow,
    SessionState,
    _append_delta,
    display_timeline,
    reduce,
    _older_from_cursor,
)
from XBotv2.tui.impl.status import ServerTurn, Status, derive
from XBotv2.tui.impl.timeline import (
    OPEN_TOOL_STATUSES, AssistantEntry, Delivery, NoticeEntry, ToolEntry, UserEntry, estimate_text_bytes,
)
from XBotv2.tui.impl.transport import WorkspaceChoice
from XBotv2.tui.impl.transport import TransportConfig, TransportSession
from XBotv2.tui.impl.view.composer import ComposerModel
from XBotv2.tui.impl.view.status_bar import StatusLine, status_line_for

_HISTORY_TEXT_BUDGET = 8 * 1024 * 1024

class ViewPort(Protocol):
    """What the controller needs from the UI.

    The Textual adapter implements this; a test can record calls instead. It is a
    port, not a second client: it renders what it is given and owns only its own
    scroll position.
    """

    async def render_transcript(
        self, state: SessionState | HistoryWindow, *, thinking: bool
    ) -> bool: ...

    @property
    def reader_at_end(self) -> bool: ...

    def render_status(self, model: StatusLine) -> None: ...

    def render_jobs(self, jobs: Sequence[JobView]) -> None: ...

    def render_queue(self, items: Sequence[PendingInputData]) -> None: ...

    def render_composer(self, model: ComposerModel) -> None: ...

    async def render_interaction(self, request: InteractionRequest | None) -> None: ...

    async def page_older(self, state: SessionState | HistoryWindow) -> bool: ...

    async def page_newer(self, state: SessionState | HistoryWindow) -> bool: ...

    def reveal_loaded_older(self, state: SessionState | HistoryWindow, boundary_id: str) -> None: ...

    async def go_to_tail(self, state: SessionState | HistoryWindow) -> None: ...


class TuiController:
    """The session UI's brain, independent of Textual."""

    def __init__(
        self,
        backend: Any,
        *,
        view: ViewPort,
        config: TransportConfig | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        new_input_id: Callable[[], str] | None = None,
        workspace: str = "",
    ) -> None:
        config = config or TransportConfig()
        self._config = config
        self.state = SessionState()
        self._history_state: HistoryWindow | None = None
        self._history_generation = 0
        self._live_trimmed = False
        self._view = view
        self._clock = clock
        self._workspace = workspace
        self._changed = asyncio.Event()
        self._immediate = asyncio.Event()
        self._invalidate()
        self._stopped = False
        self._text_deltas: list[str] = []
        self._reasoning_deltas: list[str] = []
        # Images waiting for the next message. Composing the next input is the
        # client's business, so they live here rather than in session state.
        self._attachments: list[MediaInput] = []
        self.transport = TransportSession(
            backend,
            config=config,
            emit=self.dispatch,
            sleep=sleep,
            new_input_id=new_input_id,
        )

    # --- state --------------------------------------------------------

    @property
    def transcript(self) -> SessionState | HistoryWindow:
        return self._history_state or self.state

    @property
    def dirty(self) -> bool:
        return self._changed.is_set()

    def _invalidate(self, *, immediate: bool = True) -> None:
        self._changed.set()
        if immediate:
            self._immediate.set()

    def dispatch(self, event: UiEvent) -> None:
        """Apply events in order and combine continued text at render time."""
        if isinstance(event, DelegatedApprovals) and not (event.items or self.state.delegated_approvals):
            return
        if isinstance(event, (AssistantTextDelta, AssistantReasoningDelta)):
            if not event.text:
                return
            entry = self.state.timeline.get(self.state.stream_entry_id)
            reasoning = isinstance(event, AssistantReasoningDelta)
            if isinstance(entry, AssistantEntry) and (entry.reasoning if reasoning else entry.content):
                fragments = self._reasoning_deltas if reasoning else self._text_deltas
                fragments.append(event.text)
                self._invalidate(immediate=False)
                return
        self._apply_deltas()
        if isinstance(event, (
            OpenSessionResponse, ArchivedThreadOpened, DisplayHistoryLoaded, HistoryUpdatedEvent, TranscriptCleared,
        )):
            self._history_generation += 1
            self._history_state = None
            self._live_trimmed = False
        reduce(self.state, event, now=self._clock())
        self._invalidate()

    def _apply_deltas(self) -> None:
        if self._text_deltas or self._reasoning_deltas:
            _append_delta(self.state, "".join(self._text_deltas), "".join(self._reasoning_deltas))
            self._text_deltas.clear()
            self._reasoning_deltas.clear()

    def stop(self) -> None:
        self._stopped = True
        self._invalidate()
        self.transport.stop()

    # --- rendering ----------------------------------------------------

    async def flush(self) -> bool:
        """Redraw the views if anything changed since the last flush."""
        if not self.dirty:
            return False
        self._apply_deltas()
        self._trim_live_timeline()
        full = self._immediate.is_set()
        self._changed.clear()
        self._immediate.clear()
        if full:
            self._view.render_status(self.status_model())
        await self._view.render_transcript(
            self.transcript,
            thinking=self._history_state is None and self.thinking_activity_visible(),
        )
        if full:
            self._view.render_jobs(tuple(self.state.jobs.values()))
            self._view.render_queue(self.state.human_queue)
            self._view.render_composer(self.composer_model())
            await self._view.render_interaction(self.pending_interaction())
        return True

    def pending_interaction(self) -> InteractionRequest | None:
        request = next(iter(self.state.pending_interactions.values()), None)
        if request is None and self.state.delegated_approvals:
            _, request = next(iter(self.state.delegated_approvals.values()))
        return request

    def _trim_live_timeline(self) -> None:
        """Release completed live entries outside the recent count and byte budget."""
        stream_id = self.state.stream_entry_id

        def protected(entry) -> bool:
            return (
                entry.id == stream_id
                or (isinstance(entry, UserEntry) and entry.delivery is Delivery.PENDING)
                or (isinstance(entry, ToolEntry) and entry.status in OPEN_TOOL_STATUSES)
            )

        self._live_trimmed |= self.state.timeline.trim(
            limit=self._config.history_retention, budget=_HISTORY_TEXT_BUDGET, protected=protected,
        )

    async def flush_loop(self, interval: float = DEFAULT_RENDER_INTERVAL) -> None:
        """Coalesce continued text updates and wake early for interaction events."""
        loop = asyncio.get_running_loop()
        next_stream_frame = 0.0
        while not self._stopped:
            await self._changed.wait()
            if next_stream_frame > loop.time() and not self._immediate.is_set():
                with suppress(TimeoutError):
                    async with asyncio.timeout_at(next_stream_frame):
                        await self._immediate.wait()
            if not self._stopped and await self.flush():
                next_stream_frame = loop.time() + interval

    # --- models -------------------------------------------------------

    def status_model(self) -> StatusLine:
        return status_line_for(self.state, workspace=self._workspace)

    def composer_model(self) -> ComposerModel:
        return ComposerModel(
            facts=self.state.facts,
            submission_in_flight=self.state.submission_in_flight,
            read_only=self.state.read_only,
            viewing_history=self._history_state is not None,
            pending_images=len(self._attachments),
        )

    @property
    def attachments(self) -> tuple[MediaInput, ...]:
        return tuple(self._attachments)

    def attach(self, image: MediaInput) -> None:
        self._attachments.append(image)
        self._invalidate()

    def clear_attachments(self) -> None:
        self._attachments.clear()
        self._invalidate()

    def thinking_activity_visible(self) -> bool:
        """Fill the gap before a stream or tool has its own visible activity."""
        if derive(self.state.facts) is not Status.RUNNING:
            return False
        stream = self.state.timeline.get(self.state.stream_entry_id)
        if isinstance(stream, AssistantEntry) and stream.content:
            return False
        latest = self.state.timeline.get(self.state.timeline.tail_id())
        if isinstance(latest, AssistantEntry) and latest.completed:
            return False
        return not (isinstance(latest, ToolEntry) and latest.status in OPEN_TOOL_STATUSES)

    # --- actions ------------------------------------------------------

    async def connect(self, choose_workspace: WorkspaceChoice | None = None) -> None:
        """Attach, then show what was adopted."""
        try:
            await self.transport.connect(choose_workspace)
        finally:
            await self.flush()

    async def run(self) -> None:
        """Read the event stream until the transport stops, then redraw once."""
        try:
            await self.transport.run()
        finally:
            await self.flush()

    async def watch(self, on_live: Callable[[], Awaitable[None]] | None = None) -> None:
        await self.transport.watch(self._watchdog_needed, on_live)

    def _watchdog_needed(self) -> bool:
        facts = self.state.facts
        return (
            facts.turn_open
            or facts.compaction
            or facts.server_turn is ServerTurn.RUNNING
            or self.state.submission_in_flight
        )

    async def submit(self, text: str, *, delivery: InputDelivery | None) -> str:
        """Send a composer submission with its explicit keyboard delivery mode."""
        following_tail = self._history_state is None and self._view.reader_at_end
        media = list(self._attachments)
        input_id = await self.transport.submit(
            text,
            delivery=delivery,
            media=media,
        )
        # The submission consumed the attachments; a failure is reported
        # visibly, and the user re-attaches if they retry.
        self._attachments.clear()
        # Keep a reader who deliberately paged back on that entry while the new
        # turn streams off-screen. A reader already following the conversation
        # stays pinned despite the composer shrinking during submission.
        if following_tail:
            await self.go_to_tail()
        return input_id

    async def switch_session(
        self,
        session_id: str,
        thread_id: str,
        *,
        mode: str = "resume",
        workspace_root: str | None = None,
        choose_workspace: WorkspaceChoice | None = None,
    ) -> None:
        """Attach to another session and redraw from its baseline."""
        await self.transport.switch(
            session_id=session_id, thread_id=thread_id, mode=mode, workspace_root=workspace_root,
            choose_workspace=choose_workspace,
        )
        await self.flush()

    async def switch_thread(self, thread_id: str) -> None:
        """Attach to another thread of this session (an empty id means the main one)."""
        await self.transport.switch(
            session_id=self.state.session_id, thread_id=thread_id
        )
        await self.flush()

    async def interrupt(self) -> None:
        await self.transport.interrupt()
        await self.flush()

    async def take_over_permission_review(self) -> bool:
        review = self.state.reviewing_permission
        handled = await self.transport.take_over_permission_review(review.interaction_id if review else None)
        if handled:
            await self.flush()
        return handled

    async def respond_permission(
        self,
        request_id: str,
        decision: Literal["allow", "deny"],
        scope: Literal["once", "session"] = "once",
    ) -> None:
        request = self.state.pending_interactions.get(request_id)
        origin = self.state.delegated_approvals.get(request_id)
        if origin is None and not isinstance(request, PermissionRequest):
            raise ValueError(f"No pending permission request {request_id!r}")
        identity = self.state.session_id, self.state.thread_id
        await self.transport.respond_permission(
            request_id, decision, scope, thread_id=origin[0] if origin is not None else None,
        )
        if origin is not None and identity == (self.state.session_id, self.state.thread_id):
            self.dispatch(DelegatedApprovals(tuple(
                value for key, value in self.state.delegated_approvals.items() if key != request_id
            )))

    async def respond_user_input(self, request_id: str, answer: str | None) -> None:
        request = self.state.pending_interactions.get(request_id)
        if not isinstance(request, UserInputRequest):
            raise ValueError(f"No pending user-input request {request_id!r}")
        await self.transport.respond_user_input(request_id, answer)

    async def _show_history_page(
        self, *, cursor=None, before_id=None, after_id=None, newer=False,
        retain_limit: int = 0, fill: bool = False,
    ) -> bool:
        self._history_generation += 1
        generation = self._history_generation
        try:
            page = await self.transport.history_page(cursor=cursor, before_id=before_id, after_id=after_id)
        except Exception as exc:  # noqa: BLE001 — keep the current page visible
            if generation != self._history_generation:
                return False
            self.dispatch(LocalNotice(notice_kind="history", text=f"Could not load history: {exc}", level="warning"))
            await self.flush()
            return False
        if generation != self._history_generation or not page.items:
            return False
        kept = []
        size = 0
        for item in (page.items if newer else reversed(page.items)):
            item_size = estimate_text_bytes(item)
            if kept and size + item_size > _HISTORY_TEXT_BUDGET:
                break
            kept.append(item)
            size += item_size
        if not newer:
            kept.reverse()
        truncated = len(kept) < len(page.items)
        # Include fragments received while the history request was in flight.
        self._apply_deltas()
        previous = self.transcript
        capacity = max(self._config.history_retention, 2 * self._config.history_window)
        timeline, removed_before, removed_after = previous.timeline.with_page(
            display_timeline(kept), newer=newer, limit=capacity, budget=_HISTORY_TEXT_BUDGET,
        )
        boundary_id = previous.timeline.head_id()
        # Keep contiguous previews in the bounded live timeline. The renderer
        # moves its own window; detached history is needed only after eviction.
        if (
            retain_limit and len(previous.timeline) < len(timeline) <= self._config.history_retention
            and (not fill or len(timeline) <= retain_limit)
            and not (removed_before or removed_after or truncated or self._live_trimmed)
        ):
            self.dispatch(HistoryPrepended(timeline, page.older_cursor))
            moved = not fill and await self._view.page_older(self.state)
            await self.flush()
            if (
                not fill and not moved and boundary_id and generation == self._history_generation
                and not self._view.reader_at_end
            ):
                self._view.reveal_loaded_older(self.state, boundary_id)
            return True
        if fill:
            return False
        old_window = self._history_state
        view = HistoryWindow(
            self.state.session_id, self.state.thread_id, timeline, previous.older,
        )
        if old_window is not None:
            view.before_id = old_window.before_id
            view.after_id = old_window.after_id
            view.newer_cursor = old_window.newer_cursor
        # Summary notices have rollout IDs, not transcript cursor IDs.
        def anchor(entries):
            return next((e.id for e in entries if not isinstance(e, NoticeEntry)
                         or e.notice_kind != "compaction"), None)

        if newer:
            if removed_before:
                view.before_id = anchor(timeline)
            view.after_id = anchor(reversed(timeline)) if removed_after or truncated else None
            view.newer_cursor = page.newer_cursor
        else:
            view.older = _older_from_cursor(page.older_cursor)
            view.before_id = anchor(timeline) if removed_before or truncated else None
            if removed_after:
                view.after_id = anchor(reversed(timeline))
        self._history_state = view
        moved = await (self._view.page_newer(view) if newer else self._view.page_older(view))
        if generation != self._history_generation:
            return False
        self._invalidate()
        await self.flush()
        if generation != self._history_generation:
            return False
        if not newer and not moved and boundary_id is not None:
            self._view.reveal_loaded_older(view, boundary_id)
        return True

    async def page_older(self, *, retain_limit: int = 0, fill: bool = False) -> bool:
        if fill:
            older = self.state.older
            if self._history_state is not None or not isinstance(older, HistoryKnown) or self._live_trimmed:
                return False
            return await self._show_history_page(cursor=older.cursor, retain_limit=retain_limit, fill=True)
        generation = self._history_generation
        view = self.transcript
        if await self._view.page_older(view):
            await self.flush()
            return True
        if generation != self._history_generation:
            return False
        if isinstance(view, HistoryWindow):
            if view.before_id is not None:
                return await self._show_history_page(before_id=view.before_id)
            if not isinstance(view.older, HistoryKnown):
                return False
            return await self._show_history_page(cursor=view.older.cursor)
        if not self._live_trimmed and not isinstance(view.older, HistoryKnown):
            return False
        # Live-only notices and in-flight entries do not name archive records.
        for entry in self.state.timeline:
            if isinstance(entry, UserEntry) and entry.delivery is Delivery.ACCEPTED:
                break
            if isinstance(entry, AssistantEntry) and not entry.streaming and not entry.id.startswith("local:"):
                break
            if isinstance(entry, ToolEntry) and entry.status not in OPEN_TOOL_STATUSES:
                break
        else:
            return False
        return await self._show_history_page(before_id=entry.id, retain_limit=retain_limit)

    async def page_newer(self) -> bool:
        generation = self._history_generation
        view = self.transcript
        if await self._view.page_newer(view):
            await self.flush()
            return True
        if generation != self._history_generation:
            return False
        if isinstance(view, HistoryWindow):
            if view.after_id is not None:
                return await self._show_history_page(after_id=view.after_id, newer=True)
            if view.newer_cursor is not None:
                return await self._show_history_page(cursor=view.newer_cursor, newer=True)
        await self.go_to_tail()
        return True

    async def go_to_tail(self) -> None:
        self._history_generation += 1
        self._history_state = None
        self._invalidate()
        await self.flush()
        await self._view.go_to_tail(self.state)

    async def clear_transcript(self) -> None:
        """Forget the rendered conversation; the next snapshot restores it."""
        self.dispatch(TranscriptCleared())
        await self.flush()


__all__ = ["TuiController", "ViewPort"]
