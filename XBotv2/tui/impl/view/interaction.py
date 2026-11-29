"""Focused text input for an open-ended typed interaction request."""

from __future__ import annotations

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import VerticalScroll
from textual.widgets import Input, Static
from XBotv2.tui.impl.view.display import terminal_body, terminal_label
from XBotv2.tui.impl.view.panel import Panel, panel_heading


INTERACTION_INPUT_CSS = """
InteractionInputPanel {
    width: 100%;
    height: auto;
    max-height: 100%;
}
InteractionInputPanel > #interaction-input-card {
    width: 100%;
    max-height: 100%;
    height: auto;
    padding: 0 1;
}
InteractionInputPanel #interaction-input-question {
    height: auto;
    color: $text-muted;
}
InteractionInputPanel #interaction-input-source,
InteractionInputPanel #interaction-input-hint {
    height: 1;
    color: $text-muted;
}
InteractionInputPanel #interaction-input-hint {
    margin-top: 1;
}
InteractionInputPanel Input {
    height: 1;
    border: none;
    padding: 0;
}
"""


class InteractionInputPanel(Panel[str]):
    """Collect one non-empty answer without turning it into a chat message."""

    DEFAULT_CSS = INTERACTION_INPUT_CSS

    def __init__(self, question: str, *, source: str = "") -> None:
        super().__init__()
        self.question = question
        self.source = source

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="interaction-input-card"):
            yield panel_heading("Question", title_id="interaction-input-title")
            yield Static(Text(terminal_body(self.question)), id="interaction-input-question")
            if self.source:
                yield Static(Text(f"Requested by {terminal_label(self.source)}"), id="interaction-input-source")
            yield Input(placeholder="Type an answer", id="interaction-input")
            yield Static("Enter submit · Esc dismiss", id="interaction-input-hint")

    def on_mount(self) -> None:
        self.query_one("#interaction-input", Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        answer = event.value.strip()
        if answer:
            self._finish(answer)


__all__ = ["INTERACTION_INPUT_CSS", "InteractionInputPanel"]
