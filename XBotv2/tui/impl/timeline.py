"""The conversation timeline: stable ids, in-place upsert, explicit windows.

This replaces the old ``TuiState.transcript`` model, which keyed entries by their
decimal index in a backing list and told the renderer what happened through a set
of eviction/insertion counters. Both of those are gone:

* entries carry a stable id, so an update is an upsert and nothing is renumbered;
* a window is a *view* over ids, so where the reader looks can never change what
  the state holds, and nothing is dropped when they scroll up.

Nothing here imports Textual; the whole model is a plain data structure.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from itertools import islice
from typing import Any, ClassVar, Iterator, Literal, Mapping

from pydantic import BaseModel, JsonValue
from XBotv2.session.api.records import DisplayBody
from XBotv2.core.api.artifacts import ArtifactRef


class EntryKind(Enum):
    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"
    NOTICE = "notice"
    ERROR = "error"


class Delivery(Enum):
    """Where a submitted user message stands.

    ``PENDING`` is set the moment the client accepts the input, so the user sees
    their own message before the server echoes it; the server's frame upgrades it
    to ``ACCEPTED`` (or the submission failure marks it ``FAILED``).
    """

    PENDING = "pending"
    ACCEPTED = "accepted"
    FAILED = "failed"


# The canonical tool outcome vocabulary projected for display, plus the two
# states a tool passes through before its result arrives. Reusing the wire words
# means a tool_result, a resumed history record, and a client-side "still running"
# row all speak one vocabulary, with no translation table to drift.
ToolStatus = Literal["pending", "running", "success", "error", "denied", "cancelled"]

OPEN_TOOL_STATUSES: frozenset[str] = frozenset({"pending", "running"})


@dataclass(frozen=True)
class Entry:
    """Common identity of every timeline entry.

    ``id`` is the primary key and must be stable for the life of the entry. It is
    owned by whatever created the entry: a record read from the server keeps the
    identity of its transcript node, a submitted prompt keeps the id the client
    submitted it under until the server names the record, and everything the
    client invents (a notice, an error, a gap) is prefixed ``local:``. Nothing
    merges entries across those worlds: a server record replaces the timeline
    rather than being matched into it.

    Position is insertion order and nothing else -- there is no second counter
    that could disagree with it.
    """

    id: str
    turn_footer: str = field(default="", kw_only=True)

    kind: ClassVar[EntryKind]


@dataclass(frozen=True)
class UserEntry(Entry):
    content: str = ""
    delivery: Delivery = Delivery.PENDING
    body_ref: DisplayBody | None = None
    media: tuple[ArtifactRef, ...] = ()
    artifacts: tuple[ArtifactRef, ...] = ()
    media_labels: tuple[str, ...] = ()

    kind: ClassVar[EntryKind] = EntryKind.USER


@dataclass(frozen=True)
class AssistantEntry(Entry):
    content: str = ""
    reasoning: str = ""
    streaming: bool = False
    completed: bool = True
    body_ref: DisplayBody | None = None
    reasoning_ref: DisplayBody | None = None
    stream_id: str | None = None

    kind: ClassVar[EntryKind] = EntryKind.ASSISTANT


@dataclass(frozen=True)
class ToolEntry(Entry):
    """One tool call. ``args`` and ``result`` hold the server's payload as sent;
    formatting them is the view's job, so nothing is decoded before it is read."""

    name: str = "tool"
    call_id: str = ""
    args: Mapping[str, Any] = field(default_factory=dict, hash=False)
    status: ToolStatus = "pending"
    result: JsonValue = ""
    started_at: float = 0.0
    finished_at: float = 0.0
    args_ref: DisplayBody | None = None
    live_args: str | None = None
    text_args: Mapping[str, DisplayBody] = field(default_factory=dict, hash=False)
    result_ref: DisplayBody | None = None
    artifacts: tuple[ArtifactRef, ...] = ()
    media: tuple[ArtifactRef, ...] = ()

    kind: ClassVar[EntryKind] = EntryKind.TOOL


@dataclass(frozen=True)
class NoticeEntry(Entry):
    notice_kind: str = "info"
    text: str = ""
    detail: str = ""
    sections: tuple[tuple[str, str], ...] = ()
    level: str = "info"
    source: str = ""
    body_ref: DisplayBody | None = None
    body_field: str = "content"
    media: tuple[ArtifactRef, ...] = ()
    artifacts: tuple[ArtifactRef, ...] = ()

    kind: ClassVar[EntryKind] = EntryKind.NOTICE


@dataclass(frozen=True)
class ErrorEntry(Entry):
    message: str = ""
    source: str = "runtime"

    kind: ClassVar[EntryKind] = EntryKind.ERROR


@dataclass(frozen=True)
class TimelineWindow:
    """Which ids a view should currently render.

    ``newer_count`` is how many entries sit below the window (the tail included).
    It is not "how much was dropped": nothing is ever dropped by a window.
    """

    ids: tuple[str, ...]
    start_index: int
    end_index: int
    newer_count: int
    total: int


