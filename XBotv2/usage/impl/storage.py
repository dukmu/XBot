"""Persist the Usage plugin's bounded snapshot at thread scope."""

from __future__ import annotations

from peewee import CompositeKey

from XBotv2.core.api.domain import RequestObservation, UsageDelta, UsageSnapshot
from XBotv2.core.api.file_io import run_file_io
from XBotv2.persistence.api.contracts import ThreadScope, WriteLease
from XBotv2.persistence.api.orm import DocumentField, Models, Read, Record, Repository
from XBotv2.session.api.storage import ThreadRepository

OWNER = "usage"


class UsageRecord(Record):
    body = DocumentField(UsageSnapshot)

    class Meta:
        table_name = "data:usage:snapshot"
        without_rowid = True
        primary_key = CompositeKey("scope")


def _read(tx: Read) -> UsageSnapshot:
    row = tx.get(UsageRecord, ())
    return row["body"] if row is not None else UsageSnapshot()


class UsageRepository:
    def __init__(self, store: Repository, thread: ThreadRepository) -> None:
        self._store, self._thread = store, thread

    async def read(self) -> UsageSnapshot:
        return await run_file_io(self._store.read, _read)

    async def add(self, observation: RequestObservation, usage: UsageDelta) -> UsageSnapshot:
        return await self._update(lambda current: current.add(observation, usage))

    async def clear_context(self) -> UsageSnapshot:
        return await self._update(lambda current: UsageSnapshot(total_counters=current.total_counters))

    async def _update(self, update) -> UsageSnapshot:
        def write(tx):
            snapshot = update(_read(tx))
            tx.put(UsageRecord, {"body": snapshot})
            return snapshot

        await self._thread.ensure()
        return await run_file_io(self._store.write, write)


class UsageArchive:
    def __init__(self, domain: Models) -> None:
        self._domain = domain

    async def read(self, session_id: str, thread_id: str) -> UsageSnapshot:
        store = self._domain.at(ThreadScope(session_id, thread_id))
        return await run_file_io(store.read, _read)

    def repository(
        self, scope: ThreadScope, lease: WriteLease, thread: ThreadRepository
    ) -> UsageRepository:
        return UsageRepository(self._domain.at(scope, lease), thread)
