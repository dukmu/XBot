"""Inline selection, ordering, and preview of footer items."""

from collections.abc import Callable
from typing import get_args

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.events import Resize
from textual.widget import Widget
from textual.widgets import Label, OptionList, Static
from textual.widgets.option_list import Option

from XBotv2.tui.impl.config import StatusLineItem
from XBotv2.tui.impl.view.status_bar import StatusLine, render_status_line


class StatusLineSetup(Widget):
    DEFAULT_CSS = """
    StatusLineSetup { width: 100%; height: auto; max-height: 100%; padding: 0 1; }
    StatusLineSetup > Label { text-style: bold; }
    #status-line-options {
        height: 5;
        max-height: 65%;
        border: none !important;
        padding: 0 1;
        background: ansi_default;
        color: ansi_default;
    }
    StatusLineSetup > Static { height: auto; max-height: 4; }
    #status-line-preview { color: ansi_default; width: 100%; max-height: 2; }
    #status-line-controls { color: $text-muted; }
    """
    BINDINGS = [
        Binding("space", "toggle", "Toggle"),
        Binding("left", "reorder(-1)", "Move earlier", priority=True),
        Binding("right", "reorder(1)", "Move later", priority=True),
        Binding("enter", "save", "Save", priority=True),
        Binding("escape", "cancel", "Cancel", priority=True),
    ]

    def __init__(self, model: StatusLine, selected: tuple[StatusLineItem, ...]) -> None:
        super().__init__(classes="report")
        self.model = model
        self.selected = list(dict.fromkeys(selected))
        self.on_result: Callable[[tuple[StatusLineItem, ...] | None], None] | None = None

    def compose(self) -> ComposeResult:
        yield Label("Status line")
        yield OptionList(*self._options(), id="status-line-options", compact=True)
        yield Static("", id="status-line-preview")
        yield Static(
            "Space toggle · ←/→ reorder\nEnter save · Esc cancel",
            id="status-line-controls",
            markup=False,
        )

    def _options(self) -> list[Option]:
        ordered = self.selected + [
            item for item in get_args(StatusLineItem) if item not in self.selected
        ]
        options = []
        for item in ordered:
            enabled = item in self.selected
            label = item.replace("-", " ").capitalize()
            options.append(
                Option(
                    Text(f"{'✓' if enabled else ' '}  {label}", style="" if enabled else "dim"),
                    id=item,
                )
            )
        return options

    def on_mount(self) -> None:
        options = self.query_one(OptionList)
        options.highlighted = 0
        options.focus()
        self._preview()

    def on_resize(self, event: Resize) -> None:
        self._preview()

    def update_model(self, model: StatusLine) -> None:
        self.model = model
        self._preview()

    def _preview(self) -> None:
        preview = self.query_one("#status-line-preview", Static)
        preview.update(
            render_status_line(
                self.model,
                width=preview.size.width or max(1, self.app.size.width - 2),
                items=tuple(self.selected),
            )
        )

    def _refresh_items(self, item: StatusLineItem) -> None:
        options = self.query_one(OptionList)
        options.clear_options().add_options(self._options())
        options.highlighted = options.get_option_index(item)
        self._preview()

    def _current(self) -> StatusLineItem | None:
        options = self.query_one(OptionList)
        return (
            options.get_option_at_index(options.highlighted).id
            if options.highlighted is not None
            else None
        )

    def _toggle(self, item: StatusLineItem) -> None:
        if item in self.selected:
            self.selected.remove(item)
        else:
            self.selected.append(item)
        self._refresh_items(item)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        if event.option_id:
            self._toggle(event.option_id)

    def action_toggle(self) -> None:
        if item := self._current():
            self._toggle(item)

    def action_reorder(self, direction: int) -> None:
        item = self._current()
        if item not in self.selected:
            return
        index = self.selected.index(item)
        destination = index + direction
        if 0 <= destination < len(self.selected):
            self.selected.insert(destination, self.selected.pop(index))
            self._refresh_items(item)

    def action_save(self) -> None:
        if self.on_result:
            self.on_result(tuple(self.selected))

    def action_cancel(self) -> None:
        if self.on_result:
            self.on_result(None)
