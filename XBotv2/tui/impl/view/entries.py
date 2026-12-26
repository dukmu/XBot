"""Timeline entries become widgets, and update in place.

Two rules, both about not doing work that hides a bug:

* the *formatting* is pure -- header and body text are functions of the entry, so
  they are tested without a terminal;
* an entry's widget is created from that entry and later updated with that same
  entry. Nothing else may write into it, which is what stops a streamed answer
  from landing in a different message's widget.

Whether an update is needed is the caller's decision: it holds the entry it last
rendered for each id and compares. That keeps this module free of "did anything
change?" guessing.
"""

from __future__ import annotations

import asyncio
from difflib import unified_diff
import json
import re
from collections.abc import Awaitable, Callable, Mapping
from functools import partial
from typing import Any

import yaml
from pydantic import JsonValue
from rich.cells import cell_len
from rich.console import Console, ConsoleOptions, RenderResult
from rich.markdown import Markdown
from rich.segment import Segment
from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.css.query import NoMatches
from textual.geometry import Size
from textual.selection import Selection
from textual.strip import Strip
from textual.widget import Widget
from textual.widgets import Button, Static

from XBotv2.session.api.records import DisplayBody, DisplayBodyPage
from XBotv2.tui.impl.view.blocks import (
    BLOCK_MAX_LINES,
    BLOCK_PREVIEW_LINES,
    ClampedBlock,
    LazyBodyBlock,
)
from XBotv2.tui.impl.view.display import diff_style, terminal_body, terminal_label
from XBotv2.tui.impl.timeline import (
    OPEN_TOOL_STATUSES,
    AssistantEntry,
    Delivery,
    Entry,
    ErrorEntry,
    NoticeEntry,
    ToolEntry,
    UserEntry,
)

ENTRY_CSS = """
EntryWidget {
    height: auto;
    width: 1fr;
    margin-bottom: 0;
}
EntryWidget.user, EntryWidget.assistant-reply {
    margin-bottom: 1;
}
EntryWidget.notice, EntryWidget.error {
    margin: 1 0;
}
EntryWidget > .meta {
    height: auto;
    text-style: bold;
}
EntryWidget > .attachments {
    height: auto;
    color: $text-muted;
}
EntryWidget > .turn-footer { height: auto; }
EntryWidget.report {
    border-left: solid ansi_bright_black;
    padding-left: 1;
}
EntryWidget.report > .report-summary { height: auto; }
EntryWidget.report > .report-section-first { margin-top: 1; }
EntryWidget > .body, EntryWidget > .reasoning {
    height: auto;
    width: 1fr;
}
EntryWidget.error > .body, EntryWidget.notice > .body {
    padding-left: 2;
}
EntryWidget.notice > ClampedBlock.body { padding-left: 0; }
EntryWidget > .attachments { padding-left: 2; }
EntryWidget ClampedBlock:focus {
    border-left: none;
    text-style: bold;
}
EntryWidget > .reasoning {
    color: ansi_default;
}
EntryWidget > .tool-call > .block-head { color: ansi_default; }
"""


def block_choice(argument: str, *, current: bool) -> bool | None:
    """The new value for one block, or ``None`` when the argument is not one.

    ``None`` is what lets the caller say "usage" instead of guessing, so a typo
    cannot silently flip a display setting.
    """
    value = argument.strip().lower()
    if value in {"", "toggle"}:
        return not current
    if value == "on":
        return True
    if value == "off":
        return False
    return None


class EntryWidget(Vertical):
    """One timeline entry.

    The styles matter: without an explicit ``height: auto`` the container's
    default fills the viewport, so a transcript of several entries cannot
    scroll and every scroll assertion becomes meaningless.
    """

    DEFAULT_CSS = ENTRY_CSS
    deferred_tool: Callable[[], list[Widget]] | None = None

    deferred_heading = ""

    def render(self):
        if self.deferred_tool and not self.children:
            return Text(self.deferred_heading, no_wrap=True, overflow="ellipsis")
        return super().render()

    def materialize(self):
        if self.deferred_tool is not None:
            build, self.deferred_tool = self.deferred_tool, None
            self.deferred_heading = ""
            return self.mount(*build())
        return None


