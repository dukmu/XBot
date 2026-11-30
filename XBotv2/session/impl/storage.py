"""Session-owned identity, directory and thread relationship records."""

from __future__ import annotations

import json
import weakref
from collections.abc import Collection
from datetime import datetime, timezone
from pathlib import Path

from XBotv2.core.api.errors import OperationError
from XBotv2.persistence.api.contracts import (
    Field,
    Global,
    Index,
    Model,
    OwnerSchema,
    PageRequest,
    Query,
    SessionScope,
    ValueType,
    Store,
)
from XBotv2.persistence.api.copy import copy_records, select_records
from XBotv2.core.api.file_io import run_file_io
from XBotv2.session.api.contracts import SessionCatalogChange
from XBotv2.session.api.storage import ThreadFacts


def text(name):
    return Field(name, ValueType.TEXT)


SESSION = Model(
    "sessions",
    "session",
    (
        *map(text, ("id", "title", "workspace", "created_at", "updated_at")),
        Field("thread_count", ValueType.INT),
    ),
    ("id",),
    (
        Index(("id",), unique=True, across_scopes=True),
        Index(("workspace", "id"), across_scopes=True),
    ),
)
_REVISION = Field("revision", ValueType.INT)
_CATALOG_STATE = Model(
    "catalog_state",
    "global",
    (text("id"), text("phase"), _REVISION),
    ("id",),
    (
        Index(("id",), unique=True, across_scopes=True),
        Index(("phase", "id")),
        Index(("revision",), across_scopes=True),
    ),
)
THREAD = Model(
    "threads",
    "session",
    tuple(map(text, ("thread_id", "parent_thread_id", "agent_ref", "selection", "created_at"))),
    ("thread_id",),
    (Index(("parent_thread_id", "thread_id")),),
)
CATALOG_FIELDS = (*SESSION.fields, Field("published", ValueType.BOOL))
CATALOG = {
    (direction == "backward", scoped, inclusive): Query(
        "catalog_"
        + direction
        + ("_workspace" if scoped else "")
        + ("_inclusive" if inclusive else ""),
        "global",
        "SELECT s.id, s.title, s.workspace, s.created_at, s.updated_at, s.thread_count, "
        "1 AS published FROM sessions s "
        "JOIN catalog_state c ON c.id=s.id WHERE c.phase='published'"
        + (" AND s.workspace=:workspace" if scoped else "")
        + f" AND s.id {op}{'=' if inclusive else ''} :boundary",
        CATALOG_FIELDS,
        ("id",),
        descending=direction == "backward",
        all_scopes=True,
    )
    for direction, op in (("forward", ">"), ("backward", "<"))
    for scoped in (False, True)
    for inclusive in (False, True)
}
UNPUBLISHED = Query(
    "unpublished_sessions",
    "global",
    "SELECT id FROM catalog_state WHERE phase=:phase AND id>:after",
    (text("id"),),
    order=("id",),
)
_CATALOG_ROW = Query(
    "catalog_row",
    "global",
    "SELECT s.id, s.title, s.workspace, s.created_at, s.updated_at, s.thread_count, "
    "c.phase='published' AS published FROM catalog_state c JOIN sessions s ON s.id=c.id "
    "WHERE c.id=:id",
    CATALOG_FIELDS,
    all_scopes=True,
)
_CATALOG_CHANGES = Query(
    "catalog_changes",
    "global",
    "SELECT c.id, c.revision, s.workspace FROM catalog_state c "
    "LEFT JOIN sessions s ON c.phase='published' AND s.id=c.id WHERE c.revision>:after",
    (text("id"), _REVISION, Field("workspace", ValueType.TEXT, nullable=True)),
    order=("revision",),
    all_scopes=True,
)
_CATALOG_HEAD = Query(
    "catalog_head",
    "global",
    "SELECT coalesce(max(revision), 0) AS revision FROM catalog_state",
    (_REVISION,),
)
THREAD_FIELDS = (text("thread_id"),)
THREAD_PAGES = {
    (descending, inclusive, filter_name): Query(
        f"threads_{'backward' if descending else 'forward'}_{int(inclusive)}_{filter_name}",
        "session",
        f"SELECT thread_id FROM threads WHERE thread_id {operator}{'=' if inclusive else ''} :boundary"
        + condition,
        THREAD_FIELDS,
        ("thread_id",),
        descending=descending,
    )
    for descending, operator in ((False, ">"), (True, "<"))
    for inclusive in (False, True)
    for filter_name, condition in (
        ("all", ""),
        ("parent", " AND parent_thread_id=:parent"),
        ("children", " AND parent_thread_id!=''"),
    )
}
COPY_THREAD = select_records(THREAD)
SCHEMA = OwnerSchema(
    "session",
    1,
    (SESSION, THREAD, _CATALOG_STATE),
    (
        *CATALOG.values(),
        *THREAD_PAGES.values(),
        COPY_THREAD,
        UNPUBLISHED,
        _CATALOG_ROW,
        _CATALOG_CHANGES,
        _CATALOG_HEAD,
    ),
)


