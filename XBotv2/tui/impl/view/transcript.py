"""The transcript view: a mounted window over a timeline, updated by id.

The view holds the mounted entry ids and which id the window is anchored at.
Positions are never compiled into numbers that other code has to keep in step,
and nothing outside the window is touched. A controller-supplied thinking
activity may be mounted after the timeline tail, but it is transient presentation
and never becomes an entry.

An entry is rendered once and afterwards only ever updated *with that same
entry*, so a streamed answer cannot land in another message's widget.

Whether the reader is following the tail is not stored here: it is asked of the
scroll container, which is the only thing that actually knows.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from weakref import ReferenceType, WeakSet, ref

from rich.markdown import Markdown
from rich.text import Text
from textual import on
from textual.containers import VerticalScroll
from textual.events import MouseScrollDown, MouseScrollUp
from textual.geometry import Size
from textual.layout import DockArrangeResult
from textual.message import Message
from textual.scrollbar import ScrollDown, ScrollTo, ScrollUp
from textual.widget import Widget
from textual.widgets import Static

from XBotv2.session.api.records import DisplayBodyPage
from XBotv2.tui.impl.state import (
    HistoryAvailable,
    OlderHistory,
    HistoryWindow,
    SessionState,
)
from XBotv2.tui.impl.timeline import AssistantEntry, Entry, Timeline, TimelineWindow, ToolEntry
from XBotv2.tui.impl.config import DEFAULT_EXPANDED_BLOCK_LINES
from XBotv2.tui.impl.view.blocks import ClampedBlock, LazyBodyBlock
from XBotv2.tui.impl.view.entries import (
    ArchivedMessageBody,
    EntryWidget,
    entry_body_changed,
    entry_widget,
    prepare_entry_body,
    update_entry_widget,
)
from XBotv2.tui.impl.view.plan import ViewPlan, plan_entries


class TranscriptScroll(VerticalScroll):
    """The scrolling container the transcript is mounted into.

    It owns the reader's stable visible-entry anchor. A resize changes wrapping
    and therefore invalidates Textual's numeric scroll offset; the anchor lets
    this container restore the same entry without making the timeline remember
    presentation position.
    """

    can_focus = True
    DEFAULT_CSS = "TranscriptScroll { scrollbar-gutter: stable; }"

    class HistoryEdge(Message):
        def __init__(self, *, older: bool, fill: bool = False) -> None:
            super().__init__()
            self.older = older
            self.fill = fill

    def fill_short_tail(self) -> None:
        if self.following_tail and self.max_scroll_y == 0:
            self.post_message(self.HistoryEdge(older=True, fill=True))

    def scroll_history(self, *, older: bool, rows: float | None = None) -> None:
        """Move the reader and load an adjacent page at the requested edge."""
        distance = self.scrollable_content_region.height if rows is None else rows
        self._reading_block = None
        self.cancel_tail_follow()
        self.clear_reader_anchor()
        target = self.scroll_y + (-distance if older else distance)
        self.scroll_to(y=target, animate=False, immediate=True)
        at_edge = self.scroll_y <= 0 if older else self.is_vertical_scroll_end
        if at_edge:
            self.post_message(self.HistoryEdge(older=older))

    @on(MouseScrollUp)
    @on(MouseScrollDown)
    def _scroll_history_by_wheel(self, event: MouseScrollUp | MouseScrollDown) -> None:
        if event.ctrl or event.shift:
            return
        event.prevent_default()
        event.stop()
        older = isinstance(event, MouseScrollUp)
        step = self.app.scroll_sensitivity_y
        if self._paging_wheel is not None:
            # The old offset has no meaning during a window replacement.
            # Keep relative input, bounded to one screen, until the frame lands.
            height = self.scrollable_content_region.height
            self._paging_wheel = max(-height, min(height, self._paging_wheel + (-step if older else step)))
            return
        if self._wheel_target is None:
            self._wheel_target = self.scroll_y
            self.call_later(self._flush_wheel)
        # Clamp each step so reversing at either edge moves away immediately.
        self._wheel_target = min(self.max_scroll_y, max(0, self._wheel_target + (-step if older else step)))
        self._wheel_older = older

    def reset_wheel(self) -> None:
        self._paging_wheel = self._wheel_target = None

    def begin_page(self) -> None:
        self._paging_wheel = 0

    def finish_page(self) -> None:
        delta, self._paging_wheel = self._paging_wheel, None
        if delta:
            self.scroll_history(older=delta < 0, rows=abs(delta))

    def _flush_wheel(self) -> None:
        if self._expanding:
            return
        target, self._wheel_target = self._wheel_target, None
        if target is not None:
            delta = target - self.scroll_y
            self.scroll_history(older=delta < 0 if delta else self._wheel_older, rows=abs(delta))

    @on(ScrollUp)
    @on(ScrollDown)
    def _scroll_history_by_track(self, event: ScrollUp | ScrollDown) -> None:
        event.prevent_default()
        event.stop()
        self.scroll_history(older=isinstance(event, ScrollUp))

    @on(ScrollTo)
    def _scroll_history_by_thumb(self, event: ScrollTo) -> None:
        if event.y is None or event.y == self.scroll_y:
            return
        event.prevent_default()
        event.stop()
        self.scroll_history(older=event.y < self.scroll_y, rows=abs(event.y - self.scroll_y))

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._paging_wheel: int | None = None
        self._wheel_target: float | None = None
        self._wheel_older = False
        self._reader_anchor: EntryWidget | None = None
        self._reader_anchor_y = 0
        self._reading_block: ReferenceType[ClampedBlock] | None = None
        self._tail_follow_pending = False
        self._tail_follow_generation = 0
        self._reader_viewport = self.size
        self._archive_refresh_pending = False
        self._expanding = False
        self._pending_open: WeakSet[EntryWidget] = WeakSet()

    @property
    def following_tail(self) -> bool:
        """Whether incoming transcript rows may move the viewport."""
        block = self._reading_block() if self._reading_block is not None else None
        if block is not None and block.is_attached and block.expanded:
            return False
        # During arrange(), asking Textual for widget.size can recursively
        # build the entire compositor map, including offscreen history.
        return self._tail_follow_pending or self.scroll_offset.y == self.max_scroll_y or not self.container_size

    @on(ClampedBlock.Reading)
    def _pause_for_block_reader(self, event: ClampedBlock.Reading) -> None:
        if self._reading_block is not None and self._reading_block() is event.block:
            return
        self._reading_block = ref(event.block)
        self.cancel_tail_follow()
        self.preserve_reader_position()

    def reveal_block(self, block: ClampedBlock) -> None:
        """Keep the requested heading visible while the expanded body loads."""
        self.cancel_tail_follow()
        self.clear_reader_anchor()
        self._reading_block = ref(block)

        def reveal() -> None:
            if (
                self._reading_block is not None and self._reading_block() is block
                and block.is_attached and block.expanded
            ):
                self.scroll_to_widget(block, top=True, animate=False, immediate=True)
                self.load_visible_archive_after_refresh()

        self.call_after_refresh(reveal)

    def resume_live_body(self) -> None:
        block = self._reading_block() if self._reading_block is not None else None
        self._reading_block = None
        if block is not None and block.is_attached and block.expanded and block.plan.streaming:
            block.scroll_end(animate=False, immediate=True)

    def watch_scroll_y(self, old_value: float, new_value: float) -> None:
        super().watch_scroll_y(old_value, new_value)
        if old_value == new_value:
            return
        self.clear_reader_anchor()
        # The indexed placements already reflect the new scroll offset. Open
        # entering rows before painting, avoiding a frame of folded headings.
        self._schedule_archive(before_paint=bool(self._pending_open))

    def arrange(self, size: Size, optimal: bool = False) -> DockArrangeResult:
        arrangement = super().arrange(size, optimal)
        if optimal:
            return arrangement
        bottom = max(0, arrangement.total_region.bottom - size.height)
        anchor = self._reader_anchor
        target = bottom if anchor is None and self.following_tail else self.scroll_y
        if anchor is not None:
            placement = next((item for item in arrangement.placements if item.widget is anchor), None)
            if placement is None:
                self.clear_reader_anchor()
            else:
                target = placement.region.y - self._reader_anchor_y
        y = min(bottom, max(0, target))
        if y != self.scroll_y:
            # Page changes and rewrapping can shrink the scroll range before
            # Textual updates max_scroll_y. Paint with the new range.
            if self._wheel_target is not None:
                self._wheel_target += y - self.scroll_y
            self.set_reactive(Widget.scroll_y, y)
            self.set_reactive(Widget.scroll_target_y, y)
            if self.show_vertical_scrollbar:
                self.vertical_scrollbar.position = y
        return arrangement

    def on_resize(self) -> None:
        self.load_visible_archive_after_refresh()
        size = self.size
        if size == self._reader_viewport:
            return
        self._reader_viewport = size
        if self._reader_anchor is None and self.following_tail:
            self.follow_tail_after_refresh()
        height = self.scrollable_content_region.height
        for block in self.query(ClampedBlock):
            block.fit_height(height)

    def load_visible_archive_after_refresh(self) -> None:
        self._schedule_archive(before_paint=False)

    def _schedule_archive(self, *, before_paint: bool) -> None:
        if not self._archive_refresh_pending:
            self._archive_refresh_pending = True
            schedule = self.call_later if before_paint else self.call_after_refresh
            schedule(self._load_visible_archive)

    async def toggle_blocks(self) -> None:
        """Apply Ctrl+O to this window without laying out hidden bodies."""
        blocks = [item for item in self.query(ClampedBlock) if item.collapsible]
        if not blocks:
            return
        close = bool(self._pending_open) or any(block.expanded for block in blocks)
        self._pending_open.clear()
        following = self.following_tail
        rows = self.visible_entry_rows()
        tool = None
        if following and not close:
            # A folded group can contain hidden controls with stale regions.
            # Keep following its newest member, not a previous tool heading.
            tool = next((
                block for row in sorted(rows, key=rows.__getitem__, reverse=True)
                for block in row.children
                if isinstance(block, ClampedBlock) and block.display
                and (isinstance(block, ToolGroup) or block.has_class("tool-call"))
            ), None)
        if not following:
            self._remember_reader_anchor(rows)
        with self.app.batch_update():
            if close:
                for block in blocks:
                    if block.expanded:
                        block.toggle()
            else:
                self._pending_open.update(block.parent for block in blocks)
                await self._expand_visible(rows)
        self.load_visible_archive_after_refresh()
        if following:
            if tool is None or isinstance(tool, ToolGroup) or not tool.expanded:
                self.follow_tail_after_refresh()
            else:
                self.reveal_block(tool)

    async def _expand_visible(self, rows: dict[EntryWidget, int], *, upward: bool = False) -> bool:
        # Open from the reading edge. Once the expanded rows cover a screen,
        # recheck the real placements before preparing more.
        height = self.scrollable_content_region.height
        tail = upward or self.following_tail
        remaining = height
        changed = False
        for row in sorted(rows, key=rows.__getitem__, reverse=tail):
            if row not in self._pending_open:
                continue
            read_now = self._expanding and not changed
            changed = True
            self._pending_open.discard(row)
            group = next((child for child in row.children if isinstance(child, ToolGroup)), None)
            if group is not None and not group.expanded:
                group.open_rows()
                self._pending_open.update(group.members[1:])
            if (mount := row.materialize()) is not None:
                await mount
            for block in row.children:
                if isinstance(block, ClampedBlock) and block.collapsible and not block.expanded:
                    # Only the leading row is certain to stay visible after reflow.
                    if isinstance(block, LazyBodyBlock):
                        block.toggle(defer_read=not read_now)
                    else:
                        block.toggle()
                    remaining -= min(block.max_lines, block.lines + 1)
            if remaining <= 0:
                break
        return changed

    async def _load_visible_archive(self) -> None:
        self._archive_refresh_pending = False
        # Textual may still expose the previous frame after a scroll. Use the
        # same indexed layout and current offset as the reader anchor.
        height = self.scrollable_content_region.height
        rows = self.visible_entry_rows()
        pending = bool(self._pending_open) and not self._pending_open.isdisjoint(rows)
        upward = False
        if rows and self._reader_anchor is None and not self.following_tail:
            # When a new row enters at the top, keep the previous text in
            # place as that row grows above it. Home still targets row zero.
            if pending and self.scroll_y > 0 and min(rows, key=rows.__getitem__) in self._pending_open:
                stable = {row: y for row, y in rows.items() if row not in self._pending_open}
                if stable:
                    self._remember_reader_anchor(stable)
                    upward = True
            if not upward:
                self._remember_reader_anchor(rows)
        if pending:
            self._expanding = True
            try:
                with self.app.batch_update():
                    changed = await self._expand_visible(rows, upward=upward)
            finally:
                self.call_after_refresh(self._finish_expansion)
            if changed:
                self.load_visible_archive_after_refresh()
                return
        for entry, y in rows.items():
            if not any(
                isinstance(child, (ArchivedMessageBody, LazyBodyBlock)) and child.preview_pending
                for child in entry.children
            ):
                continue
            for item in entry.arrange(entry.container_size).placements:
                if (isinstance(item.widget, (ArchivedMessageBody, LazyBodyBlock))
                        and y + item.region.y < height and y + item.region.bottom > 0):
                    item.widget.load_preview()

    def _finish_expansion(self) -> None:
        # Apply accumulated wheel movement against the new row heights.
        self._expanding = False
        self._flush_wheel()

    def visible_entry_rows(self) -> dict[EntryWidget, int]:
        viewport = self.scrollable_content_region.size.region + self.scroll_offset
        placements = super().arrange(viewport.size).get_visible_placements(viewport)
        return {
            item.widget: item.region.y - viewport.y
            for item in placements
            if isinstance(item.widget, EntryWidget) and item.region.height
        }

    def _remember_reader_anchor(self, rows=None) -> None:
        if rows is None:
            rows = self.visible_entry_rows()
        if rows:
            self._reader_anchor = min(rows, key=rows.__getitem__)
            self._reader_anchor_y = rows[self._reader_anchor]

    def preserve_reader_position(self) -> None:
        if self._reader_anchor is None or self._reader_anchor.parent is not self:
            self._remember_reader_anchor()

    def position_reader(self, anchor: EntryWidget, row: int) -> None:
        self._reader_anchor, self._reader_anchor_y = anchor, row
        self.refresh(layout=True)

    def clear_reader_anchor(self) -> None:
        """Clear the old position before explicit navigation."""
        self._reader_anchor = None

    def scroll_to_tail(self) -> None:
        """Show the tail without preserving an invalid offset after shrink."""
        self.clear_reader_anchor()
        if self.max_scroll_y <= 0:
            self.scroll_home(animate=False, immediate=True)
        else:
            self.scroll_end(animate=False, immediate=True)

    def follow_tail_after_refresh(self) -> None:
        """Settle the newest layout without stacking another scroll chain."""
        if self._tail_follow_pending:
            return
        self._tail_follow_pending = True
        self._tail_follow_generation += 1
        generation = self._tail_follow_generation

        def follow() -> None:
            if (
                not self._tail_follow_pending
                or generation != self._tail_follow_generation
            ):
                return
            self._tail_follow_pending = False
            self.scroll_to_tail()

        self.call_after_refresh(follow)

    def cancel_tail_follow(self) -> None:
        """Cancel deferred tail pins before explicit reader navigation."""
        self.anchor(False)
        self._tail_follow_pending = False
        self._tail_follow_generation += 1


class ThinkingActivity(Static):
    """Transient turn activity; deliberately not a timeline entry."""

    DEFAULT_CSS = """
    ThinkingActivity {
        height: 1;
        width: 1fr;
        margin-bottom: 0;
        padding-left: 1;
        color: ansi_default;
        text-style: dim;
    }
    """

    def __init__(self) -> None:
        super().__init__("✳ Thinking…", id="thinking-activity")


def older_history_label(older: OlderHistory) -> str | None:
    """What the transcript says above its oldest entry, or nothing to say.

    Tell the reader when earlier archived messages are available.
    """
    if isinstance(older, HistoryAvailable):
        return "Scroll up for earlier messages"
    return None


def _groupable(entry: Entry | None) -> bool:
    return isinstance(entry, ToolEntry) and entry.status == "success" and not entry.turn_footer


def _empty_assistant(entry: Entry | None) -> bool:
    return isinstance(entry, AssistantEntry) and not (
        entry.content or entry.reasoning or entry.turn_footer
        or (entry.reasoning_ref and entry.reasoning_ref.length)
        or (entry.body_ref and entry.body_ref.length)
    )


def _tool_runs(timeline: Timeline, ids: tuple[str, ...]) -> dict[str, list[str]]:
    groups = {}
    run = []
    for identity in ids:
        entry = timeline.get(identity)
        if _empty_assistant(entry):
            continue
        if _groupable(entry):
            run.append(identity)
            if len(run) == 2:
                groups[run[0]] = run
        else:
            run = []
    return groups


class ToolGroup(ClampedBlock):
    """Fold consecutive completed calls without copying their bodies or changing history."""

    def __init__(self, label: str, members: tuple[EntryWidget, ...]) -> None:
        super().__init__("", label=label, always_collapsible=True, inline_label=True, classes="tool-group")
        self.members = members

    def open_rows(self) -> None:
        super().toggle()
        self.reveal(True, defer=True)

    def reveal(self, visible: bool, *, defer: bool = False) -> None:
        if visible and not defer:
            for row in self.members:
                row.materialize()
        # The group title lives inside the first row, above its own call.
        for child in self.members[0].children:
            if child is not self:
                child.display = visible
        for row in self.members[1:]:
            row.display = visible

    def toggle(self) -> None:
        super().toggle()
        self.reveal(self.expanded)
        if not self.expanded and isinstance(container := self.members[0].parent, TranscriptScroll):
            container._pending_open.difference_update(self.members)


class TranscriptView:
    """Owns the mounted window over one timeline."""

    def __init__(
        self,
        container: TranscriptScroll,
        *,
        limit: int = 100,
        expanded_block_lines: int = DEFAULT_EXPANDED_BLOCK_LINES,
        assistant_label: str = "Assistant",
        body_reader=None,
    ) -> None:
        if limit < 1:
            raise ValueError("transcript window limit must be positive")
        self.container = container
        self.body_reader = body_reader
        self._body_reads = asyncio.Semaphore(4)
        self._first_pages: OrderedDict[tuple, DisplayBodyPage] = OrderedDict()
        self._identity = None
        self.limit = limit
        self.expanded_block_lines = expanded_block_lines
        self.assistant_label = assistant_label
        self.live_reasoning = False
        self._widgets: dict[str, Widget] = {}
        self._groups: dict[str, ToolGroup] = {}
        self._mounted: tuple[str, ...] = ()
        # The reader's only view of what the client does not hold. It is mounted
        # only while there is something to say, and always ahead of the first
        # entry: entries are inserted relative to other entries, so it stays
        # above the window however far back the reader pages.
        self.older_notice = Static("", id="older-history")
        self._notice_mounted = False
        self._thinking_activity: ThinkingActivity | None = None
        self._anchor: str | None = None
        self._rendered: dict[str, Entry] = {}
        # Two renders can be asked for at once: the frame loop flushes while a
        # submission flushes. Both would plan from the same mounted set and each
        # mount a widget for the same entry, leaving one orphaned in the DOM
        # forever. Rendering the window is serialized here, where the DOM is owned.
        self._lock = asyncio.Lock()

    # --- state --------------------------------------------------------

    @property
    def mounted_ids(self) -> tuple[str, ...]:
        return self._mounted

    @property
    def anchor(self) -> str | None:
        """The id the window ends at; ``None`` means the tail."""
        return self._anchor

    @property
    def widget_count(self) -> int:
        return len(self._widgets)

    def set_live_reasoning(self, enabled: bool, stream_id: str | None = None) -> bool:
        """Apply the default disclosure to the active stream and later ones."""
        if enabled == self.live_reasoning:
            return False
        self.live_reasoning = enabled
        if stream_id is not None:
            self._rendered.pop(stream_id, None)
        return True

    @property
    def reader_at_end(self) -> bool:
        """Whether the reader is following the tail -- asked, never remembered."""
        return self._anchor is None and self.container.following_tail

    def widget_for(self, entry_id: str) -> Widget | None:
        return self._widgets.get(entry_id)

    def _window(self, timeline: Timeline) -> TimelineWindow:
        window = timeline.window(size=self.limit, end=self._anchor)
        if not window.start_index:
            return window
        # A run of folded calls consumes one row. Borrow at most one adjacent
        # window from the retained timeline when the current one is sparse.
        height = self.container.scrollable_content_region.height
        rows = 0
        calls = folded = False
        for identity in reversed(window.ids):
            entry = timeline.get(identity)
            if _empty_assistant(entry):
                continue
            grouped = _groupable(entry)
            if calls and grouped:
                folded = True
            else:
                rows += 1
                if rows >= height:
                    return window
            calls = grouped
        if not folded:
            return window
        return timeline.window(size=2 * self.limit, end=self._anchor)

    def window(self, state: SessionState | HistoryWindow) -> ViewPlan:
        """The plan this view would apply for ``state`` right now."""
        window = self._window(state.timeline)
        return plan_entries(window.ids, self._mounted)

    # --- rendering ----------------------------------------------------

    async def render(self, state: SessionState | HistoryWindow, *, thinking: bool = False) -> bool:
        """Bring the mounted window in line with ``state``; report if it moved."""
        async with self._lock:
            return await self._render_locked(state, thinking=thinking)

    async def _render_locked(
        self, state: SessionState | HistoryWindow, *, thinking: bool | None = None,
        page_newer: bool | None = None,
    ) -> bool:
        identity = (state.session_id, state.thread_id)
        switching = self._identity != identity
        retired = ()
        if switching:
            self._first_pages.clear()
            self.container.reset_wheel()
            self.container._pending_open.clear()
            retired = tuple(widget for widget in self._widgets.values() if widget.parent is self.container)
            self._groups.clear()
            self._widgets.clear()
            self._rendered.clear()
            self._mounted = ()
            self._anchor = None
            self._identity = identity
        if self._anchor is not None and self._anchor not in state.timeline:
            # The anchored entry left the timeline (history rewritten, or the
            # state window moved past it). Fall back to the tail, because the
            # only alternative is inventing a position.
            self._anchor = None
        plan = self._reuse_transition_widgets(state, self.window(state))
        prepared: dict[str, tuple[Entry, Text | Markdown | None]] = {}
        to_mount = set(plan.mount)
        for entry_id in plan.mounted:
            entry = state.timeline.get(entry_id)
            previous = self._rendered.get(entry_id)
            if entry is None or (entry is previous and entry_id not in to_mount):
                continue
            # Replayed previews may be new objects with identical content. Keep
            # their controls, including deferred members of folded tool groups.
            if entry_id not in to_mount and isinstance(entry, ToolEntry) and entry == previous:
                self._rendered[entry_id] = entry
                continue
            body = (
                await prepare_entry_body(
                    entry, self.container, mounted=self._widgets.get(entry_id),
                )
                if entry_id in to_mount or entry_body_changed(entry, previous)
                else None
            )
            prepared[entry_id] = (entry, body)
        # Preparation leaves the old screen interactive. Read the reader's
        # intent afterwards, but *before* the content grows: once the window is
        # taller than the viewport, "is at the end" is false by definition, and
        # asking afterwards would silently stop following the tail.
        if switching:
            self.container.cancel_tail_follow()
            self.container.clear_reader_anchor()
        paging = page_newer is not None
        following = not paging and (switching or self.reader_at_end)
        if not paging and not following and (prepared or plan.remove):
            self.container.preserve_reader_position()
        # Textual places streamed rows at the new scroll offset during layout.
        # Waiting until after refresh would first draw at the old offset, then
        # repaint the viewport as it follows the new tail.
        stream_id = state.stream_entry_id
        follow_in_layout = (
            following and bool(prepared) and not plan.remove and self.container.max_scroll_y > 0
            and stream_id in self._rendered and stream_id in plan.mounted
        )
        # A page or bounded-tail transition can remove and mount many widgets.
        # Every individual DOM operation is awaited; without one Textual repaint
        # batch the terminal may draw those intermediate, incomplete trees as a
        # visible full-window flash. State and widget identity are already
        # diffed above -- this makes their presentation atomic as well.
        with self.container.app.batch_update():
            if paging:
                self.container.cancel_tail_follow()
                self.container.clear_reader_anchor()
                rows = self.container.visible_entry_rows()
                identities = reversed(plan.mounted) if page_newer else iter(plan.mounted)
                for identity in identities:
                    widget = self._widgets.get(identity)
                    if isinstance(widget, EntryWidget) and widget in rows:
                        self.container.position_reader(widget, rows[widget])
                        break
            if follow_in_layout:
                self.container.cancel_tail_follow()
                self.container.clear_reader_anchor()
                self.container.anchor()
                self.container.call_after_refresh(self.container.anchor, False)
            if retired:
                await self.container.remove_children(retired)
            changed = await self._render_older_notice(state)
            regroup = plan.mount or plan.remove or any(
                isinstance(entry, ToolEntry)
                or _empty_assistant(entry) != _empty_assistant(self._rendered.get(entry.id))
                for entry, _ in prepared.values()
            )
            groups = _tool_runs(state.timeline, plan.mounted) if regroup else None
            changed = await self._apply(plan, prepared, groups) or changed
            changed = await self._refresh_changed(plan, prepared) or changed
            if groups is not None:
                await self._group_tools(groups)
            if thinking:
                stream = state.timeline.get(state.stream_entry_id)
                if isinstance(stream, AssistantEntry) and stream.reasoning:
                    thinking = False
            changed = await self._sync_thinking_activity(thinking) or changed or bool(retired)
        if changed and following and not follow_in_layout:
            # The scroll target is only known after the new widgets have been
            # laid out. Recompute from the post-layout range: a block collapse
            # may leave the transcript shorter than its viewport.
            self.container.follow_tail_after_refresh()
        if changed:
            self.container.load_visible_archive_after_refresh()
        if (
            following and plan.mount and isinstance(state, SessionState)
            and isinstance(state.older, HistoryAvailable) and len(state.timeline) < self.limit
        ):
            self.container.call_after_refresh(self.container.fill_short_tail)
        return changed

    async def _render_older_notice(self, state: SessionState | HistoryWindow) -> bool:
        """Show, above the window, what the client knows about older messages."""
        label = older_history_label(state.older)
        if isinstance(state, HistoryWindow):
            label = "History" + (f" · {label}" if label else "")
        if label is None:
            if self._notice_mounted:
                await self.older_notice.remove()
                self._notice_mounted = False
                return True
            return False
        changed = str(self.older_notice.content) != label
        if changed:
            self.older_notice.update(label)
        if self._notice_mounted:
            return changed
        first = self._widgets.get(self._mounted[0]) if self._mounted else None
        if first is None:
            await self.container.mount(self.older_notice)
        else:
            await self.container.mount(self.older_notice, before=first)
        self._notice_mounted = True
        return True

    async def _apply(
        self,
        plan: ViewPlan,
        prepared: dict[str, tuple[Entry, Text | Markdown | None]],
        groups: dict[str, list[str]] | None,
    ) -> bool:
        removals = []
        for entry_id in plan.remove:
            widget = self._widgets.pop(entry_id, None)
            self._rendered.pop(entry_id, None)
            if widget is not None and widget.parent is not None:
                self.container._pending_open.discard(widget)
                removals.append(widget)
        if removals:
            await self.container.remove_children(removals)
        mounted = {}
        # Neighbouring archived calls initially need only their shared heading.
        deferred = {key for run in groups.values() for key in run} if groups and plan.mount else ()
        for entry_id in plan.mount:
            if entry_id not in prepared:
                continue
            entry, body = prepared[entry_id]
            widget = entry_widget(
                entry,
                body_renderable=body,
                defer_tool=entry_id in deferred and entry.args_ref is not None,
                expanded_block_lines=self.expanded_block_lines,
                assistant_label=self.assistant_label,
                live_reasoning=self.live_reasoning,
                body_reader=self._display_reader(),
                before_body_layout=self._before_body_layout,
            )
            self._widgets[entry_id] = widget
            self._rendered[entry_id] = entry
            mounted[entry_id] = widget
        if mounted:
            group = []
            for entry_id in plan.mounted:
                if entry_id in mounted:
                    group.append(mounted[entry_id])
                elif group and (reference := self._widgets.get(entry_id)) is not None:
                    await self.container.mount(*group, before=reference)
                    group.clear()
            if group:
                reference = self._thinking_activity
                await self.container.mount(
                    *group,
                    before=reference
                    if reference is not None and reference.parent is not None
                    else None,
                )
        self._mounted = plan.mounted
        return bool(removals or mounted)

    async def _group_tools(self, groups: dict[str, list[str]]) -> None:
        pending = []
        for key, group in tuple(self._groups.items()):
            if key not in groups or group.members[0] is not self._widgets[key]:
                for row in group.members:
                    if row.parent is self.container:
                        row.display = True
                        row.materialize()
                        for child in row.children:
                            child.display = True
                if group.is_attached:
                    pending.append(group.remove())
                del self._groups[key]
        for key, ids in groups.items():
            members = tuple(self._widgets[i] for i in ids)
            label = f"● {len(members)} tool calls"
            group = self._groups.get(key)
            added = members
            if group is None:
                group = self._groups[key] = ToolGroup(label, members)
                pending.append(members[0].mount(group, before=0))
            elif group.members == members:
                continue
            else:
                previous = set(group.members)
                added = tuple(row for row in members if row not in previous)
                for row in previous.difference(members):
                    if row.parent is self.container:
                        row.materialize()
                        row.display = True
                group.members = members
                group.label = label
                group.show("")
            if not group.expanded and any(b.expanded for row in added for b in row.query(ClampedBlock)):
                group.toggle()
            else:
                group.reveal(group.expanded)
        if pending:
            await asyncio.gather(*pending)

    def _display_reader(self):
        if self.body_reader is not None:
            identity = self._identity
            # Each mounted entry or source update gets a new token. Reopening
            # unchanged details can reuse the first range without pinning widgets.
            source = object()

            async def read(entry_id, field, offset, *, limit=None):
                cacheable = offset == 0 and (
                    field in {"reasoning", "args", "result"} or field.startswith("argument:")
                )
                key = source, entry_id, field, limit
                if cacheable and key in self._first_pages:
                    self._first_pages.move_to_end(key)
                    return self._first_pages[key]
                async with self._body_reads:
                    options = {} if limit is None else {"limit": limit}
                    page = await self.body_reader(*identity, entry_id, field, offset, **options)
                if (
                    cacheable and identity == self._identity and page.offset == 0
                    and 0 < len(page.content) <= 4096
                    and (page.next_offset or page.total) == len(page.content)
                ):
                    self._first_pages[key] = page
                    if len(self._first_pages) > 8:
                        self._first_pages.popitem(last=False)
                return page

            return read
        return None

    def _before_body_layout(self) -> None:
        if self.reader_at_end:
            self.container.follow_tail_after_refresh()
        else:
            self.container.preserve_reader_position()
        self.container.load_visible_archive_after_refresh()

    async def _sync_thinking_activity(self, thinking: bool | None) -> bool:
        """Mount the controller's transient activity after the timeline tail."""
        if thinking is None:
            return False
        if thinking:
            if (
                self._thinking_activity is not None
                and self._thinking_activity.parent is not None
            ):
                return False
            self._thinking_activity = ThinkingActivity()
            await self.container.mount(self._thinking_activity)
            return True
        if self._thinking_activity is None:
            return False
        activity = self._thinking_activity
        self._thinking_activity = None
        if activity.parent is None:
            return False
        await activity.remove()
        return True

    def _reuse_transition_widgets(self, state: SessionState | HistoryWindow, plan: ViewPlan) -> ViewPlan:
        """Keep mounted rows when a batch gives live entries their record IDs."""
        adopted = {}
        for entry_id in plan.mount:
            if entry_id in self._widgets:
                continue
            entry = state.timeline.get(entry_id)
            if isinstance(entry, AssistantEntry):
                previous_id = entry.stream_id
            elif isinstance(entry, ToolEntry):
                previous_id = entry.call_id
            else:
                continue
            if previous_id not in self._widgets or previous_id in state.timeline:
                continue
            previous = self._rendered.get(previous_id)
            if isinstance(entry, ToolEntry) and not isinstance(previous, ToolEntry):
                continue
            self._widgets[entry_id] = self._widgets.pop(previous_id)
            if previous is not None:
                self._rendered[entry_id] = self._rendered.pop(previous_id)
            adopted[previous_id] = entry_id
        if not adopted:
            return plan
        self._mounted = tuple(adopted.get(entry_id, entry_id) for entry_id in self._mounted)
        return plan_entries(plan.mounted, self._mounted)

    async def _refresh_changed(
        self, plan: ViewPlan, prepared: dict[str, tuple[Entry, Text | Markdown | None]],
    ) -> bool:
        """Update entries in place, but only the ones whose value actually moved.

        A streamed answer grows every frame; an entry that has not changed is not
        re-rendered at all, which is what keeps a long transcript from being
        re-parsed for no reason.
        """
        changed = False
        for entry_id in plan.mounted:
            if entry_id not in prepared:
                continue
            entry, body = prepared[entry_id]
            if self._rendered.get(entry_id) is entry:
                continue
            widget = self._widgets.get(entry_id)
            if widget is None:
                continue
            applied = await update_entry_widget(
                widget,
                entry,
                body_renderable=body,
                expanded_block_lines=self.expanded_block_lines,
                assistant_label=self.assistant_label,
                live_reasoning=self.live_reasoning,
                previous=self._rendered.get(entry_id),
                body_reader=self._display_reader(),
                before_body_layout=self._before_body_layout,
            )
            if not applied:
                # The widget has not composed yet; leave it un-recorded so the
                # next render retries instead of losing the update.
                continue
            self._rendered[entry_id] = entry
            changed = True
        return changed

    # --- paging -------------------------------------------------------

    async def page_older(self, state: SessionState | HistoryWindow) -> bool:
        return await self._page(state, newer=False)

    async def page_newer(self, state: SessionState | HistoryWindow) -> bool:
        return await self._page(state, newer=True)

    async def _page(self, state: SessionState | HistoryWindow, *, newer: bool) -> bool:
        async with self._lock:
            if self._anchor is not None and self._anchor not in state.timeline:
                return False
            window = self._window(state.timeline)
            if not window.ids or (newer and self._anchor is None):
                return False
            # Keep most rows mounted on large windows. Half a screen per
            # transition limits the amount of widget work on a single frame.
            size = min(self.limit, self.container.screen.size.height or self.limit)
            anchor = state.timeline.page_anchor(window, size=size, newer=newer)
            if not newer and anchor is None:
                return False
            self._anchor = anchor
            await self._render_locked(state, page_newer=newer)
        return True

    def reveal_loaded_older(self, state: SessionState | HistoryWindow, boundary_id: str) -> None:
        """Move into a prepended page when it still fits the mounted window.

        The server's default history page is smaller than the transcript DOM
        window.  In that case prepending does not create an older window for
        :meth:`page_older` to select, but the PageUp action must still expose
        the rows that arrived above the reader.
        """
        ids = state.timeline.ids()
        try:
            boundary = ids.index(boundary_id)
        except ValueError:
            return
        if boundary == 0:
            return
        for identity in ids[boundary:]:
            target = self._widgets.get(identity)
            if isinstance(target, EntryWidget) and target.display:
                self.container.cancel_tail_follow()
                self.container.position_reader(target, 0)
                break

    async def go_to_tail(self, state: SessionState | HistoryWindow) -> None:
        self._anchor = None
        self.container.reset_wheel()
        self.container.resume_live_body()
        async with self._lock:
            await self._render_locked(state)
        # This is a command, not an incidental render.  Its contract is to put
        # the reader at the live tail even when the mounted window was already
        # the newest one and only a surrounding layout change moved the
        # viewport.
        self.container.clear_reader_anchor()
        self.container.app.call_after_refresh(
            self.container.scroll_to_tail
        )

__all__ = ["TranscriptScroll", "TranscriptView"]
