"""Foldable blocks in the transcript.

The transcript is a conversation, not a log viewer. A tool result, a reasoning
trace or a long answer shows a summary and short preview when collapsed.
Bounded transcript blocks keep their headings above the scrolling body.

What a block shows is a pure function of the text, so it is tested without a
terminal; the widget only mounts what that function returns.
"""

from __future__ import annotations

from dataclasses import dataclass

from XBotv2.core.api.tokens import estimate_text_tokens

from rich.cells import cell_len
from rich.text import Text
from typing import ClassVar

from textual import on
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import VerticalScroll
from textual.events import Click, MouseDown, MouseScrollDown, MouseScrollUp
from textual.geometry import Size
from textual.message import Message
from textual.scrollbar import ScrollDown, ScrollTo, ScrollUp
from textual.widget import Widget
from textual.widgets import Static
from XBotv2.tui.impl.config import DEFAULT_EXPANDED_BLOCK_LINES as BLOCK_MAX_LINES
from XBotv2.tui.impl.view.display import clip_cells, terminal_body, terminal_label

#: How many lines a collapsed block previews.
BLOCK_PREVIEW_LINES = 2

BLOCK_CSS = """
ClampedBlock {
    height: auto;
    width: 1fr;
}
ClampedBlock:focus {
    border-left: thick $accent;
}
ClampedBlock > .block-head {
    height: 1;
    text-wrap: nowrap;
    text-overflow: ellipsis;
    width: 1fr;
    color: $text-muted;
}
ClampedBlock > .block-body {
    height: auto;
    width: 1fr;
}
"""


@dataclass(frozen=True)
class BlockPlan:
    """What to render for one block right now."""

    head: str
    body: str
    lines: int
    collapsible: bool
    streaming: bool = False


def count_lines(text: str) -> int:
    """Visible lines in ``text``; a trailing newline is not another line."""
    if not text:
        return 0
    return len(text.rstrip("\n").splitlines())


def plan_block(
    text: str,
    *,
    label: str,
    expanded: bool | None = None,
    streaming: bool = False,
    always_collapsible: bool = False,
    max_lines: int = BLOCK_MAX_LINES,
    preview_lines: int = BLOCK_PREVIEW_LINES,
    inline_label: bool = False,
    collapsed_preview: str | None = None,
) -> BlockPlan:
    """Decide the summary row and the body for one piece of content.

    Content that fits is shown whole and gets no summary row at all -- a header
    saying "3 lines" would be noise. Content that does not fit is collapsed
    unless the reader expanded it. By default a streaming body follows its end;
    passing ``expanded=False`` lets the reader fold it while it is arriving.
    """
    text = terminal_body(text)
    label = terminal_label(label)
    lines = count_lines(text)
    show_all = streaming if expanded is None else expanded
    if lines <= max_lines and not always_collapsible:
        body = terminal_body(collapsed_preview) if collapsed_preview is not None and not show_all else text
        return BlockPlan(head="", body=body, lines=lines, collapsible=False)
    if show_all:
        return BlockPlan(
            head=_head(
                label, lines, tokens=estimate_text_tokens(text), expanded=True, streaming=streaming,
                inline_label=inline_label,
            ),
            body=text,
            lines=lines,
            collapsible=True,
            streaming=streaming,
        )
    preview = (
        terminal_body(collapsed_preview) if collapsed_preview is not None
        else "\n".join(text.rstrip("\n").split("\n", preview_lines)[:preview_lines])
    )
    return BlockPlan(
        head=_head(
            label, lines, tokens=estimate_text_tokens(text), expanded=False, streaming=streaming,
            inline_label=inline_label,
        ),
        body=preview,
        lines=lines,
        collapsible=True,
        streaming=streaming,
    )


def _head(
    label: str,
    lines: int,
    *,
    tokens: int,
    expanded: bool,
    streaming: bool,
    inline_label: bool,
) -> str:
    """Mark the disclosure state and keep the summary on one line."""
    marker = "▾" if expanded else "▸"
    if inline_label and not streaming:
        return f"{label}  {marker}"
    prefix = f"{marker} {label}"
    count = f"{lines} {'line' if lines == 1 else 'lines'}"
    count += f" · ≈{tokens:,} tokens"
    if streaming:
        return f"{prefix} · {count} streaming"
    return f"{prefix} · {count}"


