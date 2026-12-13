"""Shared frame, heading and dismissal for terminal panels."""

from __future__ import annotations

from collections.abc import Callable
from typing import ClassVar, Generic, TypeVar

from textual.binding import BindingType

from textual import on
from textual.containers import Horizontal
from textual.widget import Widget
from textual.widgets import Button, Static

from XBotv2.tui.impl.view.display import terminal_label


Result = TypeVar("Result")


class Panel(Widget, Generic[Result]):
    DEFAULT_CSS = """
    Panel { width: 100%; height: auto; max-height: 100%; }
    .panel-heading { height: 1; }
    .panel-title { width: 1fr; text-style: bold; }
    .panel-close { height: 1; width: auto; text-style: dim; border: none !important; }
    """
    BINDINGS: ClassVar[list[BindingType]] = [("escape", "cancel", "Close")]

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.on_result: Callable[[Result | None], None] | None = None
        self.trap_focus()

    @on(Button.Pressed, ".panel-close")
    def _close_clicked(self, event: Button.Pressed) -> None:
        event.stop()
        self.request_close()

    def request_close(self) -> None:
        self.action_cancel()

    def action_cancel(self) -> None:
        self._finish(None)

    def _finish(self, value: Result | None) -> None:
        if self.on_result is not None:
            self.on_result(value)


def panel_heading(
    title: str, *, title_id: str | None = None, close_id: str | None = None,
    close: bool = True, close_label: str = "Close",
) -> Horizontal:
    label = Static(terminal_label(title), id=title_id, classes="panel-title", markup=False)
    if not close:
        return Horizontal(label, classes="panel-heading")
    button = Button(close_label, id=close_id, classes="panel-close", compact=True)
    button.can_focus = False
    return Horizontal(label, button, classes="panel-heading")
