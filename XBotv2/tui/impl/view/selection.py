"""Picking one thing from a list: sessions, threads, or a command.

The list state is pure, so navigation and filtering are tested without a screen.
The screen only renders it and reports the chosen value.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from typing import ClassVar

from rich.cells import cell_len
from rich.text import Text
from textual.app import ComposeResult
from textual.binding import BindingType
from textual.containers import VerticalScroll
from textual.events import Click, Key, MouseScrollDown, MouseScrollUp, Resize
from textual.widget import Widget
from textual.widgets import Input, Static

from XBotv2.tui.impl.view.display import clip_cells, terminal_body, terminal_label
from XBotv2.tui.impl.view.panel import Panel, panel_heading

MAX_ROWS = 12

SELECTION_CSS = """
SelectionPanel {
    width: 100%;
    height: auto;
    max-height: 100%;
}
#selection {
    width: 100%;
    height: auto;
    max-height: 100%;
    padding: 0 1;
}
#selection-description {
    height: auto;
    color: $text-muted;
    margin-bottom: 1;
}
#selection-context {
    height: auto;
    max-height: 45%;
}
#selection-input, #selection-input:focus {
    height: 1;
    margin: 0 0 1 0;
    border: none !important;
    padding: 0 2;
    background: ansi_default;
    color: ansi_default;
}
#selection-list {
    height: auto;
    max-height: 12;
}
.selection-row {
    height: 1;
    width: 1fr;
}
.selection-row.selected {
    color: ansi_default;
    text-style: bold;
}
.selection-row:hover { text-style: underline; }
#selection-metadata {
    height: auto;
    max-height: 2;
    color: $text-muted;
    padding-left: 2;
    margin-top: 1;
}
#selection-empty { height: 1; padding-left: 2; color: $text-muted; }
#selection-hint {
    height: 1;
    color: ansi_default;
    text-style: dim;
    margin-top: 1;
}
#selection > ClampedBlock { margin-bottom: 1; }
"""


@dataclass(frozen=True)
class Option:
    """One choosable thing."""

    value: str
    label: str
    detail: str = ""
    badge: str = ""


@dataclass(frozen=True)
class SelectionModel:
    """Which option is highlighted."""

    options: tuple[Option, ...] = ()
    index: int = 0

    @property
    def current(self) -> Option | None:
        if not self.options:
            return None
        return self.options[self.index]

    @property
    def rows(self) -> tuple[str, ...]:
        return tuple(
            ("▸ " if position == self.index else "  ")
            + (f"{option.label}  {option.detail}" if option.detail else option.label)
            for position, option in enumerate(self.options)
        )

    def move(self, delta: int) -> SelectionModel:
        """Move the highlight, wrapping at either end."""
        if not self.options:
            return self
        return replace(self, index=(self.index + delta) % len(self.options))

    def with_options(self, options: Sequence[Option]) -> SelectionModel:
        """Replace the list, highlighting its best row.

        ``options`` arrives ranked best-first -- the registry puts a name prefix
        above a mere mention -- so a new query highlights the best match, which
        is what a palette is expected to do.

        It used to hold the previous highlight while that value survived
        *anywhere* in the list and otherwise keep its row index. Typing "sta"
        therefore kept ``/help`` highlighted (its description contains an "s"),
        and when it no longer survived the same index clamped onto ``/model``,
        which Enter then chose: a command the user had never looked at.
        """
        replacements = tuple(options)
        if not replacements:
            return SelectionModel(options=(), index=0)
        return SelectionModel(options=replacements, index=0)


class SelectionPanel(Panel[str]):
    """A scrollable list reporting a choice to its owner."""

    can_focus = True

    DEFAULT_CSS = SELECTION_CSS
    BINDINGS: ClassVar[list[BindingType]] = [
        ("pageup", "page_body(-1)", "Page up"),
        ("pagedown", "page_body(1)", "Page down"),
    ]

    def __init__(
        self,
        title: str,
        options: Sequence[Option],
        *,
        search: Callable[[str], Sequence[Option]] | None = None,
        placeholder: str = "",
        description: str = "",
        details: Widget | None = None,
        hint: str = "",
        compact: bool = False,
        cancel_value: str | None = None,
        close_label: str = "Close",
        initial_value: str | None = None,
        show_selected_detail: bool = False,
        option_action: tuple[str, Callable[[str], None]] | None = None,
    ) -> None:
        super().__init__()
        self.title_text = title
        choices = tuple(options)
        initial_index = next(
            (
                index
                for index, option in enumerate(choices)
                if option.value == initial_value
            ),
            0,
        )
        self.model = SelectionModel(options=choices, index=initial_index)
        self.search = search
        self.placeholder = placeholder
        self.description_text = description
        self.details = details
        self.hint_text = hint
        self.compact = compact
        self.cancel_value = cancel_value
        self.close_label = close_label
        self.show_selected_detail = show_selected_detail
        self.option_action = option_action
        self._rows: list[Static] = []
        self._window_start = 0
        self._query = ""

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="selection", classes="compact" if self.compact else ""):
            yield panel_heading(
                self.title_text, title_id="selection-title",
                close=self.cancel_value is None, close_label=self.close_label,
            )
            if self.compact and (self.description_text or self.details is not None):
                with VerticalScroll(id="selection-context", can_focus=False):
                    yield from self._context_widgets()
            else:
                yield from self._context_widgets()
            if self.search is not None:
                yield Input(
                    placeholder=self.placeholder or "type to filter",
                    id="selection-input",
                )
            with VerticalScroll(id="selection-list"):
                for _ in range(min(len(self.model.options), MAX_ROWS)):
                    yield Static("", classes="selection-row")
            if self.search is not None:
                yield Static("No matches", id="selection-empty")
            if self.show_selected_detail:
                yield Static("", id="selection-metadata")
            if self.hint_text:
                yield Static(Text(terminal_label(self.hint_text)), id="selection-hint")

    def _context_widgets(self) -> ComposeResult:
        if self.description_text:
            yield Static(Text(terminal_body(self.description_text)), id="selection-description")
        if self.details is not None:
            yield self.details

    def on_mount(self) -> None:
        self._rows = [node for node in self.query(".selection-row")]
        self._render_options()
        if self.search is not None and self.option_action is None:
            self.query_one("#selection-input", Input).focus()
        else:
            self.focus()

    def on_resize(self, _event: Resize) -> None:
        if self._rows:
            self.call_after_refresh(self._render_options)

    # --- input --------------------------------------------------------

    def on_key(self, event: Key) -> None:
        if event.key == "up":
            event.stop()
            self.model = self.model.move(-1)
            self._render_options()
        elif event.key == "down":
            event.stop()
            self.model = self.model.move(1)
            self._render_options()
        elif event.key == "enter" and self.has_focus:
            event.stop()
            self._choose()
        elif self.option_action is not None and self.has_focus and event.is_printable:
            key, action = self.option_action
            if event.character == key:
                if self.model.current is not None:
                    action(self.model.current.value)
            elif self.search is not None and event.character is not None:
                field = self.query_one("#selection-input", Input)
                field.focus()
                if event.character != "/":
                    field.insert_text_at_cursor(event.character)
            event.stop()

    def on_input_changed(self, event: Input.Changed) -> None:
        if self.search is None:
            return
        if event.value == self._query:
            return
        self._query = event.value
        self.model = self.model.with_options(self.search(event.value))
        self._render_options()

    def on_input_submitted(self, _event: Input.Submitted) -> None:
        if self.search is not None and self.model.current is not None:
            self._choose()

    def on_click(self, event: Click) -> None:
        if event.widget in self._rows:
            position = self._rows.index(event.widget) + self._window_start
            if position < len(self.model.options):
                event.stop()
                self.model = replace(self.model, index=position)
                self._choose()

    def on_mouse_scroll_down(self, event: MouseScrollDown) -> None:
        self._scroll_options(event, 1)

    def on_mouse_scroll_up(self, event: MouseScrollUp) -> None:
        self._scroll_options(event, -1)

    def _scroll_options(self, event: MouseScrollDown | MouseScrollUp, delta: int) -> None:
        if event.widget not in self._rows or not self.model.options:
            return
        event.stop()
        event.prevent_default()
        index = max(0, min(self.model.index + delta, len(self.model.options) - 1))
        self.model = replace(self.model, index=index)
        self._render_options()

    def action_cancel(self) -> None:
        if self.option_action is not None and self.search is not None:
            field = self.query_one("#selection-input", Input)
            if field.has_focus:
                self.focus()
                return
        self._finish(self.cancel_value)

    def action_page_body(self, direction: int) -> None:
        scroll = self.query_one_optional("#selection-context", VerticalScroll)
        if scroll is None or scroll.max_scroll_y == 0:
            scroll = self.query_one("#selection", VerticalScroll)
        scroll.scroll_relative(y=direction * scroll.size.height, animate=False, immediate=True)

    # --- rendering ----------------------------------------------------

    def _choose(self) -> None:
        current = self.model.current
        self._finish(current.value if current is not None else None)

    def _render_options(self) -> None:
        if self.model.index < self._window_start:
            self._window_start = self.model.index
        elif self.model.index >= self._window_start + MAX_ROWS:
            self._window_start = self.model.index - MAX_ROWS + 1
        maximum_start = max(0, len(self.model.options) - MAX_ROWS)
        self._window_start = min(self._window_start, maximum_start)
        visible = self.model.options[
            self._window_start : self._window_start + MAX_ROWS
        ]
        for position, row in enumerate(self._rows):
            if position >= len(visible):
                row.display = False
                continue
            row.display = True
            option = visible[position]
            selected = self._window_start + position == self.model.index
            row.set_class(selected, "selected")
            row.update(self._option_text(option, selected, row.content_size.width))
        if self.search is not None:
            self.query_one("#selection-empty").display = not visible
        if self.show_selected_detail:
            metadata = self.query_one("#selection-metadata", Static)
            detail = self.model.current.detail if self.model.current else ""
            metadata.display = bool(detail)
            metadata.update(Text(terminal_label(detail), overflow="ellipsis"))
        if visible:
            selected = self._rows[self.model.index - self._window_start]
            self.call_after_refresh(selected.scroll_visible, animate=False)

    def _option_text(self, option: Option, selected: bool, width: int) -> Text:
        marker = Text("▸ " if selected else "  ", style="cyan" if selected else "")
        label = terminal_label(option.label)
        detail = terminal_label(option.badge if self.show_selected_detail else option.detail)
        if width:
            budget = max(0, width - 2)
            if self.show_selected_detail and detail:
                budget = max(0, budget - cell_len(detail) - 2)
            label = clip_cells(label, budget)
        marker.append(label)
        if detail:
            if width and not self.show_selected_detail:
                detail = clip_cells(detail, max(0, width - cell_len(marker.plain) - 2))
            if detail:
                marker.append(f"  {detail}", style="dim")
        return marker

    @property
    def rendered_rows(self) -> tuple[str, ...]:
        """The rows currently on screen, for tests and for inspection."""
        return tuple(
            str(row.content)
            for row in self._rows
            if row.display
        )


__all__ = ["MAX_ROWS", "SELECTION_CSS", "Option", "SelectionModel", "SelectionPanel"]
