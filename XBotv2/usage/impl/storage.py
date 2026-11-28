"""Persist the Usage plugin's bounded snapshot at thread scope."""

from __future__ import annotations

from XBotv2.core.api.domain import RequestObservation, UsageDelta, UsageSnapshot
from XBotv2.core.api.file_io import run_file_io
from XBotv2.persistence.api.contracts import (
    Domain,
    Field,
    Model,
    OwnerSchema,
    ReadTx,
    ScopedStore,
    ThreadScope,
    ValueType,
    WriteLease,
)
from XBotv2.session.api.storage import ThreadRepository

_SNAPSHOT = Model(
    "snapshot",
    "thread",
    (Field("id", ValueType.TEXT), Field("body", ValueType.TEXT)),
    ("id",),
)
_KEY = ("current",)
SCHEMA = OwnerSchema("usage", 1, (_SNAPSHOT,))


def _read(tx: ReadTx) -> UsageSnapshot:
    return _decode(tx.get(_SNAPSHOT, _KEY))


def _decode(row) -> UsageSnapshot:
    return UsageSnapshot.model_validate_json(row["body"]) if row is not None else UsageSnapshot()


class UsageRepository:
    def __init__(self, store: ScopedStore, thread: ThreadRepository) -> None:
        self._store, self._thread = store, thread

    async def read(self) -> UsageSnapshot:
        return await run_file_io(self._store.read, _read)

    async def add(self, observation: RequestObservation, usage: UsageDelta) -> UsageSnapshot:
        def write(tx):
            row = tx.get(_SNAPSHOT, _KEY)
            snapshot = _decode(row).add(observation, usage)
            body = snapshot.model_dump_json()
            if row is None:
                tx.insert(_SNAPSHOT, {"id": _KEY[0], "body": body})
            else:
                tx.update(_SNAPSHOT, _KEY, {"body": body})
            return snapshot

        await self._thread.ensure()
        return await run_file_io(self._store.write, write)


class UsageArchive:
    def __init__(self, domain: Domain) -> None:
        self._domain = domain

    async def read(self, session_id: str, thread_id: str) -> UsageSnapshot:
        store = self._domain.at(ThreadScope(session_id, thread_id))
        return await run_file_io(store.read, _read)

    def repository(
        self, scope: ThreadScope, lease: WriteLease, thread: ThreadRepository
    ) -> UsageRepository:
        return UsageRepository(self._domain.at(scope, lease), thread)
