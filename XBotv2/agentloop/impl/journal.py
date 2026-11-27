"""Commit a thread's facts and catch its SQLite projections up by byte position."""

from __future__ import annotations

from collections.abc import Callable

from XBotv2.agentloop.api.rollout import RolloutBatch, RolloutEvent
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
            for event in batch.events:
                self._project(tx, event)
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

    async def commit(self, event: RolloutEvent, *, validate=None):
        return (await self.commit_batch((event,), validate=validate))[0]

    async def commit_batch(
        self, events: tuple[RolloutEvent, ...], *, validate=None, timestamp=None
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
                results = tuple(self._project(tx, event) for event in events)
                if results == (False,):
                    return results
                if timestamp is None:
                    batch = RolloutBatch(sequence=sequence + 1, events=events)
                else:
                    batch = RolloutBatch(sequence=sequence + 1, events=events, timestamp=timestamp)
                after = self.log.append_batch(offset, batch.model_dump_json().encode())
                self._advance(tx, offset, after, batch.sequence)
                return results

            while (results := self._data.write(write)) is None:
                self._recover()
            return results

        return await run_file_io(commit)

    async def committed_position(self) -> tuple[int, int]:
        return await run_file_io(self._data.read, self.checkpoint)