class TranscriptBody(Static):
    """Rich Markdown selection follows displayed rows and terminal cells."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._preparing: tuple[_TranscriptMarkdown, int] | None = None

    def update(self, content="", *, layout: bool = True) -> None:
        previous = self.content
        if layout and isinstance(previous, _TranscriptMarkdown) and isinstance(content, _TranscriptMarkdown):
            width = self.content_size.width
            if previous.has_width(width) and content.has_width(width):
                layout = len(previous.lines_at(width)) != len(content.lines_at(width))
        super().update(content, layout=layout)

    def _markdown_lines(self, width: int) -> tuple[Strip, ...]:
        content = self.content
        assert isinstance(content, _TranscriptMarkdown)
        lines = content.lines_at(width)
        if not content.has_width(width) and self._preparing != (content, width):
            self._preparing = (content, width)
            self.run_worker(
                partial(self._prepare_width, content, width),
                group="markdown-width",
                exclusive=True,
            )
        return lines

    async def _prepare_width(self, content: _TranscriptMarkdown, width: int) -> None:
        console = self.app.console
        options = self.app.console_options.update(width=width, highlight=False)
        await asyncio.to_thread(content.prepare_lines, console, options)
        if self._preparing == (content, width):
            self._preparing = None
        if self.content is content:
            self.clear_cached_dimensions()
            self.refresh(layout=True)

    def get_content_height(self, container: Size, viewport: Size, width: int) -> int:
        if isinstance(self.content, _TranscriptMarkdown):
            return len(self._markdown_lines(max(1, width)))
        return super().get_content_height(container, viewport, width)

    def render_line(self, y: int) -> Strip:
        if not isinstance(self.content, _TranscriptMarkdown):
            return super().render_line(y)
        width = self.content_size.width
        lines = self._markdown_lines(max(1, width))
        style = self.visual_style.rich_style
        line = lines[y] if 0 <= y < len(lines) else Strip.blank(width)
        line = line.apply_style(style).adjust_cell_length(width, style).apply_offsets(0, y)
        selection = self.text_selection
        if selection is not None and (span := selection.get_span(y)) is not None:
            start, end = span
            text = line.text
            start = cell_len(text[:start])
            end = width if end == -1 else cell_len(text[:end])
            before, selected, after = line.crop(0, start), line.crop(start, end), line.crop(end)
            selected = Strip(Segment.apply_style(
                selected, post_style=self.screen.get_component_rich_style("screen--selection"),
            ))
            line = Strip.join((before, selected, after))
        return line

    def get_selection(self, selection: Selection) -> tuple[str, str] | None:
        if not isinstance(self.content, Markdown):
            return super().get_selection(selection)
        first = 0 if selection.start is None else selection.start.y
        last = self.size.height - 1 if selection.end is None else selection.end.y
        lines = []
        for y in range(max(0, first), min(self.size.height - 1, last) + 1):
            span = selection.get_span(y)
            if span is not None:
                start, end = span
                line = self.render_line(y)
                lines.append(line.text[start:None if end == -1 else end].rstrip())
        return "\n".join(lines), "\n"


class ArchivedMessageBody(Vertical):
    """Render a bounded page of archived chat using the normal transcript body."""

    PAGE_SIZE = 8192
    DEFAULT_CSS = """
    ArchivedMessageBody { height: auto; }
    ArchivedMessageBody > TranscriptBody { height: auto; }
    ArchivedMessageBody > Horizontal { height: 1; padding-left: 2; }
    ArchivedMessageBody Button {
        height: 1;
        min-width: 0;
        margin-right: 2;
        padding: 0;
        border: none;
        background: ansi_default;
        color: ansi_cyan;
    }
    ArchivedMessageBody Button:focus { text-style: underline; }
    ArchivedMessageBody .archive-error { height: auto; padding-left: 2; color: ansi_yellow; }
    """

    def __init__(
        self,
        entry: AssistantEntry | UserEntry,
        renderable: Text | Markdown,
        read: Callable[[int, int], Awaitable[DisplayBodyPage]],
        before_layout: Callable[[], None] | None,
    ) -> None:
        super().__init__(classes="body")
        self._entry = entry
        self._read = read
        self._before_layout = before_layout
        self._text = TranscriptBody(renderable)
        self._error = Static("", classes="archive-error", markup=False)
        self._previous = Button("← Previous", classes="archive-previous", compact=True)
        self._next = Button("Continue →", classes="archive-continue", compact=True)
        self._actions = Horizontal(self._previous, self._next)
        self._error.display = self._actions.display = False
        self._offset = 0
        self._next_offset: int | None = None
        self._retry_offset: int | None = None
        self._started = False

    def compose(self) -> ComposeResult:
        yield self._text
        yield self._error
        yield self._actions

    @property
    def preview_pending(self) -> bool:
        return not self._started

    def load_preview(self) -> None:
        if not self._started:
            self._started = True
            self._load(0, initial=True)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        offset = (
            max(0, self._offset - self.PAGE_SIZE)
            if event.button is self._previous
            else self._retry_offset if self._retry_offset is not None else self._next_offset
        )
        if offset is not None:
            self._load(offset)

    def _load(self, offset: int, *, initial: bool = False) -> None:
        self._previous.disabled = self._next.disabled = True
        self.run_worker(self._load_page(offset, initial=initial), exclusive=True)

    async def _load_page(self, offset: int, *, initial: bool) -> None:
        try:
            page = await self._read(offset, self.PAGE_SIZE)
            end = offset + len(page.content)
            if (
                page.offset != offset
                or not 0 < len(page.content) <= self.PAGE_SIZE
                or end > page.total
                or page.next_offset != (end if end < page.total else None)
            ):
                raise ValueError("Invalid message page")
            renderable = await prepare_entry_body(self._entry, self, body=page.content)
        except Exception as exc:  # noqa: BLE001 — keep the preview readable and offer retry
            if initial and self._before_layout is not None:
                self._before_layout()
            self._error.update(f"Could not load message · {terminal_label(str(exc))}")
            self._retry_offset = offset
        else:
            if initial and self._before_layout is not None:
                self._before_layout()
            self._text.update(renderable)
            self._offset = offset
            self._next_offset = page.next_offset
            self._retry_offset = None
            if not initial:
                self.call_after_refresh(self._text.scroll_visible, animate=False, top=True)
        self._error.display = self._retry_offset is not None
        self._previous.display = self._offset > 0
        self._next.display = self._retry_offset is not None or self._next_offset is not None
        self._next.label = "Retry" if self._error.display else "Continue →"
        self._actions.display = self._previous.display or self._next.display
        self._previous.disabled = self._next.disabled = False


_DELIVERY_NOTES: dict[Delivery, str] = {
    Delivery.PENDING: "sending…",
    Delivery.ACCEPTED: "",
    Delivery.FAILED: "not delivered",
}


#: Notices the user explicitly asked for: reference output, not chatter.
_REQUESTED_REPORTS = frozenset({"help", "status", "jobs", "client", "provider"})
_INTERACTIONS = frozenset({"interaction:permission", "interaction:user_input"})


_MARKDOWN_INLINE_MARKERS: tuple[str, ...] = ("```", "##", "**")
_MARKDOWN_INLINE = re.compile(r"`[^`\n]+`|\*[^*\n]+\*|_[^_\n]+_|\[[^\]\n]+\]\([^)]+\)")
_MARKDOWN_LINE_PREFIXES: tuple[str, ...] = ("# ", "- ", "* ", "> ", "|")
_ORDERED_ITEM = re.compile(r"^\d+[.)] ")


def entry_header(entry: Entry, *, assistant_label: str = "Assistant") -> str:
    """The one-line summary above an entry's body."""
    if isinstance(entry, UserEntry):
        note = _DELIVERY_NOTES[entry.delivery]
        return f"You  ({note})" if note else "You"
    if isinstance(entry, AssistantEntry):
        return f"{assistant_label}  replying…" if entry.streaming else assistant_label
    if isinstance(entry, ToolEntry):
        return _tool_call_label(entry)
    if isinstance(entry, NoticeEntry):
        if entry.body_field == "summary":
            return entry.text
        if entry.notice_kind == "status" and not _inline_notice(entry):
            return "/status"
        if entry.notice_kind in _INTERACTIONS:
            return entry.text
        if entry.notice_kind in {"completion_notice", "turn_summary", "permission_review"}:
            return entry.text
        if entry.level in {"warning", "error", "debug"}:
            if entry.level == "debug":
                return f"debug({entry.source or entry.notice_kind})"
            return (entry.source or entry.notice_kind).replace("_", " ").capitalize()
        if entry.notice_kind == "client_message":
            return entry.source or "Notice"
        return entry.notice_kind
    if isinstance(entry, ErrorEntry):
        return f"{entry.source.replace('_', ' ').capitalize()} error"
    raise TypeError(f"Unsupported entry: {entry!r}")


