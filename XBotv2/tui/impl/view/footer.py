"""Context-sensitive keyboard hints below the runtime status line."""

from __future__ import annotations

import re

from rich.style import Style
from rich.text import Text
from textual.widgets import Static

from XBotv2.tui.impl.status import Interaction, Interrupt, ServerTurn
from XBotv2.tui.impl.view.composer import ComposerModel

FOOTER_CSS = """
FooterBar {
    height: 1;
    width: 1fr;
    padding: 0 1;
    background: $background;
    color: $text-muted;
}
"""

_SHORTCUT = re.compile(r"(?:Ctrl|Alt)\+[A-Za-z+]+(?:/(?:Ctrl|Alt)\+[A-Za-z+]+)?|(?<!\S)(?:Esc|Enter|/[a-z]+|\?)(?=\s|$)")


def footer_hint_text(model: ComposerModel) -> str:
    """Name the actions available in the current interaction state."""
    facts = model.facts
    if model.viewing_history:
        return "Scroll history · PageUp/PageDown scroll · Ctrl+End live · Ctrl+C copy/quit"
    if model.read_only:
        return "Esc main · Ctrl+T agents · Scroll history · Ctrl+C copy/quit"
    if facts.interaction is not Interaction.NONE:
        return "? shortcuts · Ctrl+C copy/quit · Ctrl+P commands"
    if facts.interrupt is Interrupt.REQUESTED:
        return "Waiting for interrupt · ? shortcuts · Ctrl+C copy/quit"
    if facts.server_turn is ServerTurn.RUNNING or facts.turn_open:
        return (
            "Enter queue · Ctrl+Enter/Alt+S steer · Esc interrupt · Ctrl+Q queue · Ctrl+R recall"
        )
    return "/settings · /attach · Ctrl+P commands · Ctrl+O details"


def render_footer_hints(model: ComposerModel, *, width: int) -> Text:
    """Render one clipped line, preserving Rich's terminal-cell accounting."""
    result = Text(footer_hint_text(model), style="dim")
    for match in _SHORTCUT.finditer(result.plain):
        result.stylize("bold not dim", *match.span())
    if result.plain.startswith("/settings"):
        result.stylize(Style(underline=True, meta={"@click": "app.open_settings"}), 0, len("/settings"))
    result.truncate(max(width, 0), overflow="ellipsis")
    return result


class FooterBar(Static):
    DEFAULT_CSS = FOOTER_CSS

    def show(self, model: ComposerModel, *, width: int | None = None) -> None:
        content = render_footer_hints(model, width=width or self.size.width or 80)
        if self.content != content:
            self.update(content)


__all__ = ["FOOTER_CSS", "FooterBar", "footer_hint_text", "render_footer_hints"]
