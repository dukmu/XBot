"""Ordered JSONL with explicit byte boundaries and a caller-owned write lease."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, ContextManager, Protocol

from xcore.api.services import ServiceKey

MAX_BATCH_BYTES = 32 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class LogBatch:
    before: int
    after: int
    body: bytes


@dataclass(frozen=True, slots=True)
class LogPage:
    batches: tuple[LogBatch, ...]
    through: int
    torn_tail: bool


class OrderedLog(Protocol):
    def head(self) -> int: ...
    def append_batch(self, expected_offset: int, body: bytes) -> int: ...
    def read_page(
        self,
        after_offset: int,
        through_offset: int,
        *,
        limit: int,
        budget: int,
    ) -> LogPage: ...
    def indexed_reader(self, through_offset: int) -> ContextManager[Callable[[int, int], bytes]]: ...
    def flush(self, *, discard_after: int | None = None) -> None: ...
    def copy_prefix(self, output: BinaryIO, through_offset: int) -> None: ...


ORDERED_LOG = ServiceKey[Callable[[Path], OrderedLog]]("ordered_log")