def entry_body(entry: Entry) -> str:
    """The entry's body text, with structured payloads rendered readably."""
    if isinstance(entry, AssistantEntry):
        if entry.body_ref and entry.body_ref.length > len(entry.content):
            return entry.content
        return entry.content if entry.content.strip() else ""
    if isinstance(entry, UserEntry):
        return entry.content
    if isinstance(entry, ToolEntry):
        parts: list[str] = []
        if entry.args:
            parts.append(f"args: {format_payload(entry.args)}")
        if entry.result not in ("", None):
            parts.append(f"result: {format_payload(entry.result)}")
        return "\n".join(parts)
    if isinstance(entry, NoticeEntry):
        if _folded_notice(entry) or entry.notice_kind == "permission_review":
            return entry.detail
        if entry.notice_kind in _INTERACTIONS or _inline_notice(entry):
            return ""
        return f"{entry.text}\n{entry.detail}".strip() if entry.detail else entry.text
    if isinstance(entry, ErrorEntry):
        return entry.message
    raise TypeError(f"Unsupported entry: {entry!r}")


def _inline_notice(entry: NoticeEntry) -> bool:
    return entry.body_ref is None and not entry.detail and "\n" not in entry.text


def _folded_notice(entry: NoticeEntry) -> bool:
    return entry.notice_kind == "context" or entry.body_field == "summary" or (
        entry.notice_kind == "goal" and entry.level == "info" and bool(entry.detail)
    )


def block_label(entry: Entry) -> str:
    """What the summary row of this entry's block calls the content."""
    if isinstance(entry, ToolEntry):
        return "Output"
    if isinstance(entry, NoticeEntry):
        return entry.text if _folded_notice(entry) else entry.notice_kind
    return "output"


def clamped(entry: Entry) -> bool:
    """Whether this entry's content may be folded away.

    Two kinds never are. An error, because I4 says a failure has to be visible
    and a folded message would hide the one thing the reader needs. And the help
    listing, because it is reference output the user explicitly asked for: a
    catalogue that says "… 12 more lines" is a command that does not work.
    """
    if isinstance(entry, (AssistantEntry, UserEntry, ErrorEntry)):
        return False
    if isinstance(entry, NoticeEntry) and (entry.notice_kind in _REQUESTED_REPORTS or entry.notice_kind == "permission_review"):
        return False
    return True


def entry_classes(entry: Entry) -> str:
    if isinstance(entry, NoticeEntry) and entry.notice_kind == "status" and not _inline_notice(entry):
        return "entry notice report"
    return f"entry {entry.kind.value}"


class _TranscriptMarkdown(Markdown):
    """Reuse Rich's output when Textual measures and paints the same document."""

    def __init__(self, markup: str, previous: _TranscriptMarkdown | None = None) -> None:
        # Reference definitions can change the meaning of earlier blocks. Let
        # the full parser handle documents that can contain them.
        prefix = []
        offset = 0
        if previous is not None and markup.startswith(previous.markup) and "[" not in markup:
            offset, count = previous._stable_prefix
            prefix = previous.parsed[:count]
        tail = markup[offset:]
        super().__init__(tail, code_theme="ansi_dark")
        self._stable_prefix = offset, len(prefix)
        # Leave the final top-level block mutable. At a blank-line boundary the
        # previous blocks can be carried into the next parse without reparsing.
        for index in range(len(self.parsed) - 1, -1, -1):
            token = self.parsed[index]
            if token.level == 0 and token.nesting >= 0 and token.map is not None:
                line = token.map[0]
                if line:
                    lines = tail.splitlines(keepends=True)
                    if not lines[line - 1].strip():
                        self._stable_prefix = offset + sum(map(len, lines[:line])), len(prefix) + index
                break
        self.parsed[:0] = prefix
        self.markup = markup
        self._render_cache: list[tuple[Console, ConsoleOptions, tuple[Segment, ...]]] = []
        self._line_cache: tuple[tuple[int, tuple[Strip, ...]], ...] = ()

    def prepare_lines(
        self, console: Console, options: ConsoleOptions, previous: _TranscriptMarkdown | None = None,
    ) -> None:
        width = max(1, options.max_width - 2)
        prior = previous.lines_at(options.max_width) if previous and previous.has_width(options.max_width) else ()
        rows = []
        for index, line in enumerate(Segment.split_and_crop_lines(
                console.render(self, options.update_width(width)), width, pad=False, include_new_lines=False,
        )):
            row = Strip([Segment("● " if index == 0 else "  "), *line])
            rows.append(prior[index] if index < len(prior) and row == prior[index] else row)
        # Publish complete immutable rows; the UI never reads a partially built
        # result. Two widths cover the scrollbar transition without keeping an
        # unbounded collection of resize results.
        self._line_cache = (*self._line_cache[-1:], (options.max_width, tuple(rows)))

    def has_width(self, width: int) -> bool:
        return any(cached_width == width for cached_width, _ in self._line_cache)

    def lines_at(self, width: int) -> tuple[Strip, ...]:
        assert self._line_cache, "Markdown must be prepared before mounting"
        return min(self._line_cache, key=lambda item: abs(item[0] - width))[1]

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        # Markdown renders the whole document without a height limit. Textual
        # supplies its measured document height when painting, so normalize that
        # otherwise irrelevant difference between measurement and painting.
        options = options.update(height=None)
        options.max_height = console.options.max_height
        for cached_console, cached_options, segments in self._render_cache:
            if cached_console is console and cached_options == options:
                yield from segments
                return
        segments = tuple(super().__rich_console__(console, options))
        self._render_cache.append((console, options, segments))
        if len(self._render_cache) > 2:
            self._render_cache.pop(0)
        yield from segments


def _plain_entry_body(entry: Entry, body: str) -> Text:
    if isinstance(entry, UserEntry):
        note = _DELIVERY_NOTES[entry.delivery]
        body = _marked_text("❯", body, note=note)
    elif isinstance(entry, AssistantEntry):
        body = _marked_text("●", body)
    return Text(body)


def _marked_text(marker: str, body: str, *, note: str = "") -> str:
    """Render a conversation turn as content, not as a labelled log record."""
    lines = body.splitlines() or [""]
    first = f"{marker} {lines[0]}"
    if note:
        first = f"{first}  ({note})"
    return "\n".join((first, *(f"  {line}" for line in lines[1:])))


