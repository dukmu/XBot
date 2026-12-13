"""Picking a command: the palette is the selection list over a command search.

There is no separate palette model. ``CommandPalette`` is a
:class:`SelectionPanel` whose options come from ``CommandRegistry.search``, so the
palette and the slash completion stay consistent about what matches, and there is
one implementation of "navigate a filtered list".
"""

from __future__ import annotations

from typing import Sequence

from XBotv2.commands.api.contracts import CommandDescription
from XBotv2.tui.impl.commands import CommandRegistry
from XBotv2.tui.impl.view.selection import Option, SelectionPanel

PALETTE_CSS = """
CommandPalette #selection {
    width: 100%;
    max-height: 100%;
}
"""


def command_options(specs: Sequence[CommandDescription]) -> tuple[Option, ...]:
    """One option per command, labelled the way the palette shows it."""
    return tuple(
        Option(
            value=f"/{spec.name}",
            label=f"/{spec.name}",
            detail=spec.description,
        )
        for spec in specs
    )


class CommandPalette(SelectionPanel):
    """A searchable list of the commands the client can run."""

    DEFAULT_CSS = SelectionPanel.DEFAULT_CSS + PALETTE_CSS

    def __init__(self, registry: CommandRegistry) -> None:
        self.registry = registry
        super().__init__(
            title="Commands",
            options=command_options(registry.search("")),
            search=lambda query: command_options(registry.search(query)),
            placeholder="Search commands",
            hint="↑↓ move · Enter select · Esc close",
        )


__all__ = ["PALETTE_CSS", "CommandPalette", "command_options"]