class Timeline:
    """Insertion-ordered entries, addressed by stable id."""

    def __init__(self) -> None:
        self._entries: OrderedDict[str, Entry] = OrderedDict()
        self._sizes: dict[str, int] = {}
        self._pending_sizes: set[str] = set()
        self._text_bytes = 0

    # --- identity -----------------------------------------------------
    def upsert(self, entry: Entry) -> None:
        """Insert or replace by id.

        Replacing never moves an entry: this is what lets a streamed answer grow
        in place while a user interjection stays where it was inserted.
        """
        self._entries[entry.id] = entry
        self._pending_sizes.add(entry.id)

    def remove(self, entry_id: str) -> bool:
        self._pending_sizes.discard(entry_id)
        self._text_bytes -= self._sizes.pop(entry_id, 0)
        return self._entries.pop(entry_id, None) is not None

    def replace_identity(self, previous_id: str, entry: Entry) -> None:
        """Replace one entry and its id without changing transcript order."""
        if previous_id == entry.id:
            self.upsert(entry)
            return
        if previous_id not in self._entries:
            raise KeyError(previous_id)
        if entry.id in self._entries:
            raise ValueError(f"Timeline already contains {entry.id!r}")
        self._entries = OrderedDict(
            (entry.id, entry) if entry_id == previous_id else (entry_id, value)
            for entry_id, value in self._entries.items()
        )
        self._pending_sizes.discard(previous_id)
        self._text_bytes -= self._sizes.pop(previous_id, 0)
        self._pending_sizes.add(entry.id)

    def text_bytes(self) -> int:
        """Refresh the retention estimate for entries changed since the last frame."""
        for entry_id in self._pending_sizes:
            size = sum(estimate_text_bytes(value) for value in vars(self._entries[entry_id]).values())
            self._text_bytes += size - self._sizes.get(entry_id, 0)
            self._sizes[entry_id] = size
        self._pending_sizes.clear()
        return self._text_bytes

    def trim(self, *, limit: int, budget: int, protected: Callable[[Entry], bool]) -> bool:
        """Drop the oldest eligible entries until both retention limits fit."""
        remaining = len(self)
        size = self.text_bytes()
        evict = []
        for entry_id, entry in self._entries.items():
            if remaining <= 1 or (remaining <= limit and size <= budget):
                break
            if protected(entry):
                continue
            evict.append(entry_id)
            remaining -= 1
            size -= self._sizes[entry_id]
        for entry_id in evict:
            self.remove(entry_id)
        return bool(evict)

    def with_page(
        self, page: Timeline, *, newer: bool, limit: int, budget: int,
    ) -> tuple[Timeline, bool, bool]:
        """Merge a history page while retaining the edge it was loaded from."""
        merged = Timeline()
        for source in (self, page) if newer else (page, self):
            source.text_bytes()
            merged._entries.update(source._entries)
            merged._sizes.update(source._sizes)
        merged._text_bytes = sum(merged._sizes.values())
        boundary = self.tail_id() if newer else self.head_id()
        removed_before = removed_after = False
        while len(merged) > 2 and (len(merged) > limit or merged._text_bytes > budget):
            first, last = next(iter(merged._entries)), next(reversed(merged._entries))
            # Trim from the far edge unless that would remove the reading anchor.
            from_start = first != boundary if newer else last == boundary
            merged.remove(first if from_start else last)
            removed_before |= from_start
            removed_after |= not from_start
        return merged, removed_before, removed_after

    def get(self, entry_id: str) -> Entry | None:
        return self._entries.get(entry_id)

    def ids(self) -> tuple[str, ...]:
        return tuple(self._entries)

    def head_id(self) -> str | None:
        return next(iter(self._entries), None)

    def tail_id(self) -> str | None:
        return next(reversed(self._entries), None)

    def index_of(self, entry_id: str) -> int:
        """Position of an id, or ``KeyError`` if the timeline no longer holds it."""
        for index, candidate in enumerate(self._entries):
            if candidate == entry_id:
                return index
        raise KeyError(entry_id)

    def __len__(self) -> int:
        return len(self._entries)

    def __contains__(self, entry_id: object) -> bool:
        return entry_id in self._entries

    def __iter__(self) -> Iterator[Entry]:
        return iter(self._entries.values())

    def __reversed__(self) -> Iterator[Entry]:
        return reversed(self._entries.values())

    # --- windows ------------------------------------------------------
    def window(self, *, size: int, end: str | None = None) -> TimelineWindow:
        """The last ``size`` entries ending at ``end`` (inclusive), or at the tail.

        An unknown ``end`` raises instead of falling back to the tail: silently
        re-anchoring is what used to move the reader under their own feet.
        """
        total = len(self._entries)
        end_index = total if end is None else self.index_of(end) + 1
        start_index = max(0, end_index - max(0, size))
        if end is None:
            ids = tuple(reversed(tuple(islice(reversed(self._entries), end_index - start_index))))
        else:
            ids = tuple(islice(self._entries, start_index, end_index))
        return TimelineWindow(
            ids=ids,
            start_index=start_index,
            end_index=end_index,
            newer_count=total - end_index,
            total=total,
        )

    def page_anchor(self, window: TimelineWindow, *, size: int, newer: bool) -> str | None:
        """Advance an overlapping page, returning None at the selected edge."""
        if not window.ids:
            return None
        if newer:
            index = window.end_index - 1 + max(1, size // 2)
            if index >= window.total - 1:
                return None
        else:
            if window.start_index == 0:
                return None
            step = min(window.start_index, (min(size, len(window.ids)) + 1) // 2)
            index = window.end_index - 1 - step
        if index < window.total // 2:
            return next(islice(self._entries, index, None))
        return next(islice(reversed(self._entries), window.total - index - 1, None))


def estimate_text_bytes(value: Any) -> int:
    if isinstance(value, str):
        return len(value) * 4
    if isinstance(value, dict):
        return sum(estimate_text_bytes(key) + estimate_text_bytes(item) for key, item in value.items())
    if isinstance(value, (list, tuple)):
        return sum(estimate_text_bytes(item) for item in value)
    if isinstance(value, BaseModel):
        return sum(estimate_text_bytes(getattr(value, name)) for name in type(value).model_fields)
    return 0



__all__ = [
    "AssistantEntry",
    "Delivery",
    "Entry",
    "EntryKind",
    "ErrorEntry",
    "NoticeEntry",
    "Timeline",
    "TimelineWindow",
    "ToolEntry",
    "ToolStatus",
    "UserEntry",
]