def read_saved_workspace(store: Store, session_id: str) -> Path | None:
    """Read a published session's workspace before local CLI boot."""
    row = store.bind(SCHEMA).at(Global()).read(
        lambda tx: tx.one(_CATALOG_ROW, {"id": session_id})
    )
    return Path(row["workspace"]) if row and row["published"] and row["workspace"] else None


class SessionRepository:
    def __init__(self, backend):
        self.backend = backend
        self._domain = backend.bind(SCHEMA)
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
        state = self._catalog.read(lambda tx: tx.get(_CATALOG_STATE, (session_id,)))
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
            self._catalog.read, lambda tx: tx.one(_CATALOG_ROW, {"id": session_id})
        )

    async def catalog(self, boundary, limit, backwards=False, inclusive=False, workspace=None):
        query = CATALOG[backwards, workspace is not None, inclusive]
        params = {"boundary": boundary}
        if workspace is not None:
            params["workspace"] = workspace

        page = await run_file_io(
            self._catalog.read,
            lambda tx: tx.page(query, params, PageRequest(limit, 1024 * 1024)),
        )
        return page.rows

    async def unpublished(self, after: str) -> tuple[str, ...]:
        def read(tx):
            return tuple(
                sorted(
                    row["id"]
                    for phase in ("staged", "discarding")
                    for row in tx.page(
                        UNPUBLISHED, {"phase": phase, "after": after}, PageRequest(32, 8192)
                    ).rows
                )[:32]
            )

        return await run_file_io(self._catalog.read, read)

    async def catalog_changes(self, after: int, limit: int) -> tuple[SessionCatalogChange, ...]:
        page = await run_file_io(
            self._catalog.read,
            lambda tx: tx.page(_CATALOG_CHANGES, {"after": after}, PageRequest(limit, 1024 * 1024)),
        )
        return tuple(
            SessionCatalogChange(row["revision"], row["id"], row["workspace"]) for row in page.rows
        )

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
        params = {"boundary": after}
        if parent_thread_id is not None:
            filter_name = "parent"
            params["parent"] = parent_thread_id
        else:
            filter_name = "children" if kind == "subagent" else "all"
        query = THREAD_PAGES[backwards, inclusive, filter_name]
        page = await run_file_io(
            self.domain(session_id).read,
            lambda tx: tx.page(query, params, PageRequest(limit, 1024 * 1024)),
        )
        return tuple((row["thread_id"],) for row in page.rows)

    async def has_thread(self, session_id, thread_id):
        def read():
            if not self.exists(session_id):
                return False
            try:
                return (
                    self.domain(session_id).read(lambda tx: tx.get(THREAD, (thread_id,)))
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
                    lambda tx: sum(tx.get(THREAD, (identity,)) is None for identity in thread_ids)
                )
            except OperationError as error:
                if error.code != "scope_conflict":
                    raise
                return len(thread_ids)

        return await run_file_io(read)

    async def stage_fork(self, source_id: str, target_id: str) -> None:
        source = self.domain(source_id)
        target = self.domain(target_id)
        row = await run_file_io(source.read, lambda tx: tx.get(SESSION, (source_id,)))
        if row is None or not await run_file_io(self.exists, source_id):
            raise LookupError(source_id)
        await self.stage(target_id)
        now = datetime.now(timezone.utc).isoformat()
        await run_file_io(
            target.write,
            lambda tx: tx.insert(
                SESSION,
                {
                    **row,
                    "id": target_id,
                    "created_at": now,
                    "updated_at": now,
                },
            ),
        )
        await copy_records(source, target, ((THREAD, COPY_THREAD),))

    async def stage(self, session_id: str) -> None:
        self._require_catalog_lease(session_id)

        def write(tx):
            state = tx.get(_CATALOG_STATE, (session_id,))
            if state is None:
                tx.insert(_CATALOG_STATE, {"id": session_id, "phase": "staged", "revision": 0})
            elif state["phase"] not in {"staged", "published"}:
                raise OperationError("session_unavailable", "The session is being discarded.")

        await run_file_io(self._catalog.write, write)

    def _require_catalog_lease(self, session_id: str) -> None:
        if self.lease(session_id) is None:
            raise RuntimeError("Session catalog changes require a session write lease")

    async def _transition(self, session_id, source, target, *, visible=False) -> None:
        def write(tx):
            key = (session_id,)
            state = tx.get(_CATALOG_STATE, key)
            if state is None or state["phase"] != source:
                return
            if target == "published" and tx.one(_CATALOG_ROW, {"id": session_id}) is None:
                raise RuntimeError("Session metadata must be saved before publication")
            values = {"phase": target}
            if visible:
                values["revision"] = tx.one(_CATALOG_HEAD, {})["revision"] + 1
            tx.update(_CATALOG_STATE, key, values)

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
            state = tx.get(_CATALOG_STATE, key)
            if state is None:
                return
            if state["phase"] == "staged":
                tx.delete(_CATALOG_STATE, key)
            elif state["phase"] == "discarding":
                tx.update(_CATALOG_STATE, key, {"phase": "removed"})

        await run_file_io(self._catalog.write, write)

    async def needs_discard(self, session_id: str) -> bool:
        state = await run_file_io(
            self._catalog.read, lambda tx: tx.get(_CATALOG_STATE, (session_id,))
        )
        return state is not None and state["phase"] in {"staged", "discarding"}

    async def stage_import(self, session_id: str, thread_id: str, facts: ThreadFacts) -> None:
        await self.stage(session_id)
        data = self.domain(session_id)
        now = datetime.now(timezone.utc).isoformat()

        def write(tx):
            tx.insert(
                SESSION,
                {
                    "id": session_id,
                    "title": facts.title or session_id,
                    "workspace": facts.workspace_root,
                    "created_at": now,
                    "updated_at": now,
                    "thread_count": 1,
                },
            )
            tx.insert(
                THREAD,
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
            row = tx.get(SESSION, (session_id,))
            if row is None or row["workspace"] != previous:
                raise OperationError("workspace_conflict", "The session workspace changed. Reopen the session.")
            tx.update(SESSION, (session_id,), {
                "workspace": str(target), "updated_at": datetime.now(timezone.utc).isoformat(),
            })

        await run_file_io(data.write, write)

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
                    SESSION,
                    (session_id,),
                    {"title": title, "updated_at": datetime.now(timezone.utc).isoformat()},
                ),
            )
        finally:
            if temporary:
                self.release(session_id, lease)


