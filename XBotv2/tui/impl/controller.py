"""The controller: the one place that wires transport, reducer, and views.

It owns the session state, feeds every incoming event through the reducer, and
tells the views to redraw. Two properties it is responsible for:

* **rendering is coalesced** -- dispatching an event never renders, and a burst of
  events costs one render, so render work cannot pile up behind the stream;
* **the views are told, never asked** -- the controller builds the models
  (status, jobs, composer) from the state, so no view re-derives anything.
"""

from __future__ import annotations

import asyncio
from collections import deque
from contextlib import suppress
import time
from dataclasses import replace
from typing import Any, Awaitable, Callable, Literal, Protocol, Sequence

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
    InteractionRequest,
    LocalNotice,
    TranscriptCleared,
    UiEvent,
)
from XBotv2.tui.impl.state import (
    HistoryKnown,
    SessionState,
    reduce,
    _rebuild_display_items,
    _older_from_cursor,
)
from XBotv2.tui.impl.status import ServerTurn, Status, derive
from XBotv2.tui.impl.timeline import AssistantEntry, Delivery, ToolEntry, UserEntry, estimate_text_bytes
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
        self, state: SessionState, *, thinking: bool
    ) -> bool: ...

    @property
    def reader_at_end(self) -> bool: ...

    def render_status(self, model: StatusLine) -> None: ...

    def render_jobs(self, jobs: Sequence[JobView]) -> None: ...

    def render_queue(self, items: Sequence[PendingInputData]) -> None: ...

    def render_composer(self, model: ComposerModel) -> None: ...

    async def render_interaction(self, request: InteractionRequest | None) -> None: ...

    async def page_older(self, state: SessionState) -> bool: ...

    async def page_newer(self, state: SessionState) -> bool: ...

    def reveal_loaded_older(self, state: SessionState, boundary_id: str) -> None: ...

    async def go_to_tail(self, state: SessionState) -> None: ...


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
        self._history_state: SessionState | None = None
        self._history_generation = 0
        self._history_newer = None
        self._history_before_id: str | None = None
        self._history_after_id: str | None = None
        self._live_trimmed = False
        self._view = view
        self._clock = clock
        self._workspace = workspace
        self._changed = asyncio.Event()
        self._immediate = asyncio.Event()
        self._invalidate()
        self._stopped = False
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
    def dirty(self) -> bool:
        return self._changed.is_set()

    def _invalidate(self, *, immediate: bool = True) -> None:
        self._changed.set()
        if immediate:
            self._immediate.set()

    def dispatch(self, event: UiEvent) -> None:
        """Apply one event and mark the views stale. Never renders."""
        if isinstance(event, DelegatedApprovals) and not (event.items or self.state.delegated_approvals):
            return
        if isinstance(event, (OpenSessionResponse, ArchivedThreadOpened, HistoryUpdatedEvent, TranscriptCleared)):
            self._history_generation += 1
            self._history_state = None
            self._history_newer = None
            self._history_before_id = None
            self._history_after_id = None
            self._live_trimmed = False
        continued = False
        if isinstance(event, (AssistantTextDelta, AssistantReasoningDelta)):
            if not event.text:
                return
            entry = self.state.timeline.get(self.state.stream_entry_id)
            if isinstance(entry, AssistantEntry):
                continued = bool(entry.content if isinstance(event, AssistantTextDelta) else entry.reasoning)
        reduce(self.state, event, now=self._clock())
        self._invalidate(immediate=not continued)

    def stop(self) -> None:
        self._stopped = True
        self._invalidate()
        self.transport.stop()

    # --- rendering ----------------------------------------------------

    async def flush(self) -> bool:
        """Redraw the views if anything changed since the last flush."""
        if not self.dirty:
            return False
        self._trim_live_timeline()
        full = self._immediate.is_set()
        self._changed.clear()
        self._immediate.clear()
        if full:
            self._view.render_status(self.status_model())
        await self._view.render_transcript(
            self._history_state or self.state,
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
                or (isinstance(entry, ToolEntry) and entry.status in {"pending", "running"})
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
        return not (isinstance(latest, ToolEntry) and latest.status in {"pending", "running"})

    # --- actions ------------------------------------------------------

    async def connect(self) -> None:
        """Attach, then show what was adopted."""
        try:
            await self.transport.connect()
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

    async def submit(self, text: str, *, delivery: Literal["queue", "steer"]) -> str:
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
    ) -> None:
        """Attach to another session and redraw from its baseline."""
        await self.transport.switch(
            session_id=session_id, thread_id=thread_id, mode=mode, workspace_root=workspace_root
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

    async def respond_user_input(self, request_id: str, answer: str) -> None:
        request = self.state.pending_interactions.get(request_id)
        if not isinstance(request, UserInputRequest):
            raise ValueError(f"No pending user-input request {request_id!r}")
        if not answer.strip():
            raise ValueError("User-input answer must be non-empty")
        await self.transport.respond_user_input(request_id, answer)

    async def _show_history_page(self, *, cursor=None, before_id=None, after_id=None, newer=False) -> bool:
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
        previous = self._history_state or self.state
        previous_entries = list(previous.timeline)
        view = replace(self.state, viewing_history=True)
        _rebuild_display_items(view, tuple(kept))
        incoming = list(view.timeline)
        from XBotv2.tui.impl.timeline import Timeline
        view.timeline = Timeline()
        ordered = previous_entries + incoming if newer else incoming + previous_entries
        unique = deque({entry.id: entry for entry in ordered}.values())
        capacity = max(self._config.history_retention, 2 * self._config.history_window)
        boundary_id = (previous_entries[-1 if newer else 0].id if previous_entries else None)
        total = sum(estimate_text_bytes(vars(entry)) for entry in unique)
        removed_before = removed_after = False
        while len(unique) > 2 and (len(unique) > capacity or total > _HISTORY_TEXT_BUDGET):
            # Retain the visible boundary and at least one adjacent new entry.
            from_start = newer
            if unique[0 if from_start else -1].id == boundary_id:
                from_start = not from_start
            removed = unique.popleft() if from_start else unique.pop()
            total -= estimate_text_bytes(vars(removed))
            removed_before |= from_start
            removed_after |= not from_start
        for entry in unique:
            view.timeline.upsert(entry)
        if newer:
            view.older = previous.older
            self._history_before_id = unique[0].id if removed_before else self._history_before_id
            self._history_after_id = unique[-1].id if removed_after or truncated else None
            self._history_newer = page.newer_cursor
        else:
            view.older = _older_from_cursor(page.older_cursor)
            self._history_before_id = unique[0].id if removed_before or truncated else None
            if removed_after:
                self._history_after_id = unique[-1].id
            elif self._history_state is None:
                self._history_newer = None
        self._history_state = view
        self._invalidate()
        await self.flush()
        if generation != self._history_generation:
            return False
        if newer:
            await self._view.page_newer(view)
        else:
            if not await self._view.page_older(view) and previous_entries:
                self._view.reveal_loaded_older(view, previous_entries[0].id)
        return True

    async def page_older(self) -> bool:
        view = self._history_state or self.state
        if await self._view.page_older(view):
            await self.flush()
            return True
        if self._history_state is not None:
            if self._history_before_id is not None:
                return await self._show_history_page(before_id=self._history_before_id)
            if not isinstance(view.older, HistoryKnown):
                return False
            return await self._show_history_page(cursor=view.older.cursor)
        if not self._live_trimmed and not isinstance(view.older, HistoryKnown):
            return False
        # Live-only notices and in-flight entries do not name archive records.
        for entry in self.state.timeline:
            if isinstance(entry, UserEntry) and entry.delivery is Delivery.ACCEPTED:
                return await self._show_history_page(before_id=entry.id)
            if isinstance(entry, AssistantEntry) and not entry.streaming and not entry.id.startswith("local:"):
                return await self._show_history_page(before_id=entry.id)
            if isinstance(entry, ToolEntry) and entry.status not in {"pending", "running"}:
                return await self._show_history_page(before_id=entry.id)
        return False

    async def load_older(self) -> bool:
        return await self.page_older()

    async def page_newer(self) -> bool:
        view = self._history_state or self.state
        if await self._view.page_newer(view):
            await self.flush()
            return True
        if self._history_state is not None:
            if self._history_after_id is not None:
                return await self._show_history_page(after_id=self._history_after_id, newer=True)
            if self._history_newer is not None:
                return await self._show_history_page(cursor=self._history_newer, newer=True)
        await self.go_to_tail()
        return True

    async def go_to_tail(self) -> None:
        self._history_generation += 1
        self._history_state = None
        self._history_newer = None
        self._history_before_id = None
        self._history_after_id = None
        self._invalidate()
        await self.flush()
        await self._view.go_to_tail(self.state)

    async def clear_transcript(self) -> None:
        """Forget the rendered conversation; the next snapshot restores it."""
        self.dispatch(TranscriptCleared())
        await self.flush()


__all__ = ["TuiController", "ViewPort"]