class ClampedBlock(VerticalScroll):
    """A foldable block with a bounded collapsed preview."""

    DEFAULT_CSS = BLOCK_CSS
    can_focus = True
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("enter", "toggle", "Expand or collapse", show=False),
        Binding("space", "toggle", "Expand or collapse", show=False),
    ]

    class Reading(Message):
        def __init__(self, block: ClampedBlock) -> None:
            super().__init__()
            self.block = block

    def __init__(
        self,
        text: str,
        *,
        label: str,
        renderable: Text | object | None = None,
        expanded: bool = False,
        streaming: bool = False,
        auto_expand_streaming: bool = True,
        collapse_after_streaming: bool = False,
        always_show_label: bool = False,
        always_collapsible: bool = False,
        max_lines: int = BLOCK_MAX_LINES,
        limit_expanded: bool = False,
        marker_style: str = "",
        preview_lines: int = BLOCK_PREVIEW_LINES,
        inline_label: bool = False,
        collapsed_preview: str | None = None,
        inline_summary: str | None = None,
        expanded_label: str | None = None,
        **kwargs,
    ) -> None:
        super().__init__(**kwargs)
        self.label = label
        self.always_show_label = always_show_label
        self.always_collapsible = always_collapsible
        self.auto_expand_streaming = auto_expand_streaming
        self.collapse_after_streaming = collapse_after_streaming
        self._text = text
        self.max_lines = max_lines
        self.limit_expanded = limit_expanded
        self._viewport_lines = max_lines
        self.marker_style = marker_style
        self.preview_lines = preview_lines
        self.inline_label = inline_label
        self.collapsed_preview = collapsed_preview
        self.inline_summary = inline_summary
        self.expanded_label = expanded_label
        self._row_width = 0
        self._expanded = expanded or (streaming and auto_expand_streaming)
        self._manual_expanded: bool | None = True if expanded else None
        self._plan = plan_block(
            text,
            label=label,
            expanded=self._expanded,
            streaming=streaming,
            always_collapsible=always_collapsible,
            max_lines=max_lines,
            preview_lines=preview_lines,
            inline_label=inline_label,
            collapsed_preview=collapsed_preview,
        )
        self._renderable = renderable
        self.head_widget: Static | None = None
        self.body_widget: Static | None = None
        self._apply_height()

    # --- what this block is -------------------------------------------
    @property
    def expanded(self) -> bool:
        return self._expanded

    @property
    def collapsible(self) -> bool:
        return self._plan.collapsible

    @property
    def lines(self) -> int:
        return self._plan.lines

    @property
    def plan(self) -> BlockPlan:
        return self._plan

    @property
    def shown_text(self) -> str:
        """The body text on screen right now: the preview, or the whole thing."""
        return _plain(self.body_widget)

    @property
    def head_text(self) -> str:
        return _plain(self.head_widget)

    def compose(self) -> ComposeResult:
        head = self._head_text()
        if head:
            self.head_widget = Static(self._render_head(head), classes="block-head")
            yield self.head_widget
        if self._plan.body:
            self.body_widget = Static(self._body_content(), classes="block-body")
            yield self.body_widget
        self._style_parts()

    def _body_content(self):
        if self._renderable is not None and (self._expanded or not self._plan.collapsible):
            return self._renderable
        return Text(self._plan.body)

    # --- changing it ---------------------------------------------------
    def on_mount(self) -> None:
        if self.limit_expanded:
            for ancestor in self.ancestors:
                if isinstance(ancestor, VerticalScroll):
                    self.fit_height(ancestor.scrollable_content_region.height)
                    break

    def fit_height(self, viewport_lines: int) -> None:
        if not self.limit_expanded or viewport_lines <= 0:
            return
        margin = self.parent.styles.margin.bottom if isinstance(self.parent, Widget) else 0
        self._viewport_lines = min(self.max_lines, max(1, viewport_lines - margin))
        self._apply_height()

    def action_toggle(self) -> None:
        self.toggle()

    def toggle(self) -> None:
        if not self._plan.collapsible:
            return
        self.anchor(False)
        self._expanded = not self._expanded
        self._manual_expanded = self._expanded
        self._replan(streaming=self._plan.streaming)
        self._apply()

    def show(
        self,
        text: str,
        *,
        renderable: Text | object | None = None,
        streaming: bool = False,
        marker_style: str | None = None,
    ) -> None:
        """Re-apply content: the same block, updated in place."""
        previous_plan = self._plan
        previous_renderable = self._renderable
        previous_marker = self.marker_style
        was_streaming = self._plan.streaming
        following = (
            self.limit_expanded and streaming and self.max_scroll_y > 0 and self.is_vertical_scroll_end
        )
        self._text = text
        self._renderable = renderable
        if marker_style is not None:
            self.marker_style = marker_style
        if streaming and self._manual_expanded is None:
            self._expanded = self.auto_expand_streaming
        elif (
            was_streaming
            and not streaming
            and self.collapse_after_streaming
            and self._manual_expanded is None
        ):
            self._expanded = False
        self._replan(streaming=streaming)
        if self._plan == previous_plan and renderable == previous_renderable and self.marker_style == previous_marker:
            return
        if not streaming or not self.expanded:
            self.anchor(False)
        self._apply()
        if following and self.expanded:
            self.anchor()
            self.call_after_refresh(self.anchor, False)

    def watch_virtual_size(self, previous: Size, current: Size) -> None:
        if (
            self.limit_expanded and self.expanded and self._plan.streaming
            and previous.height <= self.container_size.height and current.height > previous.height
        ):
            self.call_after_refresh(self._scroll_new_stream_to_end)

    def _scroll_new_stream_to_end(self) -> None:
        if self.expanded and self._plan.streaming and self._manual_expanded is None and self.max_scroll_y:
            self.scroll_end(animate=False, immediate=True)

    def focus_on_click(self) -> bool:
        return False

    def on_click(self, event: Click) -> None:
        if self.head_widget is not None and event.widget is self.head_widget:
            event.stop()
            self.toggle()
            if self.limit_expanded and self.expanded:
                self.call_after_refresh(self.scroll_visible, animate=False, immediate=True)

    def _keep_open_for_reader(self) -> None:
        if self.collapse_after_streaming and self._plan.streaming and self._expanded:
            self._manual_expanded = True
            self.anchor(False)
        if self.limit_expanded and self.expanded:
            self.post_message(self.Reading(self))

    def on_mouse_down(self, event: MouseDown) -> None:
        if self.body_widget is not None and self.body_widget.region.contains(event.screen_x, event.screen_y):
            self._keep_open_for_reader()

    @on(MouseScrollDown)
    @on(MouseScrollUp)
    @on(ScrollDown)
    @on(ScrollUp)
    @on(ScrollTo)
    def _pin_while_scrolling(
        self, event: MouseScrollUp | MouseScrollDown | ScrollUp | ScrollDown | ScrollTo,
    ) -> None:
        if isinstance(event, (MouseScrollUp, MouseScrollDown)) and (event.ctrl or event.shift):
            return
        if isinstance(event, ScrollTo):
            if event.y is None:
                return
            target = min(max(0, event.y), self.max_scroll_y)
            if target == self.scroll_y:
                return
            older = target < self.scroll_y
        else:
            older = isinstance(event, (MouseScrollUp, ScrollUp))
        if self._can_scroll_body(older):
            self._keep_open_for_reader()

    def _can_scroll_body(self, older: bool) -> bool:
        return self.scroll_y > 0 if older else not self.is_vertical_scroll_end

    def page_body(self, *, older: bool) -> bool:
        """Move a focused disclosure's reader by one page."""
        if not self.limit_expanded or not self.expanded or not self._can_scroll_body(older):
            return False
        distance = self.scrollable_content_region.height
        if self.head_widget is not None:
            distance -= self.head_widget.region.height
        if distance <= 0:
            return False
        self._keep_open_for_reader()
        self.scroll_relative(y=-distance if older else distance, animate=False, immediate=True)
        return True

    def on_resize(self) -> None:
        if not self.inline_label or self._row_width == self.content_size.width:
            return
        self._row_width = self.content_size.width
        self._replan(streaming=self._plan.streaming)
        self._apply()

    def _replan(self, *, streaming: bool = False) -> None:
        label = self.expanded_label if self._expanded and self.expanded_label else self.label
        preview = self.collapsed_preview
        if self.inline_label and self._row_width:
            width = self._row_width
            if self.inline_summary and not self._expanded and cell_len(self.inline_summary) <= width:
                self._plan = BlockPlan(self.inline_summary, "", 1, False)
                return
            label = clip_cells(label, max(1, width - 3))
            if preview:
                preview = clip_cells(preview, width)
        self._plan = plan_block(
            self._text,
            label=label,
            expanded=self._expanded,
            streaming=streaming,
            always_collapsible=self.always_collapsible,
            max_lines=self.max_lines,
            preview_lines=self.preview_lines,
            inline_label=self.inline_label,
            collapsed_preview=preview,
        )

    def _apply(self) -> None:
        head = self._head_text()
        head_text = self._render_head(head)
        if head:
            if self.head_widget is None:
                self.head_widget = Static(head_text, classes="block-head")
                self.mount(self.head_widget, before=0)
            else:
                if self.head_widget.content != head_text:
                    self.head_widget.update(head_text)
        elif self.head_widget is not None:
            head = self.head_widget
            self.head_widget = None
            head.remove()
        if self._plan.body:
            content = self._body_content()
            if self.body_widget is None:
                self.body_widget = Static(content, classes="block-body")
                self.mount(self.body_widget)
            else:
                if self.body_widget.content != content:
                    self.body_widget.update(content)
                self.body_widget.display = True
        elif self.body_widget is not None and self.body_widget.display:
            self.body_widget.update(Text())
            self.body_widget.display = False
        self._style_parts()
        self._apply_height()

    def _style_parts(self) -> None:
        # Re-matching the stylesheet for every descendant on each toggle
        # dominates bulk disclosure. Only the heading and body change here.
        if self.limit_expanded:
            self.styles.min_height = 1 if self.expanded else None
            if self.head_widget is not None:
                self.head_widget.styles.dock = "top" if self.expanded else None
        if self.body_widget is not None and self.body_widget.display:
            styles = self.body_widget.styles
            styles.padding = (0, 0, 0, 2) if self.expanded else None
            if self.has_class("reasoning"):
                styles.max_height = 2 if self.collapsible and not self.expanded else None
            if self.has_class("tool-call"):
                styles.text_style = "none" if self.expanded else "dim"

    def _apply_height(self) -> None:
        self.styles.max_height = self._viewport_lines if self.limit_expanded or not self._expanded else None

    def _render_head(self, head: str) -> Text:
        text = Text(head, no_wrap=True, overflow="ellipsis")
        if self.marker_style and head.startswith("● "):
            text.stylize(self.marker_style, 0, 1)
        return text

    def _head_text(self) -> str:
        return self._plan.head or (self.label if self.always_show_label else "")