class _PayloadDumper(yaml.SafeDumper):
    def represent_data(self, data: object) -> yaml.Node:
        if isinstance(data, str):
            data = terminal_body(data)
            if "\n" in data:
                return self.represent_scalar("tag:yaml.org,2002:str", data, style="|")
        return super().represent_data(data)


def format_payload(value: JsonValue) -> str:
    """Render a structured payload readably, without decoding it twice."""
    if value is None:
        return ""
    if isinstance(value, str):
        return terminal_body(value)
    if isinstance(value, (dict, list)):
        # Presentation only: literal blocks expose multiline values without
        # confusing real newlines with a user's literal backslash-n.
        return yaml.dump(value, Dumper=_PayloadDumper, allow_unicode=True, sort_keys=True)
    return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2)


def _attachment_text(entry: Entry) -> tuple[str, str]:
    if not isinstance(entry, (UserEntry, NoticeEntry, ToolEntry)):
        return "", ""
    labels = [f"[image: {terminal_label(name)}]" for name in entry.media_labels] if isinstance(entry, UserEntry) else []
    identities = []
    seen = set()
    for ref in (*entry.media, *entry.artifacts):
        if ref.id in seen:
            continue
        seen.add(ref.id)
        if isinstance(entry, ToolEntry) and ref in entry.artifacts and ref.media_type.lower().startswith("text/"):
            continue
        name = terminal_label(ref.name or ref.id)
        labels.append(f"[{name} · {terminal_label(ref.media_type)}]")
        identities.append(f"{name}  {terminal_label(ref.id)}" if ref.name else name)
    return "\n".join(labels), "\n".join(identities)


def _attachments(entry: Entry) -> Static | None:
    label, identities = _attachment_text(entry)
    if not label:
        return None
    return _attachment_widget(label, identities)


def _attachment_widget(label: str, identities: str) -> Static:
    widget = Static(Text(label), classes="attachments")
    widget.tooltip = Text(identities) if identities else None
    return widget


def _tool_children(entry, expanded_block_lines, body_reader):
    return [
        _tool_block(entry, body_reader=body_reader, expanded_block_lines=expanded_block_lines),
        *_tool_artifact_blocks(entry, expanded_block_lines, body_reader),
    ]


def entry_widget(
    entry: Entry,
    *,
    body_renderable: Text | Markdown | None,
    expanded_block_lines: int = BLOCK_MAX_LINES,
    assistant_label: str = "Assistant",
    live_reasoning: bool = True,
    body_reader=None,
    before_body_layout: Callable[[], None] | None = None,
    defer_tool: bool = False,
) -> EntryWidget:
    """Build the widget for one entry.

    Reasoning and tool details are clamped blocks. The assistant's answer is the
    conversation itself, so it remains ordinary transcript content regardless
    of length; folding it would make the final response look like diagnostics.
    """
    children: list[Widget] = []
    if isinstance(entry, NoticeEntry) and entry.notice_kind == "status" and not _inline_notice(entry):
        summary = Text()
        for line in entry.text.splitlines():
            if summary:
                summary.append("\n")
            summary.append(line[:13], style="dim")
            summary.append(line[13:])
        children.append(Static(summary, classes="report-summary"))
        children.extend(
            ClampedBlock(body, label=label, always_collapsible=True, preview_lines=0,
                         classes="report-section-first" if index == 0 else "",
                         max_lines=expanded_block_lines, limit_expanded=True)
            for index, (label, body) in enumerate(entry.sections)
        )
    elif isinstance(entry, ToolEntry):
        if defer_tool and not (entry.media or entry.artifacts or entry.turn_footer):
            row = EntryWidget(name=entry.id, classes=entry_classes(entry))
            row.styles.min_height = 1
            row.deferred_heading = _tool_call_label(entry)
            row.deferred_tool = partial(_tool_children, entry, expanded_block_lines, body_reader)
            return row
        children.extend(_tool_children(entry, expanded_block_lines, body_reader))
    elif isinstance(entry, NoticeEntry) and _folded_notice(entry):
        children.append(_body_block(
            entry, entry.detail, renderable=body_renderable,
            max_lines=expanded_block_lines, body_reader=body_reader,
        ))
    else:
        if not isinstance(entry, (UserEntry, AssistantEntry)):
            children.append(Static(_header(entry, assistant_label), classes="meta"))
        if isinstance(entry, AssistantEntry) and _has_reasoning(entry, body_reader):
            children.append(_reasoning_block(entry, live_reasoning, expanded_block_lines, body_reader))
        if body := entry_body(entry):
            children.append(_body_block(
                entry, body, renderable=body_renderable, max_lines=expanded_block_lines,
                body_reader=body_reader, before_body_layout=before_body_layout,
            ))
    if attachments := _attachments(entry):
        children.append(attachments)
    if entry.turn_footer:
        children.append(Static(_turn_summary(entry.turn_footer), classes="turn-footer"))
    widget = EntryWidget(*children, name=entry.id, classes=entry_classes(entry))
    if isinstance(entry, AssistantEntry):
        widget.set_class(bool(entry_body(entry) or entry.turn_footer), "assistant-reply")
        widget.display = bool(children)
    return widget


async def prepare_entry_body(
    entry: Entry, viewport: Widget,
    *, body: str | None = None, mounted: EntryWidget | None = None,
) -> Text | Markdown | None:
    if isinstance(entry, ToolEntry):
        return None
    if body is None:
        body = entry_body(entry)
    if not body:
        return None
    body = terminal_body(body)
    if isinstance(entry, (UserEntry, AssistantEntry)):
        body = body.rstrip()
    if not isinstance(entry, AssistantEntry) or not looks_like_markdown(body):
        return _plain_entry_body(entry, body)
    console = viewport.app.console
    options = viewport.app.console_options.update(
        width=max(1, viewport.scrollable_content_region.width), highlight=False,
    )
    widget = _child(mounted, ".body") if mounted is not None and entry.streaming else None
    previous = widget.content if isinstance(widget, TranscriptBody) else None

    def prepare() -> Markdown:
        prior = previous if isinstance(previous, _TranscriptMarkdown) else None
        renderable = _TranscriptMarkdown(body, prior)
        renderable.prepare_lines(console, options, prior)
        return renderable

    return await asyncio.to_thread(prepare)


