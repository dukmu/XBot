"""Local preferences shared by launches of the Textual client."""

from pathlib import Path

from pydantic import TypeAdapter, ValidationError

from XBotv2.core.api.file_io import write_text_atomic
from XBotv2.tui.impl.config import StatusLineItem

_ITEMS = TypeAdapter(tuple[StatusLineItem, ...])


def read_status_line(
    path: Path, defaults: tuple[StatusLineItem, ...]
) -> tuple[StatusLineItem, ...]:
    try:
        return _ITEMS.validate_json(path.read_bytes())
    except (OSError, ValidationError):
        return defaults


def save_status_line(path: Path, items: tuple[StatusLineItem, ...]) -> None:
    write_text_atomic(path, _ITEMS.dump_json(items).decode() + "\n")


# Store command lines and message IDs only. Conversation text stays in the archive.
Submission = tuple[tuple[str, str], str, bool, str | None]
_HISTORY = TypeAdapter(list[Submission])


def read_submissions(path: Path) -> list[Submission]:
    try:
        return _HISTORY.validate_json(path.read_bytes())
    except (OSError, ValidationError):
        return []


def save_submissions(path: Path, entries: tuple[Submission, ...]) -> None:
    records = [
        (scope, text if identity is None else "", literal, identity)
        for scope, text, literal, identity in entries
    ]
    write_text_atomic(path, _HISTORY.dump_json(records).decode() + "\n")
