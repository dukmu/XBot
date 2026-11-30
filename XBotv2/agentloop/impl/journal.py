"""Commit a thread's facts and catch its SQLite projections up by byte position."""

from __future__ import annotations

from collections.abc import Callable

from XBotv2.agentloop.api.rollout import (
    ModelRequestFailed, RequestHeaderChanged, RequestStarted, RolloutBatch, RolloutEvent,
    SystemPromptChanged,
)
from XBotv2.agentloop.impl.request_trace import RequestTrace
from XBotv2.core.api.errors import OperationError
from XBotv2.core.api.file_io import run_file_io
from XBotv2.persistence.api.contracts import Field, Model, ReadTx, ScopedStore, ValueType, WriteTx
from XBotv2.persistence.api.log import MAX_BATCH_BYTES, OrderedLog
from XBotv2.session.api.storage import ThreadRepository

CHECKPOINT = Model(
    "rollout_checkpoint",
    "thread",
    (
        Field("id", ValueType.INT),
        Field("offset", ValueType.INT),
        Field("sequence", ValueType.INT),
    ),
    ("id",),
)
# Row 1 is the committed tail. Request state has its own cursor per event.
_REQUEST_HEADER = (2,)
_REQUEST_POSITIONS = {RequestHeaderChanged: _REQUEST_HEADER, SystemPromptChanged: (3,)}
RequestState = RequestHeaderChanged | SystemPromptChanged


class ThreadJournal:
    def __init__(
        self,
        data: ScopedStore,
        thread: ThreadRepository,
        log: OrderedLog,
        project: Callable[[WriteTx, RolloutEvent], object],
    ) -> None:
        self._data = data
        self._thread = thread
        self.log = log
        self._project = project
        self._request_state: dict[type[RequestState], tuple[int, RequestState]] = {}

    @staticmethod
    def checkpoint(tx: ReadTx) -> tuple[int, int]:
        row = tx.get(CHECKPOINT, (1,))
        return (row["offset"], row["sequence"]) if row is not None else (0, 0)

    @staticmethod
    def _advance(tx: WriteTx, before: int, offset: int, sequence: int) -> None:
        row = {"offset": offset, "sequence": sequence}
        if before == 0:
            tx.insert(CHECKPOINT, {"id": 1, **row})
        else:
            tx.update(CHECKPOINT, (1,), row)

    def _project_batch(self, tx: WriteTx, batch: RolloutBatch, offset: int) -> tuple[object, ...]:
        results = []
        for event in batch.events:
            key = _REQUEST_POSITIONS.get(type(event))
            if key is None:
                if isinstance(event, RequestStarted) and tx.get(CHECKPOINT, _REQUEST_HEADER) is None:
                    raise OperationError("rollout_corrupt", "A model request has no recorded header.")
                results.append(self._project(tx, event))
                continue
            row = {"offset": offset, "sequence": batch.sequence}
            if tx.get(CHECKPOINT, key) is None:
                tx.insert(CHECKPOINT, {"id": key[0], **row})
            else:
                tx.update(CHECKPOINT, key, row)
            results.append(None)
        return tuple(results)

    def _latest_request_state(
        self, tx: ReadTx, event_type: type[RequestState], through: int,
    ) -> RequestState | None:
        position = tx.get(CHECKPOINT, _REQUEST_POSITIONS[event_type])
        if position is None:
            return None
        offset = position["offset"]
        cached = self._request_state.get(event_type)
        if cached is not None and cached[0] == offset:
            return cached[1]
        page = self.log.read_page(offset, through, limit=1, budget=MAX_BATCH_BYTES)
        if page.batches:
            batch = RolloutBatch.model_validate_json(page.batches[0].body)
            if batch.sequence == position["sequence"]:
                for event in reversed(batch.events):
                    if isinstance(event, event_type):
                        self._request_state[event_type] = (offset, event)
                        return event
        raise OperationError("rollout_corrupt", f"Invalid {event_type.__name__} at byte {offset}.")

    def _recover_page(self, tx: WriteTx, offset: int, sequence: int, end: int) -> bool:
        if offset > end:
            raise OperationError("rollout_missing", "The committed thread log prefix is missing.")
        if offset == end:
            return False
        page = self.log.read_page(offset, end, limit=32, budget=MAX_BATCH_BYTES)
        for item in page.batches:
            batch = RolloutBatch.model_validate_json(item.body)
            sequence += 1
            if batch.sequence != sequence:
                raise OperationError("rollout_corrupt", f"Invalid sequence at byte {item.before}.")
            self._project_batch(tx, batch, item.before)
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

    async def commit(self, event: RolloutEvent | Callable[[WriteTx], RolloutEvent], *, validate=None):
        def prepare(tx: WriteTx, _offset: int) -> tuple[RolloutEvent, ...]:
            return (event(tx) if callable(event) else event,)

        return (await self._commit_batch(prepare, validate=validate))[0]

    async def record_step(self, trace: RequestTrace | ModelRequestFailed) -> None:
        if isinstance(trace, ModelRequestFailed):
            await self.commit(trace)
            return

        def events(tx: WriteTx, offset: int) -> tuple[RolloutEvent, ...]:
            header = self._latest_request_state(tx, RequestHeaderChanged, offset)
            system = self._latest_request_state(tx, SystemPromptChanged, offset)
            changes: list[RolloutEvent] = []
            if trace.header != header:
                changes.append(trace.header)
            if trace.system != system and (system is not None or trace.system.message is not None):
                changes.append(trace.system)
            return (*changes, trace.request)

        await self._commit_batch(events)

    async def commit_batch(
        self, events: tuple[RolloutEvent, ...], *, validate=None, timestamp=None
    ):
        return await self._commit_batch(
            lambda _tx, _offset: events, validate=validate, timestamp=timestamp,
        )

    async def _commit_batch(
        self, prepare: Callable[[WriteTx, int], tuple[RolloutEvent, ...]], *,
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
                results = self._project_batch(tx, batch, offset)
                if results == (False,):
                    return results
                after = self.log.append_batch(offset, batch.model_dump_json().encode())
                self._advance(tx, offset, after, batch.sequence)
                return results

            while (results := self._data.write(write)) is None:
                self._recover()
            return results

        return await run_file_io(commit)

    async def committed_position(self) -> tuple[int, int]:
        return await run_file_io(self._data.read, self.checkpoint)