def _body_block(
    entry: Entry, body: str, *, renderable: Text | Markdown | None, max_lines: int,
    body_reader=None, before_body_layout: Callable[[], None] | None = None,
) -> Widget:
    body_ref = entry.body_ref if isinstance(entry, (UserEntry, AssistantEntry, NoticeEntry)) else None
    if body_reader is not None and body_ref and body_ref.length > len(body):
        if isinstance(entry, (UserEntry, AssistantEntry)):
            assert renderable is not None
            return ArchivedMessageBody(
                entry, renderable,
                lambda offset, limit: body_reader(entry.id, "content", offset, limit=limit),
                before_body_layout,
            )
        assert isinstance(entry, NoticeEntry)
        return LazyBodyBlock(
            body_ref.preview, length=body_ref.length,
            reader=lambda offset: body_reader(entry.id, entry.body_field, offset),
            label=block_label(entry), classes="body", max_lines=max_lines, limit_expanded=True, preview_lines=0,
        )
    if isinstance(entry, NoticeEntry) and _folded_notice(entry):
        return ClampedBlock(
            body, label=block_label(entry), classes="body",
            always_collapsible=True, preview_lines=0, max_lines=max_lines, limit_expanded=True,
        )
    if not clamped(entry):
        assert renderable is not None
        return TranscriptBody(renderable, classes="body")
    preview_lines = 0 if isinstance(entry, ToolEntry) else BLOCK_PREVIEW_LINES
    return ClampedBlock(
        body,
        label=block_label(entry),
        renderable=renderable,
        classes="body",
        always_collapsible=isinstance(entry, ToolEntry),
        streaming=isinstance(entry, AssistantEntry) and entry.streaming,
        preview_lines=preview_lines,
        max_lines=max_lines, limit_expanded=True,
    )


async def update_entry_widget(
    widget: EntryWidget,
    entry: Entry,
    *,
    body_renderable: Text | Markdown | None,
    expanded_block_lines: int = BLOCK_MAX_LINES,
    assistant_label: str = "Assistant",
    live_reasoning: bool = True,
    previous: Entry | None = None,
    body_reader=None,
    before_body_layout: Callable[[], None] | None = None,
) -> bool:
    """Refresh a widget in place from its own entry.

    Returns False when the widget has not composed its children yet, which
    happens when an entry changes in the same frame it was mounted. The caller
    must then *not* record the entry as rendered: the update would otherwise be
    lost, and a stale header (say "sending…") would stay on screen forever.
    """
    if not widget.is_mounted:
        return False
    footer = _child(widget, ".turn-footer") if entry.turn_footer or (previous and previous.turn_footer) else None
    attachment_text, artifact_ids = _attachment_text(entry)
    attachments = _child(widget, ".attachments")
    if attachment_text and attachments is None:
        await widget.mount(_attachment_widget(attachment_text, artifact_ids), before=footer)
    elif attachment_text and attachments is not None:
        attachments.update(Text(attachment_text))
        attachments.tooltip = Text(artifact_ids) if artifact_ids else None
    elif attachments is not None:
        await attachments.remove()
    if previous is None or entry.turn_footer != previous.turn_footer:
        if entry.turn_footer:
            summary = _turn_summary(entry.turn_footer)
            if footer is None:
                footer = Static(summary, classes="turn-footer")
                await widget.mount(footer)
            else:
                footer.update(summary)
        elif footer is not None:
            await footer.remove()
    if isinstance(entry, ToolEntry):
        widget.deferred_tool = None
        await _sync_tool_block(widget, entry, expanded_block_lines=expanded_block_lines, body_reader=body_reader)
        if not isinstance(previous, ToolEntry) or previous.artifacts != entry.artifacts:
            artifacts = widget.query(".tool-artifact")
            await artifacts.remove()
            blocks = _tool_artifact_blocks(entry, expanded_block_lines, body_reader)
            if blocks:
                await widget.mount(*blocks, before=_child(widget, ".attachments") or _child(widget, ".turn-footer"))
        return True
    meta = _child(widget, ".meta")
    if meta is not None:
        header = _header(entry, assistant_label)
        if meta.content != header:
            meta.update(header)
    if isinstance(entry, AssistantEntry) and (
        not isinstance(previous, AssistantEntry)
        or entry.streaming != previous.streaming
        or entry.reasoning != previous.reasoning
        or entry.reasoning_ref != previous.reasoning_ref
    ):
        await _sync_reasoning(widget, entry, live_reasoning, expanded_block_lines, body_reader)
    if entry_body_changed(entry, previous):
        await _sync_body(
            widget, entry,
            renderable=body_renderable, max_lines=expanded_block_lines,
            body_reader=body_reader, before_body_layout=before_body_layout,
        )
    if isinstance(entry, AssistantEntry):
        reply = bool(entry_body(entry) or entry.turn_footer)
        widget.set_class(reply, "assistant-reply")
        widget.display = reply or _has_reasoning(entry, body_reader)
    return True


def entry_body_changed(entry: Entry, previous: Entry | None) -> bool:
    return (
        not isinstance(entry, AssistantEntry)
        or not isinstance(previous, AssistantEntry)
        or entry.body_ref != previous.body_ref
        or entry_body(previous) != entry_body(entry)
    )


def _reasoning_source(entry: AssistantEntry, body_reader) -> DisplayBody | None:
    ref = entry.reasoning_ref
    return ref if body_reader is not None and ref and ref.length > len(entry.reasoning) else None


def _has_reasoning(entry: AssistantEntry, body_reader) -> bool:
    return bool(entry.reasoning.strip()) or _reasoning_source(entry, body_reader) is not None


def _reasoning_block(
    entry: AssistantEntry, live_reasoning: bool, max_lines: int, body_reader, *, expanded: bool = False,
) -> ClampedBlock:
    if ref := _reasoning_source(entry, body_reader):
        return LazyBodyBlock(
            entry.reasoning.strip(), length=ref.length,
            reader=lambda offset: body_reader(entry.id, "reasoning", offset),
            label="Think", classes="reasoning", always_show_label=True, preview_lines=0,
            max_lines=max_lines, limit_expanded=True, expanded=expanded,
        )
    return ClampedBlock(
        entry.reasoning.strip(),
        label="Think",
        classes="reasoning",
        always_show_label=True,
        always_collapsible=True,
        collapse_after_streaming=True,
        expanded=expanded,
        streaming=entry.streaming,
        auto_expand_streaming=live_reasoning,
        preview_lines=0,
        max_lines=max_lines, limit_expanded=True,
    )


