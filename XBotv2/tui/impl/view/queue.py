"""Render the queue panel from runtime snapshots."""

from __future__ import annotations

from typing import Sequence

from XBotv2.agentloop.api.models import PendingInputData
from XBotv2.tui.impl.view.display import clip_cells, terminal_label
from XBotv2.tui.impl.view.rows import KeyedRows

QUEUE_PANEL_CSS = """
QueuePanel {
    height: auto;
    max-height: 8;
    width: 1fr;
}
QueuePanel .queue-row {
    height: auto;
    width: 1fr;
    color: ansi_default;
    text-style: dim;
}
"""


def queue_row(
    item: PendingInputData,
    *,
    position: int = 1,
    width: int = 80,
) -> str:
    """One queued input as a single clipped line.

    The text is collapsed onto one line: a queued message may be multi-paragraph,
    and a panel that grows with its content would take the screen from the
    transcript it is waiting behind.
    """
    target = item.target.value.replace("-", " ").capitalize()
    head = f"{position:>2}  {target} · {terminal_label(item.content).strip()}"
    extras = []
    if item.media_count:
        noun = "media item" if item.media_count == 1 else "media items"
        extras.append(f"{item.media_count} {noun}")
    if item.artifact_count:
        noun = "file" if item.artifact_count == 1 else "files"
        extras.append(f"{item.artifact_count} {noun}")
    if extras:
        head = f"{head}  ({', '.join(extras)})"
    return clip_cells(head, width)


class QueuePanel(KeyedRows):
    DEFAULT_CSS = QUEUE_PANEL_CSS
    row_class = "queue-row"

    def show(self, items: Sequence[PendingInputData], *, width: int) -> None:
        self.update_rows(
            (item.message_id, queue_row(item, position=index, width=width))
            for index, item in enumerate(items, start=1)
        )


__all__ = ["QUEUE_PANEL_CSS", "QueuePanel", "queue_row"]
