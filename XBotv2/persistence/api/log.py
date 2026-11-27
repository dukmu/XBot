"""Ordered JSONL with explicit byte boundaries and a caller-owned write lease."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Protocol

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
    def flush(self, *, discard_after: int | None = None) -> None: ...
    def copy_prefix(self, output: BinaryIO, through_offset: int) -> None: ...


def open_jsonl(path: Path) -> OrderedLog:
    from XBotv2.persistence.impl.jsonl import Jsonl

    return Jsonl(path)