async def _sync_reasoning(
    widget: EntryWidget, entry: AssistantEntry, live_reasoning: bool, max_lines: int, body_reader,
) -> None:
    existing = _child(widget, ".reasoning")
    if not _has_reasoning(entry, body_reader):
        if existing is not None:
            await existing.remove()
        return
    ref = _reasoning_source(entry, body_reader)
    if isinstance(existing, LazyBodyBlock) and ref is not None:
        existing.update_source(
            entry.reasoning.strip(), length=ref.length,
            reader=lambda offset: body_reader(entry.id, "reasoning", offset),
            unit=existing.unit, marker_style=existing.marker_style,
        )
        return
    if isinstance(existing, ClampedBlock) and not isinstance(existing, LazyBodyBlock) and ref is None:
        existing.auto_expand_streaming = live_reasoning
        existing.preview_lines = 0
        existing.show(entry.reasoning.strip(), streaming=entry.streaming)
        return
    expanded = False
    if isinstance(existing, ClampedBlock):
        existing.show(entry.reasoning.strip(), streaming=entry.streaming)
        expanded = existing.expanded
        await existing.remove()
    await widget.mount(
        _reasoning_block(entry, live_reasoning, max_lines, body_reader, expanded=expanded), before=0,
    )


async def _sync_body(
    widget: EntryWidget,
    entry: Entry,
    *,
    renderable: Text | Markdown | None,
    max_lines: int,
    body_reader=None,
    before_body_layout: Callable[[], None] | None = None,
) -> None:
    """Bring the body in line with the entry, updating the block in place.

    A streamed answer grows every frame, so this must never rebuild the block:
    the reader would lose their place in it (and the scroll position inside a
    clamped block) on every delta.
    """
    existing = _child(widget, ".body")
    body = entry_body(entry)
    if not body:
        if existing is not None:
            await existing.remove()
        return
    wants_clamped = clamped(entry)
    if isinstance(existing, ClampedBlock) and wants_clamped:
        existing.show(body, renderable=renderable)
        return
    body_ref = entry.body_ref if isinstance(entry, (UserEntry, AssistantEntry, NoticeEntry)) else None
    if isinstance(existing, Static) and not wants_clamped and (
        body_reader is None or not body_ref or body_ref.length <= len(body)
    ):
        assert renderable is not None
        existing.update(renderable)
        return
    if existing is not None:
        await existing.remove()
    attachments = _child(widget, ".attachments")
    await widget.mount(
        _body_block(
            entry, body, renderable=renderable, max_lines=max_lines,
            body_reader=body_reader, before_body_layout=before_body_layout,
        ),
        before=attachments or _child(widget, ".turn-footer"),
    )


def looks_like_markdown(text: str) -> bool:
    """Cheap structural test; plain prose is rendered as plain text.

    The point is not to be a Markdown parser: it is to avoid turning an ordinary
    sentence into a reflowed document.
    """
    if any(marker in text for marker in _MARKDOWN_INLINE_MARKERS) or _MARKDOWN_INLINE.search(text):
        return True
    for line in text.splitlines():
        stripped = line.lstrip()
        if stripped.startswith(_MARKDOWN_LINE_PREFIXES) or _ORDERED_ITEM.match(stripped):
            return True
    return False


def _turn_summary(text: str) -> Text:
    return Text(f"─ {terminal_label(text)}", style="dim not bold")


def _header(entry: Entry, assistant_label: str) -> Text:
    label = entry_header(entry, assistant_label=assistant_label)
    if isinstance(entry, NoticeEntry) and entry.notice_kind == "turn_summary":
        return _turn_summary(entry.text)
    if isinstance(entry, NoticeEntry) and entry.notice_kind == "completion_notice":
        return Text(f"• {terminal_label(entry.text)}", style="dim not bold")
    if isinstance(entry, ErrorEntry):
        return Text(f"× {terminal_label(label)}", style="red")
    if isinstance(entry, NoticeEntry):
        if entry.notice_kind in _INTERACTIONS:
            return Text(terminal_label(label), style="dim not bold")
        markers = {"warning": ("!", "yellow"), "error": ("×", "red"), "debug": ("·", "dim")}
        marker, style = markers.get(entry.level, ("•", "dim not bold"))
        if _inline_notice(entry) and entry.text and label != entry.text:
            label = f"{entry.source} · {entry.text}" if entry.source else entry.text
        return Text(f"{marker} {terminal_label(label)}", style=style)
    return Text(terminal_label(label))


_TOOL_SUBJECTS = {
    "ask_user": ("ask_user", "ask_user", "ask_user", ("question",)),
    "read": ("Reading", "Read", "Read", ("path", "url")),
    "edit": ("Editing", "Edited", "Edit", ("path",)),
    "web_search": ("Searching", "Searched", "Search", ("query",)),
    "web_fetch": ("Fetching", "Fetched", "Fetch", ("url",)),
    "subagent": ("Agent", "Agent", "Agent", ("action", "agent", "thread_id")),
    "interact": ("Agent", "Agent", "Agent", ("action", "thread_id")),
}


def _shell_verb(entry: ToolEntry) -> str:
    if entry.status in OPEN_TOOL_STATUSES:
        return "Running" if entry.status == "running" else "Preparing"
    return "Started" if entry.name == "start_shell" and entry.status == "success" else "Ran"


def _tool_call_label(entry: ToolEntry) -> str:
    command = entry.args.get("command") or _archived_command(entry)
    if entry.name in {"shell", "start_shell"} and isinstance(command, str) and command.strip():
        first, separator, _ = command.lstrip().partition("\n")
        preview = terminal_label(first).strip() + (" …" if separator else "")
        return f"● {_shell_verb(entry)} {preview}"
    if spec := _TOOL_SUBJECTS.get(entry.name):
        running, done, action, fields = spec
        args = _tool_args(entry)
        subject = " · ".join(terminal_label(args[key]) for key in fields if isinstance(args.get(key), str) and args[key])
        if subject:
            verb = running if entry.status in OPEN_TOOL_STATUSES else done if entry.status == "success" else action
            return f"● {verb} {subject}"
    call = terminal_label(entry.name)
    arguments = _tool_arguments(_tool_args(entry))
    if arguments:
        call = f"{call}({arguments})"
    elif entry.args_ref is not None and entry.args_ref.length > 2:
        call = f"{call}(…)"
    elif entry.status in OPEN_TOOL_STATUSES:
        call = f"{call}(*)"
    return f"● {call}"


