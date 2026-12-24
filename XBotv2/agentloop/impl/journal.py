"""Commit a thread's facts and catch its SQLite projections up by byte position."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache

from peewee import CompositeKey, IntegerField
from pydantic import ValidationError

from XBotv2.agentloop.api.rollout import (
    ModelRequestFailed, RequestHeaderChanged, RequestStarted, RolloutBatch, RolloutEvent,
    SystemPromptChanged,
)
from XBotv2.agentloop.impl.request_trace import RequestTrace, reuse_literals
from XBotv2.core.api.errors import OperationError
from XBotv2.core.api.file_io import run_file_io
from XBotv2.core.api.provider import ModelRequest
from XBotv2.persistence.api.orm import Read, Record, Repository, Write
from XBotv2.persistence.api.log import MAX_BATCH_BYTES, OrderedLog
from XBotv2.session.api.storage import ThreadRepository


class CheckpointRecord(Record):
    id = IntegerField()
    offset = IntegerField()
    sequence = IntegerField()

    class Meta:
        table_name = "data:agentloop:rollout_checkpoint"
        without_rowid = True
        primary_key = CompositeKey("scope", "id")


class EventIndexRecord(Record):
    offset = IntegerField()
    batch_end = IntegerField()
    sequence = IntegerField()
    event_index = IntegerField()


# Row 1 is the committed tail. Request state has its own cursor per event.
_REQUEST_HEADER = (2,)
_REQUEST_POSITIONS = {RequestHeaderChanged: _REQUEST_HEADER, SystemPromptChanged: (3,)}
RequestState = RequestHeaderChanged | SystemPromptChanged


EVENT_POSITION_FIELDS = ("offset", "batch_end", "sequence", "event_index")


@dataclass(frozen=True, slots=True)
class EventPosition:
    offset: int
    batch_end: int
    sequence: int
    event_index: int

    @classmethod
    def from_row(cls, row, prefix: str = "") -> EventPosition:
        return cls(*(row[prefix + name] for name in EVENT_POSITION_FIELDS))

    def columns(self, prefix: str = "") -> dict[str, int]:
        return {prefix + name: getattr(self, name) for name in EVENT_POSITION_FIELDS}


class RolloutPageFull(Exception):
    """Another complete display record would exceed the physical read budget."""


def _decode_batch(body: bytes, offset: int) -> RolloutBatch:
    try:
        return RolloutBatch.model_validate_json(body)
    except ValidationError:
        raise OperationError("rollout_corrupt", f"Invalid rollout batch at byte {offset}.") from None


def _event_at(batch: RolloutBatch, position: EventPosition) -> RolloutEvent:
    if batch.sequence != position.sequence or not 0 <= position.event_index < len(batch.events):
        raise OperationError("rollout_corrupt", f"Invalid indexed rollout event at byte {position.offset}.")
    return batch.events[position.event_index]


class _PageReader:
    def __init__(self, read_batch: Callable[[int, int], bytes], budget: int) -> None:
        self._read_batch = read_batch
        self._remaining = budget
        self._batches: dict[tuple[int, int], RolloutBatch] = {}
        self._has_item = False

    def __call__(self, position: EventPosition) -> RolloutEvent:
        key = position.offset, position.batch_end
        batch = self._batches.get(key)
        if batch is None:
            size = position.batch_end - position.offset
            if self._has_item and size > self._remaining:
                raise RolloutPageFull
            batch = _decode_batch(self._read_batch(*key), position.offset)
            self._batches[key] = batch
            self._remaining -= size
        return _event_at(batch, position)

    def item_read(self) -> None:
        # Allow one complete record even when its batches exceed the page budget.
        self._has_item = True


class ThreadJournal:
    def __init__(
        self,
        data: Repository,
        thread: ThreadRepository,
        log: OrderedLog,
        project: Callable[[Write, RolloutEvent, EventPosition, Callable[[EventPosition], RolloutEvent]], object],
    ) -> None:
        self._data = data
        self._thread = thread
        self.log = log
        self._project = project
        self._request_state: dict[type[RequestState], tuple[int, RequestState]] = {}

    @staticmethod
    def checkpoint(tx: Read) -> tuple[int, int]:
        row = tx.get(CheckpointRecord, (1,))
        return (row["offset"], row["sequence"]) if row is not None else (0, 0)

    @staticmethod
    def _advance(tx: Write, before: int, offset: int, sequence: int) -> None:
        row = {"offset": offset, "sequence": sequence}
        if before == 0:
            tx.insert(CheckpointRecord, {"id": 1, **row})
        else:
            tx.update(CheckpointRecord, (1,), row)

    def _project_batch(self, tx: Write, batch: RolloutBatch, offset: int, end: int) -> tuple[object, ...]:
        with self.reader(tx, through=offset) as previous:
            def read(position: EventPosition) -> RolloutEvent:
                if position.offset == offset and position.batch_end == end:
                    return _event_at(batch, position)
                return previous(position)

            results = []
            for index, event in enumerate(batch.events):
                key = _REQUEST_POSITIONS.get(type(event))
                if key is None:
                    if isinstance(event, RequestStarted) and tx.get(CheckpointRecord, _REQUEST_HEADER) is None:
                        raise OperationError("rollout_corrupt", "A model request has no recorded header.")
                    position = EventPosition(offset, end, batch.sequence, index)
                    results.append(self._project(tx, event, position, read))
                else:
                    tx.put(CheckpointRecord, {"id": key[0], "offset": offset, "sequence": batch.sequence})
                    results.append(None)
            return tuple(results)

    @contextmanager
    def reader(self, tx: Read, *, through: int | None = None):
        if through is None:
            through, _ = self.checkpoint(tx)
        with self.log.indexed_reader(through) as read_batch:
            @lru_cache(maxsize=1)
            def batch_at(offset: int, end: int) -> RolloutBatch:
                return _decode_batch(read_batch(offset, end), offset)

            def read(position: EventPosition) -> RolloutEvent:
                return _event_at(batch_at(position.offset, position.batch_end), position)

            yield read

    @contextmanager
    def page_reader(self, tx: Read, budget: int):
        through, _ = self.checkpoint(tx)
        with self.log.indexed_reader(through) as read_batch:
            yield _PageReader(read_batch, budget)

    def _latest_request_state(
        self, tx: Read, event_type: type[RequestState], through: int,
    ) -> RequestState | None:
        position = tx.get(CheckpointRecord, _REQUEST_POSITIONS[event_type])
        if position is None:
            return None
        offset = position["offset"]
        cached = self._request_state.get(event_type)
        if cached is not None and cached[0] == offset:
            return cached[1]
        page = self.log.read_page(offset, through, limit=1, budget=MAX_BATCH_BYTES)
        if page.batches:
            batch = _decode_batch(page.batches[0].body, offset)
            if batch.sequence == position["sequence"]:
                for event in reversed(batch.events):
                    if isinstance(event, event_type):
                        self._request_state[event_type] = (offset, event)
                        return event
        raise OperationError("rollout_corrupt", f"Invalid {event_type.__name__} at byte {offset}.")

    def request_prefix(self, tx: Read) -> ModelRequest | None:
        through, _ = self.checkpoint(tx)
        header = self._latest_request_state(tx, RequestHeaderChanged, through)
        if header is None:
            return None
        system = self._latest_request_state(tx, SystemPromptChanged, through)
        return ModelRequest(
            selection=header.selection, tools=header.tools, deferred_tools=header.deferred_tools,
            messages=(system.message,) if system is not None and system.message is not None else (),
        )

    def _recover_page(self, tx: Write, offset: int, sequence: int, end: int) -> bool:
        if offset > end:
            raise OperationError("rollout_missing", "The committed thread log prefix is missing.")
        if offset == end:
            return False
        page = self.log.read_page(offset, end, limit=32, budget=MAX_BATCH_BYTES)
        for item in page.batches:
            batch = _decode_batch(item.body, item.before)
            sequence += 1
            if batch.sequence != sequence:
                raise OperationError("rollout_corrupt", f"Invalid sequence at byte {item.before}.")
            self._project_batch(tx, batch, item.before, item.after)
        self.log.flush(discard_after=page.through if page.torn_tail else None)
        if page.through != offset:
            self._advance(tx, offset, page.through, sequence)
        return True

    def _recover(self):
        def advance(tx):
            offset, sequence = self.checkpoint(tx)
            return self._recover_page(tx, offset, sequence, self.log.head())

        # Blank thread opens must not allocate durable state.
        if self._needs_replay():
            while self._data.write(advance):
                pass

    def _needs_replay(self) -> bool:
        return self._data.read(lambda tx: self.checkpoint(tx)[0]) != self.log.head()

    async def needs_replay(self) -> bool:
        return await run_file_io(self._needs_replay)

    async def recover(self) -> None:
        await run_file_io(self._recover)

    async def commit(self, event: RolloutEvent | Callable[[Write], RolloutEvent], *, validate=None):
        def prepare(tx: Write, _offset: int) -> tuple[RolloutEvent, ...]:
            return (event(tx) if callable(event) else event,)

        return (await self._commit_batch(prepare, validate=validate))[0]

    async def record_step(self, trace: RequestTrace | ModelRequestFailed) -> None:
        if isinstance(trace, ModelRequestFailed):
            await self.commit(trace)
            return

        def events(tx: Write, offset: int) -> tuple[RolloutEvent, ...]:
            header = self._latest_request_state(tx, RequestHeaderChanged, offset)
            system = self._latest_request_state(tx, SystemPromptChanged, offset)
            changes: list[RolloutEvent] = []
            if trace.header != header:
                changes.append(trace.header)
            if trace.system != system and (system is not None or trace.system.message is not None):
                changes.append(trace.system)
            return (*changes, reuse_literals(tx, trace.request))

        await self._commit_batch(events)

    async def commit_batch(
        self, events: tuple[RolloutEvent, ...], *, validate=None, timestamp=None
    ):
        return await self._commit_batch(
            lambda _tx, _offset: events, validate=validate, timestamp=timestamp,
        )

    async def _commit_batch(
        self, prepare: Callable[[Write, int], tuple[RolloutEvent, ...]], *,
        validate=None, timestamp=None,
    ):
        await self._thread.ensure()

        def commit():
            def write(tx):
                offset, sequence = self.checkpoint(tx)
                if self.log.head() != offset:
                    # A failed sibling operation may have committed a batch
                    # between recovery and taking the scoped write lock.
                    return None
                if validate is not None:
                    validate(tx)
                batch = RolloutBatch(
                    sequence=sequence + 1,
                    events=prepare(tx, offset),
                    **({"timestamp": timestamp} if timestamp is not None else {}),
                )
                body = batch.model_dump_json().encode()
                results = self._project_batch(tx, batch, offset, offset + len(body) + 1)
                if results == (False,):
                    return results
                after = self.log.append_batch(offset, body)
                self._advance(tx, offset, after, batch.sequence)
                return results

            while (results := self._data.write(write)) is None:
                self._recover()
            return results

        return await run_file_io(commit)

    async def committed_position(self) -> tuple[int, int]:
        return await run_file_io(self._data.read, self.checkpoint)