def _plain(widget: Static | None) -> str:
    if widget is None:
        return ""
    return str(widget.content)


__all__ = [
    "BLOCK_CSS",
    "BLOCK_MAX_LINES",
    "BLOCK_PREVIEW_LINES",
    "BlockPlan",
    "ClampedBlock",
    "count_lines",
    "plan_block",
]


class LazyBodyBlock(ClampedBlock):
    """Keep one page of an archived field while its block is open."""

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("enter", "toggle", "Expand or collapse", show=False),
        Binding("space", "toggle", "Expand or collapse", show=False),
        Binding("alt+left", "previous_body_page", "Previous body page", show=False),
        Binding("alt+right", "next_body_page", "Next body page", show=False),
    ]

    def __init__(self, preview, *, length, reader, unit="", render_page=None, **kwargs):
        super().__init__(preview, always_collapsible=True, **kwargs)
        self.render_page = render_page
        self.preview = preview
        self.length = length
        self.unit = unit
        self.reader = reader
        self._load_generation = 0
        self._offset = 0
        self._page_span = 0
        self._next_offset = None
        self._loading = False
        self._preview_pending = False

    def on_mount(self) -> None:
        if self.expanded:
            self._load(0)

    def toggle(self, *, defer_read: bool = False) -> None:
        super().toggle()
        self._load_generation += 1
        self._preview_pending = self.expanded
        if self.expanded:
            if not defer_read:
                self.load_preview()
        else:
            self._offset = self._page_span = 0
            self._next_offset = None
            self._loading = False
            self.show(self.preview)

    @property
    def preview_pending(self) -> bool:
        return self._preview_pending

    def load_preview(self) -> None:
        if self._preview_pending:
            self._preview_pending = False
            if not self.preview and self.length:
                self.show("Loading…")
            self._load(0)

    def update_source(self, preview, *, length, reader, unit, marker_style):
        """Keep the open page visible while a tool's result becomes available."""
        self.preview, self.length, self.reader, self.unit = preview, length, reader, unit
        keep_current = self.expanded and not self._preview_pending
        self.show(self._text if keep_current else preview, marker_style=marker_style)
        if keep_current:
            self._load(self._offset, reset_scroll=False)

    def _load(self, offset, *, reset_scroll=True):
        self._load_generation += 1
        generation = self._load_generation
        self._loading = True
        self.run_worker(self._read(offset, generation, reset_scroll), exclusive=True, group="body-page")

    async def _read(self, offset, generation, reset_scroll):
        try:
            page = await self.reader(offset)
            if page.offset != offset or (page.next_offset is not None and page.next_offset <= offset):
                raise ValueError("Body reader returned an invalid page boundary")
        except Exception as exc:  # noqa: BLE001 — show the failure at the block
            if generation == self._load_generation and self.is_mounted and self.expanded:
                self._loading = False
                self.show(f"Could not load body: {exc}")
            return
        if generation != self._load_generation or not self.is_mounted or not self.expanded:
            return
        self._loading = False
        self._offset = offset
        self._next_offset = page.next_offset
        if offset == 0:
            self._page_span = page.next_offset or 0
        self.show(page.content, renderable=self.render_page(page.content) if self.render_page else None)
        if reset_scroll:
            self.scroll_home(animate=False, immediate=True)
        if self.head_widget is not None:
            header = self._render_head(self._head_text())
            if self.head_widget.content != header:
                self.head_widget.update(header)

    def action_next_body_page(self) -> bool:
        if self.expanded and not self._loading and self._next_offset is not None:
            self._load(self._next_offset)
            return True
        return False

    def action_previous_body_page(self) -> bool:
        if self.expanded and not self._loading and self._offset and self._page_span:
            self._load(max(0, self._offset - self._page_span))
            return True
        return False

    def on_mouse_scroll_down(self, event: MouseScrollDown) -> None:
        if self.is_vertical_scroll_end and self.action_next_body_page():
            event.stop()
            event.prevent_default()

    def on_mouse_scroll_up(self, event: MouseScrollUp) -> None:
        if self.scroll_y == 0 and self.action_previous_body_page():
            event.stop()
            event.prevent_default()

    def _head_text(self):
        text = super()._head_text()
        if self.expanded and self._page_span:
            if not self.unit:
                return f"{text} · page {self._offset // self._page_span + 1}"
            end = self._next_offset if self._next_offset is not None else self.length
            return f"{text} · {self._offset + 1}–{end}/{self.length} {self.unit}"
        if self.unit:
            return f"{text} · {self.length} {self.unit}"
        if self.length > len(self.preview) and not self.inline_label:
            return f"{text} · preview"
        return text

    def on_unmount(self):
        self._load_generation += 1
        self._text = self.preview
        self._renderable = None