def _archived_command(entry: ToolEntry) -> str:
    if ref := entry.text_args.get("command"):
        return ref.preview
    if entry.name not in {"shell", "start_shell"} or entry.args_ref is None:
        return ""
    preview = entry.args_ref.preview
    matched = re.search(r'"command"\s*:\s*"((?:[^"\\]|\\.)*)', preview)
    if matched is None:
        return ""
    try:
        return json.loads(f'"{matched[1]}"')
    except ValueError:
        return matched[1]


def _tool_outcome_label(entry: ToolEntry, result: str, presentation: tuple[str, str] | None) -> str:
    if entry.status in OPEN_TOOL_STATUSES:
        return ""
    if entry.name == "edit" and entry.status == "success":
        try:
            edit = json.loads(result)
        except (ValueError, RecursionError):
            edit = None
        if isinstance(edit, dict) and edit.get("changed") is False:
            return "No changes"
        if presentation and (presentation[0] == "Patch" or presentation[0].startswith("Changes · ")):
            lines = presentation[1].splitlines()
            if presentation[0] == "Patch":
                lines = lines[2:]
            added = sum(line.startswith("+") for line in lines)
            removed = sum(line.startswith("-") for line in lines)
            if added or removed:
                return f"+{added} −{removed} lines"
        if isinstance(edit, dict):
            if count := edit.get("replacements"):
                return f"{count} {'replacement' if count == 1 else 'replacements'}"
        return ""
    preview = terminal_label(result.lstrip().partition("\n")[0])
    if entry.status == "success":
        return preview
    return f"{entry.status.title()} · {preview}" if preview else entry.status.title()


def _tool_marker_style(entry: ToolEntry) -> str:
    if entry.status in OPEN_TOOL_STATUSES:
        return "magenta"
    return "bold green" if entry.status == "success" else "bold red"


def _tool_arguments(args: Mapping[str, Any]) -> str:
    """Compose the summary before clipping to the current terminal width."""
    if not args:
        return ""
    summary = ", ".join(f"{key}: {format_payload(value)}" for key, value in args.items())
    summary = " ".join(summary.split())
    return terminal_label(summary)


_BODY_PAGE_SIZE = 4096


def _tool_args(entry: ToolEntry) -> Mapping[str, Any]:
    args = entry.args
    ref = entry.args_ref
    if not args and ref is not None and ref.length == len(ref.preview):
        try:
            decoded = json.loads(ref.preview)
        except (ValueError, RecursionError):
            return {}
        if isinstance(decoded, dict):
            return decoded
    return args


def _tool_input(name: str, args: Mapping[str, Any]) -> tuple[str, str] | None:
    command = args.get("command")
    if name in {"shell", "start_shell"} and isinstance(command, str):
        metadata = [f"{key}: {format_payload(value)}" for key, value in args.items() if key != "command" and value is not None]
        return "Command", command + ("\n\n" + "\n".join(metadata) if metadata else "")
    if name == "edit" and isinstance(args.get("path"), str):
        path = args["path"]
        if isinstance(args.get("patch"), str):
            return "Patch", args["patch"]
        if all(isinstance(args.get(key), str) for key in ("old_text", "new_text")):
            diff = list(unified_diff(
                args["old_text"].splitlines(keepends=True),
                args["new_text"].splitlines(keepends=True),
                lineterm="",
            ))
            return f"Changes · {path}", "\n".join(line.removesuffix("\n") for line in diff[2:] if not line.startswith("@@ "))
        if isinstance(args.get("content"), str):
            return f"Contents · {path}", args["content"]
    if args:
        return "IN", format_payload(args).rstrip()
    return None


def _tool_renderable(text: str, *, diff: bool) -> Text:
    rendered = Text()
    for index, line in enumerate(terminal_body(text).split("\n")):
        if index:
            rendered.append("\n")
        if line in {"Command", "Patch"} or line.startswith(("Changes · ", "Contents · ")):
            style = "bold"
        else:
            style = diff_style(line) if diff else ""
        rendered.append(line, style=style)
    return rendered


def _shell_output_artifact(entry: ToolEntry):
    if entry.name == "shell" and len(entry.artifacts) == 1:
        artifact = entry.artifacts[0]
        if artifact.media_type.lower().startswith("text/"):
            return artifact
    return None


def _tool_artifact_blocks(entry: ToolEntry, max_lines: int, body_reader) -> list[LazyBodyBlock]:
    if body_reader is None:
        return []
    shell_output = _shell_output_artifact(entry)
    return [
        LazyBodyBlock(
            "", length=artifact.size,
            reader=lambda offset, identity=artifact.id: body_reader(entry.id, f"artifact:{identity}", offset),
            label=artifact.name or artifact.id, classes="tool-artifact", always_show_label=True,
            preview_lines=0, inline_label=True, unit="bytes", max_lines=max_lines, limit_expanded=True,
        )
        for artifact in entry.artifacts
        if artifact != shell_output and artifact.media_type.lower().startswith("text/")
    ]


def _tool_result(entry: ToolEntry, raw: str) -> str:
    """Format a whole result once. Shell output is always literal."""
    if entry.name in {"shell", "start_shell"} or not raw.lstrip().startswith(("{", "[")):
        return raw
    try:
        payload = json.loads(raw)
        if entry.name == "edit" and entry.status == "success" and isinstance(payload, dict):
            # Keep actual diagnostics. File details and changes already appear in the diff.
            if payload.get("changed") is False:
                return "No changes"
            payload = {key: value for key, value in payload.items() if key not in {
                "ok", "changed", "created", "mtime", "size_bytes", "line_count",
                "replacements", "sha256", "path", "resolved_path",
            }}
            if not payload:
                return ""
        return format_payload(payload).rstrip()
    except (ValueError, RecursionError):
        return raw


