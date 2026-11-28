"""Update keyed rows in place when a panel receives a new snapshot."""

from collections.abc import Iterable

from rich.text import Text
from textual.containers import VerticalScroll
from textual.widgets import Static


class KeyedRows(VerticalScroll):
    row_class: str

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._widgets: dict[str, Static] = {}
        self.order: tuple[str, ...] = ()

    @property
    def rows(self) -> int:
        return len(self._widgets)

    def row_widget(self, identity: str) -> Static | None:
        return self._widgets.get(identity)

    def row_text(self, identity: str) -> str:
        widget = self.row_widget(identity)
        return str(widget.content) if widget is not None else ""

    def update_rows(self, rows: Iterable[tuple[str, str]]) -> None:
        content = dict(rows)
        for identity in self._widgets.keys() - content.keys():
            self._widgets.pop(identity).remove()
        for identity, text in content.items():
            widget = self._widgets.get(identity)
            if widget is None:
                widget = Static(Text(text), classes=self.row_class)
                self._widgets[identity] = widget
                self.mount(widget)
            elif str(widget.content) != text:
                widget.update(Text(text))
        order = tuple(content)
        if order != self.order:
            self.order = order
            for index, identity in enumerate(order):
                widget = self._widgets[identity]
                if self.children[index] is not widget:
                    self.move_child(widget, before=index)