def _thread_attributes(facts: ThreadFacts) -> dict:
    selection = {
        key: getattr(facts, key)
        for key in ("provider_override", "model_override", "effort_override")
    }
    return {
        "parent_thread_id": facts.parent_thread_id,
        "agent_ref": facts.agent_ref,
        "selection": json.dumps(selection, separators=(",", ":")),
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
            lambda tx: (tx.get(THREAD, (self.thread_id,)), tx.get(SESSION, (self.session_id,))),
        )
        if thread is None or session is None:
            return self.pending
        return ThreadFacts(
            agent_ref=thread["agent_ref"],
            parent_thread_id=thread["parent_thread_id"],
            workspace_root=session["workspace"],
            title=session["title"],
            **json.loads(thread["selection"]),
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
                data.write, lambda tx: tx.update(THREAD, (self.thread_id,), changes)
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
            if await run_file_io(domain.read, lambda tx: tx.get(THREAD, parent_key)):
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
            session_key = (self.session_id,)
            session = tx.get(SESSION, session_key)
            if session is None:
                tx.insert(
                    SESSION,
                    {
                        "id": self.session_id,
                        "title": facts.title or self.session_id,
                        "workspace": facts.workspace_root,
                        "created_at": now,
                        "updated_at": now,
                        "thread_count": 0,
                    },
                )
            added = 0
            for thread_id, thread_facts in reversed(lineage):
                if tx.get(THREAD, (thread_id,)) is not None:
                    continue
                tx.insert(THREAD, {
                    "thread_id": thread_id,
                    "created_at": now,
                    **_thread_attributes(thread_facts),
                })
                added += 1
            if added:
                count = session["thread_count"] if session is not None else 0
                tx.update(SESSION, session_key, {"thread_count": count + added})

        await run_file_io(domain.write, create)
        if publish:
            await self.session.publish(self.session_id)
        self._ensured = True