def _tool_block(
    entry: ToolEntry,
    *,
    expanded_block_lines: int,
    body_reader=None,
    existing: Widget | None = None,
) -> ClampedBlock:
    args = (
        entry.live_args
        if entry.live_args is not None
        else entry.args_ref.preview
        if entry.args_ref
        else format_payload(entry.args)
        if entry.args
        else ""
    )
    result = (
        entry.result_ref.preview
        if entry.result_ref
        else format_payload(entry.result)
        if entry.result not in ("", None)
        else ""
    )
    raw_result = result
    shell = entry.name in {"shell", "start_shell"}
    if entry.result_ref is None or entry.result_ref.length == len(result):
        result = _tool_result(entry, result)
    artifact = _shell_output_artifact(entry) if body_reader else None
    sections = []
    inputs = _tool_args(entry)
    presentation = _tool_input(entry.name, inputs)
    title = _tool_call_label(entry)
    expanded_title = title
    if entry.name != "edit" and (inputs or args or entry.text_args):
        expanded_title = f"● {_shell_verb(entry) if shell else entry.name}"
    if presentation is not None:
        label, value = presentation
        heading = f"{label}\n" if label == "Patch" else ""
        sections.extend(((heading, None, len(heading)), (value, None, len(value))))
    elif entry.text_args:
        key, ref = next(iter(entry.text_args.items()))
        heading = "" if key == "command" else f"{key.title()}\n"
        value = entry.live_args if entry.live_args is not None else ref.preview
        sections.extend(((heading, None, len(heading)), (value, f"argument:{key}", ref.length)))
    elif args and args.strip() != "{}":
        sections.append((args, "args", entry.args_ref.length if entry.args_ref else len(args)))
    if result or artifact:
        label = ("\n\nSTDOUT / STDERR\n" if shell else "\n\nOUTPUT\n") if sections else ""
        sections.append((label, None, len(label)))
        if artifact is not None:
            sections.append(("", f"artifact:{artifact.id}", artifact.size))
        else:
            sections.append((result, "result", entry.result_ref.length if entry.result_ref and raw_result == result else len(result)))

    outcome = _tool_outcome_label(entry, raw_result if entry.name == "edit" else result, presentation)
    if entry.name == "edit" and entry.status == "success" and outcome:
        title = f"{title}  ·  {outcome}"
        outcome = ""
    options = dict(
        label=title,
        expanded_label=expanded_title,
        classes="tool-call",
        always_show_label=True,
        collapsed_preview=f"  ⎿ {outcome}" if outcome and entry.status != "success" else "",
        preview_lines=0,
        inline_label=True,
        max_lines=expanded_block_lines,
        limit_expanded=True,
        marker_style=_tool_marker_style(entry),
    )
    total = sum(length for _, _, length in sections)
    if not body_reader or (entry.live_args is None and total <= _BODY_PAGE_SIZE and all(
        length == len(value) for value, _, length in sections
    )):
        text = "".join(value for value, _, _ in sections)
        renderable = None if presentation is None else _tool_renderable(
            text, diff=presentation[0] == "Patch" or presentation[0].startswith("Changes · "),
        )
        # A one-line result can replace the disclosure only if the title
        # already accounts for every input and no hidden body is needed.
        summary = None
        spec = _TOOL_SUBJECTS.get(entry.name)
        visible = ("command",) if shell else spec[3] if spec else inputs
        complete = not entry.live_args and (inputs or not entry.text_args and args.strip() in {"", "{}"})
        single = all("\n" not in format_payload(v).rstrip() for v in inputs.values())
        if complete and single and inputs.keys() <= set(visible) and "\n" not in result.rstrip():
            summary = f"{title}  ·  {outcome}" if outcome else title
        options["inline_summary"] = summary
        if type(existing) is ClampedBlock:
            existing.label = title
            existing.inline_summary = summary
            existing.expanded_label = expanded_title
            existing.always_collapsible = bool(text)
            existing.collapsed_preview = options["collapsed_preview"]
            existing.show(text, renderable=renderable, marker_style=options["marker_style"])
            return existing
        return ClampedBlock(text, renderable=renderable, always_collapsible=bool(text), **options)

    async def read(offset: int) -> DisplayBodyPage:
        end = min(offset + _BODY_PAGE_SIZE, total)
        position = 0
        pieces = []
        for value, field, length in sections:
            start = max(offset - position, 0)
            stop = min(length, end - position)
            position += length
            if start >= stop:
                continue
            if stop <= len(value):
                piece = value[start:stop]
            else:
                page = await body_reader(entry.id, field, start, limit=stop - start)
                if page.offset != start or (page.next_offset or page.total) != stop:
                    raise ValueError("Tool body range is no longer available")
                piece = page.content
            # Decode only complete fields. Keep paging in the original character offsets.
            if field == "args" and start == 0 and stop == length:
                try:
                    decoded = json.loads(piece)
                except (ValueError, RecursionError):
                    decoded = None
                if isinstance(decoded, dict) and (formatted := _tool_input(entry.name, decoded)):
                    heading, piece = formatted
                    if entry.name == "edit":
                        piece = heading + "\n" + piece
            elif field == "result" and start == 0 and stop == length and length > len(value):
                piece = _tool_result(entry, piece)
                if not piece and pieces:
                    pieces.pop()  # Also omit the empty OUTPUT heading.
            pieces.append(piece)
        return DisplayBodyPage(
            content="".join(pieces),
            offset=offset,
            total=total,
            next_offset=end if end < total else None,
        )

    preview = "".join(value[:512] for value, _, _ in sections)
    if isinstance(existing, LazyBodyBlock):
        existing.label = title
        existing.expanded_label = expanded_title
        existing.collapsed_preview = options["collapsed_preview"]
        existing.update_source(preview, length=total, reader=read, unit="", marker_style=options["marker_style"])
        return existing
    return LazyBodyBlock(
        preview, length=total, reader=read,
        render_page=partial(_tool_renderable, diff=entry.name == "edit"), **options,
    )


async def _sync_tool_block(
    widget: EntryWidget,
    entry: ToolEntry,
    *,
    expanded_block_lines: int,
    body_reader=None,
) -> None:
    existing = _child(widget, ".tool-call")
    updated = _tool_block(
        entry,
        expanded_block_lines=expanded_block_lines,
        body_reader=body_reader,
        existing=existing,
    )
    if existing is updated:
        return
    if existing is None:
        await widget.mount(updated, before=0)
    else:
        await widget.mount(updated, before=existing)
        if isinstance(existing, ClampedBlock) and existing.expanded:
            updated.toggle()
        await existing.remove()


def _child(widget: EntryWidget, selector: str) -> Widget | None:
    """A child that may not have composed yet.

    Textual composes children on the next cycle, so an update that races the
    first mount legitimately finds nothing; the caller re-renders afterwards.
    """
    try:
        return widget.query(selector).first()
    except NoMatches:
        return None


__all__ = [
    "ENTRY_CSS",
    "EntryWidget",
    "entry_body",
    "entry_body_changed",
    "entry_classes",
    "entry_header",
    "entry_widget",
    "format_payload",
    "looks_like_markdown",
    "prepare_entry_body",
    "update_entry_widget",
]
