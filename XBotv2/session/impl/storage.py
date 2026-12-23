"""Session-owned identity, directory and thread relationship records."""

from __future__ import annotations

import weakref
from collections.abc import Collection
from datetime import datetime, timezone
from pathlib import Path

from peewee import CompositeKey, IntegerField, JOIN, TextField, Tuple, fn

from XBotv2.core.api.errors import OperationError
from XBotv2.persistence.api.contracts import Global, PageRequest, SessionScope, Store
from XBotv2.persistence.api.copy import copy_models
from XBotv2.persistence.api.orm import Record
from XBotv2.core.api.file_io import run_file_io
from XBotv2.session.api.contracts import SessionCatalogChange
from XBotv2.session.api.storage import ThreadFacts


class SessionRecord(Record):
    title = TextField()
    workspace = TextField()
    created_at = TextField()
    updated_at = TextField()
    thread_count = IntegerField()
    last_interaction_at = TextField()

    class Meta:
        table_name = "data:session:sessions"
        scope_level = "session"
        without_rowid = True
        primary_key = CompositeKey("scope")
        indexes = ((("workspace", "last_interaction_at"), False), (("last_interaction_at",), False))


class ThreadRecord(Record):
    thread_id = TextField()
    parent_thread_id = TextField()
    agent_ref = TextField()
    provider_override = TextField(null=True)
    model_override = TextField(null=True)
    effort_override = TextField(null=True)
    created_at = TextField()

    class Meta:
        table_name = "data:session:threads"
        scope_level = "session"
        without_rowid = True
        primary_key = CompositeKey("scope", "thread_id")
        indexes = ((("scope", "parent_thread_id", "thread_id"), False),)


class CatalogRecord(Record):
    id = TextField()
    phase = TextField()
    revision = IntegerField()

    class Meta:
        table_name = "data:session:catalog_state"
        scope_level = "global"
        without_rowid = True
        primary_key = CompositeKey("scope", "id")
        indexes = ((("scope", "phase", "id"), False), (("scope", "revision"), False))


def _bind(store: Store):
    return store.bind("session", SessionRecord, ThreadRecord, CatalogRecord, catalog=(SessionRecord,))


def _catalog_view(tx):
    sessions, catalog = tx.catalog(SessionRecord), tx.relation(CatalogRecord)
    query = sessions.select_from(
        sessions.c._session.alias("id"), sessions.c.title, sessions.c.workspace, sessions.c.created_at, sessions.c.updated_at,
        sessions.c.last_interaction_at, sessions.c.thread_count, (catalog.c.phase == "published").alias("published"),
    ).join(catalog, on=(catalog.c.id == sessions.c._session))
    return sessions, catalog, query


def _catalog_row(tx, identity):
    sessions, _, query = _catalog_view(tx)
    return tx.one(query.where(sessions.c._session == identity))


def _bound(column, boundary, backwards, inclusive):
    if backwards:
        return column <= boundary if inclusive else column < boundary
    return column >= boundary if inclusive else column > boundary


def read_saved_workspace(store: Store, session_id: str) -> Path | None:
    """Read a published session's workspace before local CLI boot."""
    row = _bind(store).at(Global()).read(lambda tx: _catalog_row(tx, session_id))
    return Path(row["workspace"]) if row and row["published"] and row["workspace"] else None


class SessionRepository:
    def __init__(self, backend):
        self.backend = backend
        self._domain = _bind(backend)
        self._catalog = self._domain.at(Global())
        self._bindings = weakref.WeakValueDictionary()
        self._leases = {}

    def claim(self, session_id):
        lease = self.backend.acquire(SessionScope(session_id))
        self._leases[session_id] = lease
        return lease

    def release(self, session_id, lease):
        if self._leases.get(session_id) is lease:
            del self._leases[session_id]
        lease.release()

    def lease(self, session_id):
        return self._leases.get(session_id)

    def domain(self, session_id):
        return self._domain.at(SessionScope(session_id), self.lease(session_id))

    def exists(self, session_id):
        state = self._catalog.read(lambda tx: tx.get(CatalogRecord, (session_id,)))
        return state is not None and state["phase"] == "published"

    def thread(self, session_id, thread_id):
        key = (session_id, thread_id)
        value = self._bindings.get(key)
        if value is None:
            value = ThreadRepository(self, session_id, thread_id)
            self._bindings[key] = value
        return value

    def bind_thread(self, session_id, thread_id):
        value = ThreadRepository(self, session_id, thread_id)
        self._bindings[(session_id, thread_id)] = value
        return value

    async def row(self, session_id):
        return await run_file_io(
            self._catalog.read, lambda tx: _catalog_row(tx, session_id)
        )

    async def catalog(self, boundary, limit, backwards=False, inclusive=False, workspace=None):
        def read(tx):
            sessions, catalog, query = _catalog_view(tx)
            query = query.where(catalog.c.phase == "published")
            if boundary:
                stamp, sep, identity = boundary.partition("\0")
                if not sep or not identity:
                    raise ValueError("Invalid session page cursor")
                key = Tuple(sessions.c.last_interaction_at, sessions.c._session)
                query = query.where(_bound(key, Tuple(stamp, identity), not backwards, inclusive))
            if workspace is not None:
                query = query.where(sessions.c.workspace == workspace)
            return tx.page(
                query, PageRequest(limit, 1024 * 1024),
                order=("last_interaction_at", "id"), descending=not backwards,
            ).rows

        return await run_file_io(self._catalog.read, read)

    async def unpublished(self, after: str) -> tuple[str, ...]:
        def read(tx):
            catalog = tx.relation(CatalogRecord)
            eligible = catalog.select_from(catalog.c.id).where(catalog.c.id > after)
            ids = (
                row["id"]
                for phase in ("staged", "discarding")
                for row in tx.page(
                    eligible.where(catalog.c.phase == phase), PageRequest(32, 8192), order=("id",),
                ).rows
            )
            return tuple(sorted(ids)[:32])

        return await run_file_io(self._catalog.read, read)

    async def catalog_changes(self, after: int, limit: int) -> tuple[SessionCatalogChange, ...]:
        def read(tx):
            catalog, sessions = tx.relation(CatalogRecord), tx.catalog(SessionRecord)
            condition = (catalog.c.phase == "published") & (sessions.c._session == catalog.c.id)
            query = catalog.select_from(catalog.c.id, catalog.c.revision, sessions.c.workspace)
            query = query.join(sessions, JOIN.LEFT_OUTER, on=condition).where(catalog.c.revision > after)
            return tx.page(query, PageRequest(limit, 1024 * 1024), order=("revision",)).rows

        rows = await run_file_io(self._catalog.read, read)
        return tuple(SessionCatalogChange(row["revision"], row["id"], row["workspace"]) for row in rows)

    async def thread_page(
        self,
        session_id,
        after="",
        *,
        limit=100,
        backwards=False,
        inclusive=False,
        parent_thread_id=None,
        kind=None,
    ):
        if kind == "main":
            if parent_thread_id:
                return ()
            parent_thread_id = ""
        elif kind == "subagent" and parent_thread_id == "":
            return ()
        def read(tx):
            threads = tx.relation(ThreadRecord)
            query = threads.select_from(threads.c.thread_id).where(_bound(threads.c.thread_id, after, backwards, inclusive))
            if parent_thread_id is not None:
                query = query.where(threads.c.parent_thread_id == parent_thread_id)
            elif kind == "subagent":
                query = query.where(threads.c.parent_thread_id != "")
            page = tx.page(query, PageRequest(limit, 1024 * 1024), order=("thread_id",), descending=backwards)
            return tuple((row["thread_id"],) for row in page.rows)

        return await run_file_io(self.domain(session_id).read, read)

    async def has_thread(self, session_id, thread_id):
        def read():
            if not self.exists(session_id):
                return False
            try:
                return (
                    self.domain(session_id).read(lambda tx: tx.get(ThreadRecord, (thread_id,)))
                    is not None
                )
            except OperationError as error:
                if error.code != "scope_conflict":
                    raise
                return False

        return await run_file_io(read)

    async def count_unstored_threads(self, session_id: str, thread_ids: Collection[str]) -> int:
        def read():
            try:
                return self.domain(session_id).read(
                    lambda tx: sum(tx.get(ThreadRecord, (identity,)) is None for identity in thread_ids)
                )
            except OperationError as error:
                if error.code != "scope_conflict":
                    raise
                return len(thread_ids)

        return await run_file_io(read)

    async def stage_fork(self, source_id: str, target_id: str) -> None:
        source = self.domain(source_id)
        target = self.domain(target_id)
        row = await run_file_io(source.read, lambda tx: tx.get(SessionRecord, ()))
        if row is None or not await run_file_io(self.exists, source_id):
            raise LookupError(source_id)
        await self.stage(target_id)
        now = datetime.now(timezone.utc).isoformat()
        await run_file_io(
            target.write,
            lambda tx: tx.insert(
                SessionRecord,
                {
                    **row,
                    "created_at": now,
                    "updated_at": now,
                },
            ),
        )
        await copy_models(source, target, (ThreadRecord,))

    async def stage(self, session_id: str) -> None:
        self._require_catalog_lease(session_id)

        def write(tx):
            state = tx.get(CatalogRecord, (session_id,))
            if state is None:
                tx.insert(CatalogRecord, {"id": session_id, "phase": "staged", "revision": 0})
            elif state["phase"] not in {"staged", "published"}:
                raise OperationError("session_unavailable", "The session is being discarded.")

        await run_file_io(self._catalog.write, write)

    def _require_catalog_lease(self, session_id: str) -> None:
        if self.lease(session_id) is None:
            raise RuntimeError("Session catalog changes require a session write lease")

    async def _transition(self, session_id, source, target, *, visible=False) -> None:
        def write(tx):
            key = (session_id,)
            state = tx.get(CatalogRecord, key)
            if state is None or state["phase"] != source:
                return
            if target == "published" and _catalog_row(tx, session_id) is None:
                raise RuntimeError("Session metadata must be saved before publication")
            values = {"phase": target}
            if visible:
                catalog = tx.relation(CatalogRecord)
                head = catalog.select_from(fn.MAX(catalog.c.revision).alias("revision"))
                values["revision"] = (tx.one(head)["revision"] or 0) + 1
            tx.update(CatalogRecord, key, values)

        await run_file_io(self._catalog.write, write)

    async def publish(self, session_id: str) -> None:
        self._require_catalog_lease(session_id)
        await self._transition(session_id, "staged", "published", visible=True)

    async def unpublish(self, session_id: str) -> None:
        self._require_catalog_lease(session_id)
        await self._transition(session_id, "published", "discarding", visible=True)

    async def finish_discard(self, session_id: str) -> None:
        def write(tx):
            key = (session_id,)
            state = tx.get(CatalogRecord, key)
            if state is None:
                return
            if state["phase"] == "staged":
                tx.delete(CatalogRecord, key)
            elif state["phase"] == "discarding":
                tx.update(CatalogRecord, key, {"phase": "removed"})

        await run_file_io(self._catalog.write, write)

    async def needs_discard(self, session_id: str) -> bool:
        state = await run_file_io(
            self._catalog.read, lambda tx: tx.get(CatalogRecord, (session_id,))
        )
        return state is not None and state["phase"] in {"staged", "discarding"}

    async def stage_import(self, session_id: str, thread_id: str, facts: ThreadFacts) -> None:
        await self.stage(session_id)
        data = self.domain(session_id)
        now = datetime.now(timezone.utc).isoformat()

        def write(tx):
            tx.insert(
                SessionRecord,
                {
                    "title": facts.title or session_id,
                    "workspace": facts.workspace_root,
                    "created_at": now,
                    "updated_at": now,
                    "thread_count": 1,
                    "last_interaction_at": "",
                },
            )
            tx.insert(
                ThreadRecord,
                {
                    "thread_id": thread_id,
                    "created_at": now,
                    **_thread_attributes(facts),
                },
            )

        await run_file_io(data.write, write)

    async def change_workspace(self, session_id: str, previous: str, target: Path) -> None:
        self._require_catalog_lease(session_id)
        data = self.domain(session_id)

        def write(tx):
            row = tx.get(SessionRecord, ())
            if row is None or row["workspace"] != previous:
                raise OperationError("workspace_conflict", "The session workspace changed. Reopen the session.")
            tx.update(SessionRecord, (), {
                "workspace": str(target), "updated_at": datetime.now(timezone.utc).isoformat(),
            })

        await run_file_io(data.write, write)

    async def record_interaction(self, session_id: str) -> None:
        stamp = datetime.now(timezone.utc).isoformat(timespec="microseconds")
        await run_file_io(
            self.domain(session_id).write,
            lambda tx: tx.update(SessionRecord, (), {"last_interaction_at": stamp}),
        )

    async def rename(self, session_id, title):
        lease = self.lease(session_id)
        temporary = lease is None
        if temporary:
            lease = self.claim(session_id)
        try:
            domain = self.domain(session_id)
            if not await run_file_io(self.exists, session_id):
                bound = [
                    v
                    for (sid, _), v in self._bindings.items()
                    if sid == session_id and v.pending is not None
                ]
                if not bound:
                    raise ValueError("Unknown session")
                await bound[0].ensure()
            await run_file_io(
                domain.write,
                lambda tx: tx.update(
                    SessionRecord,
                    (),
                    {"title": title, "updated_at": datetime.now(timezone.utc).isoformat()},
                ),
            )
        finally:
            if temporary:
                self.release(session_id, lease)


def _thread_attributes(facts: ThreadFacts) -> dict:
    return {
        "parent_thread_id": facts.parent_thread_id,
        "agent_ref": facts.agent_ref,
        "provider_override": facts.provider_override,
        "model_override": facts.model_override,
        "effort_override": facts.effort_override,
    }


class ThreadRepository:
    def __init__(self, session, session_id, thread_id):
        self.session, self.session_id, self.thread_id = session, session_id, thread_id
        self.pending = None
        self._ensured = False

    async def load(self):
        domain = self.session.domain(self.session_id)
        thread, session = await run_file_io(
            domain.read,
            lambda tx: (tx.get(ThreadRecord, (self.thread_id,)), tx.get(SessionRecord, ())),
        )
        if thread is None or session is None:
            return self.pending
        return ThreadFacts(
            agent_ref=thread["agent_ref"],
            parent_thread_id=thread["parent_thread_id"],
            workspace_root=session["workspace"],
            title=session["title"],
            provider_override=thread["provider_override"],
            model_override=thread["model_override"],
            effort_override=thread["effort_override"],
        )

    async def persisted(self):
        return await self.session.has_thread(self.session_id, self.thread_id)

    async def session_title(self):
        row = await self.session.row(self.session_id)
        return row["title"] if row else ""

    async def remember(self, facts):
        self._ensured = False
        self.pending = facts
        if await self.persisted():
            data = self.session.domain(self.session_id)
            changes = _thread_attributes(facts)
            await run_file_io(
                data.write, lambda tx: tx.update(ThreadRecord, (self.thread_id,), changes)
            )
            self._ensured = True

    async def ensure(self):
        if self._ensured:
            return
        if self.session.lease(self.session_id) is None:
            raise RuntimeError("Session identity modification requires its actual owner")
        facts = self.pending
        if facts is None:
            if await self.load() is None:
                raise RuntimeError(
                    "Thread selection must be resolved before its first durable modification"
                )
            self._ensured = True
            return
        domain = self.session.domain(self.session_id)
        lineage = [(self.thread_id, facts)]
        seen = {self.thread_id}
        parent = facts.parent_thread_id
        while parent:
            if parent in seen:
                raise ValueError("Cyclic thread parents")
            parent_key = (parent,)
            if await run_file_io(domain.read, lambda tx: tx.get(ThreadRecord, parent_key)):
                break
            saved = self.session.thread(self.session_id, parent).pending
            if saved is None:
                raise ValueError("Thread parent metadata is missing")
            seen.add(parent)
            lineage.append((parent, saved))
            parent = saved.parent_thread_id

        publish = not await run_file_io(self.session.exists, self.session_id)
        if publish:
            await self.session.stage(self.session_id)
        now = datetime.now(timezone.utc).isoformat()

        def create(tx):
            session = tx.get(SessionRecord, ())
            if session is None:
                tx.insert(
                    SessionRecord,
                    {
                        "title": facts.title or self.session_id,
                        "workspace": facts.workspace_root,
                        "created_at": now,
                        "updated_at": now,
                        "thread_count": 0,
                        "last_interaction_at": "",
                    },
                )
            added = 0
            for thread_id, thread_facts in reversed(lineage):
                if tx.get(ThreadRecord, (thread_id,)) is not None:
                    continue
                tx.insert(ThreadRecord, {
                    "thread_id": thread_id,
                    "created_at": now,
                    **_thread_attributes(thread_facts),
                })
                added += 1
            if added:
                count = session["thread_count"] if session is not None else 0
                tx.update(SessionRecord, (), {"thread_count": count + added})

        await run_file_io(domain.write, create)
        if publish:
            await self.session.publish(self.session_id)
        self._ensured = True
