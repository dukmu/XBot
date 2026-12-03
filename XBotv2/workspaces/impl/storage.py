"""Workspace preferences and their indexed session membership projection."""

from __future__ import annotations

import base64
import json
from collections import Counter
from pathlib import Path
from uuid import uuid4

from peewee import BooleanField, CompositeKey, IntegerField, TextField, Tuple, fn

from XBotv2.core.api.file_io import run_file_io
from XBotv2.persistence.api.contracts import PageRequest
from XBotv2.persistence.api.orm import Record, Repository, scoped_reference
from XBotv2.session.api.contracts import SessionCatalogChange
from XBotv2.workspaces.api.contracts import (
    WorkspaceNotFound,
    WorkspaceSessionMoveInvalid,
    WorkspaceView,
)


class WorkspaceRecord(Record):
    id = TextField()
    path = TextField()
    title = TextField()
    created_at = TextField()
    updated_at = TextField()
    ordinal = IntegerField()
    session_count = IntegerField()
    visible = BooleanField()

    class Meta:
        table_name = "data:workspaces:workspaces"
        scope_level = "global"
        without_rowid = True
        primary_key = CompositeKey("scope", "id")
        indexes = (
            (("scope", "path"), True),
            (("scope", "visible", "ordinal", "id"), False),
            (("scope", "visible", "title"), False),
        )


class WorkspaceMember(Record):
    session_id = TextField()
    workspace_id = TextField()
    ordinal = IntegerField()

    class Meta:
        table_name = "data:workspaces:membership"
        scope_level = "global"
        without_rowid = True
        primary_key = CompositeKey("scope", "session_id")
        indexes = ((("scope", "workspace_id", "ordinal", "session_id"), False),)
        constraints = (scoped_reference(("workspace_id",), WorkspaceRecord),)


class WorkspaceArchive(Record):
    session_id = TextField()
    ordinal = IntegerField()

    class Meta:
        table_name = "data:workspaces:archives"
        scope_level = "global"
        without_rowid = True
        primary_key = CompositeKey("scope", "session_id")
        indexes = ((("scope", "ordinal", "session_id"), False),)


class CatalogCheckpoint(Record):
    revision = IntegerField()

    class Meta:
        table_name = "data:workspaces:catalog_checkpoint"
        scope_level = "global"
        without_rowid = True
        primary_key = CompositeKey("scope")


MODELS = (WorkspaceRecord, WorkspaceMember, WorkspaceArchive, CatalogCheckpoint)
_PAGE_BYTES = 2 * 1024 * 1024


def _cursor(ordinal, identity, direction):
    return base64.urlsafe_b64encode(json.dumps([ordinal, identity, direction]).encode()).decode()


def _decode(cursor):
    try:
        value = json.loads(base64.urlsafe_b64decode(cursor.encode()))
        if (
            not isinstance(value, list)
            or len(value) != 3
            or type(value[0]) is not int
            or not isinstance(value[1], str)
            or value[2] not in ("next", "previous", "next_inclusive", "previous_inclusive")
        ):
            raise ValueError
        return value
    except (ValueError, TypeError, UnicodeError) as exc:
        raise ValueError("Invalid workspace page cursor") from exc


def _view(row) -> WorkspaceView:
    return WorkspaceView(
        workspace_id=row["id"],
        path=row["path"],
        title=row["title"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        session_count=row["session_count"],
    )


def _require_view(tx, identity):
    row = tx.get(WorkspaceRecord, (identity,))
    if row is None or not row["visible"]:
        raise WorkspaceNotFound(identity)
    return _view(row)


def _order_scope(query, rows, model, workspace):
    if model is WorkspaceMember:
        return query.where(rows.c.workspace_id == workspace)
    if model is WorkspaceRecord:
        return query.where(rows.c.visible == 1)
    return query


def _extreme(tx, model, maximum, workspace=None, default=0):
    rows = tx.relation(model)
    extreme = (fn.MAX if maximum else fn.MIN)(rows.c.ordinal).alias("ordinal")
    result = tx.one(_order_scope(rows.select_from(extreme), rows, model, workspace))["ordinal"]
    return result if result is not None else default


def _catalog_query(tx, kind, workspace, position, backwards):
    if kind == "workspace":
        rows = tx.relation(WorkspaceRecord)
        identity = rows.c.id
        fields = ("id", "path", "title", "created_at", "updated_at", "ordinal", "session_count")
        query = rows.select_from(*(getattr(rows.c, field) for field in fields)).where(rows.c.visible == 1)
    elif kind == "member":
        _require_view(tx, workspace)
        rows, archived = tx.relation(WorkspaceMember), tx.relation(WorkspaceArchive)
        identity = rows.c.session_id
        query = rows.select_from(rows.c.ordinal, identity).where(
            (rows.c.workspace_id == workspace)
            & ~fn.EXISTS(archived.select_from(archived.c.session_id).where(archived.c.session_id == identity))
        )
    else:
        rows = tx.relation(WorkspaceArchive)
        identity = rows.c.session_id
        query = rows.select_from(rows.c.ordinal, identity)
    if position is not None:
        key, bound = Tuple(rows.c.ordinal, identity), Tuple(position[0], position[1])
        lower = backwards
        inclusive = position[2].endswith("_inclusive")
        if lower:
            query = query.where(key <= bound if inclusive else key < bound)
        else:
            query = query.where(key >= bound if inclusive else key > bound)
    return query


class WorkspaceStorage:
    def __init__(self, store: Repository) -> None:
        self._store = store

    async def view(self, identity: str) -> WorkspaceView:
        return await run_file_io(self._store.read, lambda tx: _require_view(tx, identity))

    async def page(self, kind, limit, cursor=None, workspace_id=None):
        position = _decode(cursor) if cursor is not None else None
        backwards = bool(position and position[2].startswith("previous"))
        identity = "id" if kind == "workspace" else "session_id"

        def read(tx):
            query = _catalog_query(tx, kind, workspace_id, position, backwards)
            page = tx.page(query, PageRequest(limit, _PAGE_BYTES), order=("ordinal", identity), descending=backwards)
            rows = page.rows[::-1] if backwards else page.rows
            if not rows:
                if position:
                    direction = "next_inclusive" if backwards else "previous_inclusive"
                    adjacent = _cursor(*position[:2], direction)
                    return (), adjacent if backwards else None, None if backwards else adjacent
                return (), None, None
            first, last = rows[0], rows[-1]
            previous = (
                _cursor(first["ordinal"], first[identity], "previous")
                if (page.next if backwards else position)
                else None
            )
            next_cursor = (
                _cursor(last["ordinal"], last[identity], "next")
                if (position if backwards else page.next)
                else None
            )
            items = tuple(_view(row) if kind == "workspace" else row[identity] for row in rows)
            return items, next_cursor, previous

        return await run_file_io(self._store.read, read)

    @staticmethod
    def _ensure_workspace(tx, path: str, now: str, *, show: bool = False) -> tuple[str, bool]:
        rows = tx.relation(WorkspaceRecord)
        row = tx.one(rows.select_from(rows.c.id, rows.c.visible).where(rows.c.path == path))
        if row is not None:
            identity = row["id"]
            restored = show and not row["visible"]
            if restored:
                tx.update(
                    WorkspaceRecord,
                    (identity,),
                    {
                        "visible": True,
                        "updated_at": now,
                        "ordinal": _extreme(tx, WorkspaceRecord, True, default=-1) + 1,
                    },
                )
            return identity, restored
        identity = f"ws_{uuid4().hex[:12]}"
        tx.insert(
            WorkspaceRecord,
            {
                "id": identity,
                "path": path,
                "title": Path(path).name or path,
                "created_at": now,
                "updated_at": now,
                "ordinal": _extreme(tx, WorkspaceRecord, True, default=-1) + 1,
                "session_count": 0,
                "visible": True,
            },
        )
        return identity, True

    async def register(self, path: str, now: str):
        def write(tx):
            identity, created = self._ensure_workspace(tx, path, now, show=True)
            return _require_view(tx, identity), created

        return await run_file_io(self._store.write, write)

    @staticmethod
    def _checkpoint(tx) -> int:
        row = tx.get(CatalogCheckpoint, ())
        return row["revision"] if row is not None else 0

    async def catalog_revision(self) -> int:
        return await run_file_io(self._store.read, self._checkpoint)

    async def apply_catalog(self, after: int, changes: tuple[SessionCatalogChange, ...], now: str):
        def write(tx):
            if self._checkpoint(tx) != after:
                return None
            touched = set()
            counts = Counter()
            removed_archives = []
            for change in changes:
                key = (change.session_id,)
                member = tx.get(WorkspaceMember, key)
                unarchived = tx.get(WorkspaceArchive, key) is None
                if change.workspace_root is None:
                    if member is not None:
                        tx.delete(WorkspaceMember, key)
                        touched.add(member["workspace_id"])
                        counts[member["workspace_id"]] -= int(unarchived)
                    if tx.delete(WorkspaceArchive, key) == "changed":
                        removed_archives.append(change.session_id)
                    continue

                workspace_id, _ = self._ensure_workspace(tx, change.workspace_root, now)
                if member is not None and member["workspace_id"] == workspace_id:
                    continue
                values = {
                    "workspace_id": workspace_id,
                    "ordinal": _extreme(tx, WorkspaceMember, False, workspace_id, 1) - 1,
                }
                if member is None:
                    tx.insert(WorkspaceMember, {"session_id": change.session_id, **values})
                else:
                    tx.update(WorkspaceMember, key, values)
                    touched.add(member["workspace_id"])
                    counts[member["workspace_id"]] -= int(unarchived)
                touched.add(workspace_id)
                counts[workspace_id] += int(unarchived)

            revision = changes[-1].revision
            tx.put(CatalogCheckpoint, {"revision": revision})
            views = []
            for identity in sorted(touched):
                row = tx.get(WorkspaceRecord, (identity,))
                tx.update(
                    WorkspaceRecord,
                    (identity,),
                    {"updated_at": now, "session_count": row["session_count"] + counts[identity]},
                )
                if row["visible"]:
                    views.append(_require_view(tx, identity))
            return tuple(views), removed_archives

        return await run_file_io(self._store.write, write)

    async def rename(self, identity: str, title: str, now: str) -> WorkspaceView:
        def write(tx):
            rows = tx.relation(WorkspaceRecord)
            conflict = rows.select_from(rows.c.id).where(
                (rows.c.visible == 1) & (rows.c.title == title) & (rows.c.id != identity)
            ).limit(1)
            if tx.one(conflict) is not None:
                raise ValueError(f"Workspace title {title!r} is already in use")
            if (
                tx.update(
                    WorkspaceRecord, (identity,), {"title": title, "updated_at": now}, {"visible": True}
                )
                != "changed"
            ):
                raise WorkspaceNotFound(identity)
            return _require_view(tx, identity)

        return await run_file_io(self._store.write, write)

    async def delete(self, identity: str) -> bool:
        return await run_file_io(
            self._store.write,
            lambda tx: (
                tx.update(WorkspaceRecord, (identity,), {"visible": False}, {"visible": True}) == "changed"
            ),
        )

    async def set_archived(self, session_id: str, archived: bool, revision: int):
        def write(tx):
            if self._checkpoint(tx) != revision:
                return None
            member = tx.get(WorkspaceMember, (session_id,))
            present = tx.get(WorkspaceArchive, (session_id,)) is not None
            if present == archived:
                return False, None
            if archived:
                tx.insert(
                    WorkspaceArchive,
                    {
                        "session_id": session_id,
                        "ordinal": _extreme(tx, WorkspaceArchive, True, default=-1) + 1,
                    },
                )
            else:
                tx.delete(WorkspaceArchive, (session_id,))
            if member is None:
                return True, None
            key = (member["workspace_id"],)
            row = tx.get(WorkspaceRecord, key)
            tx.update(WorkspaceRecord, key, {"session_count": row["session_count"] + (-1 if archived else 1)})
            return True, _require_view(tx, member["workspace_id"]) if row["visible"] else None

        return await run_file_io(self._store.write, write)

    async def move(self, model, identity, before, workspace=None):
        def write(tx):
            if workspace is not None:
                _require_view(tx, workspace)
            source = tx.get(model, (identity,))
            anchor = tx.get(model, (before,)) if before is not None else None
            for expected, found in ((identity, source), (before, anchor)):
                if expected is None:
                    continue
                if workspace is None:
                    if found is None or not found["visible"]:
                        raise WorkspaceNotFound(expected)
                elif found is None or found["workspace_id"] != workspace:
                    raise WorkspaceSessionMoveInvalid("Session or anchor is not in workspace")
            source_pos = source["ordinal"]
            target = _extreme(tx, model, True, workspace) if anchor is None else anchor["ordinal"]
            if before is not None and source_pos < target:
                target -= 1
            if before == identity or target == source_pos:
                return False, _require_view(tx, workspace) if workspace is not None else None
            backwards = target < source_pos
            key = "id" if model is WorkspaceRecord else "session_id"
            rows = tx.relation(model)
            query = _order_scope(rows.select_from(getattr(rows.c, key), rows.c.ordinal), rows, model, workspace)
            if backwards:
                query = query.where((rows.c.ordinal >= target) & (rows.c.ordinal < source_pos))
            else:
                query = query.where((rows.c.ordinal > source_pos) & (rows.c.ordinal <= target))
            for row in tx.scan(
                query, PageRequest(128, _PAGE_BYTES), order=("ordinal", key), descending=backwards,
            ):
                tx.update(model, (row[key],), {"ordinal": row["ordinal"] + (1 if backwards else -1)})
            tx.update(model, (identity,), {"ordinal": target})
            return True, _require_view(tx, workspace) if workspace is not None else None

        return await run_file_io(self._store.write, write)

    async def move_workspace(self, identity: str, before: str | None) -> bool:
        changed, _ = await self.move(WorkspaceRecord, identity, before)
        return changed

    async def move_session(self, workspace: str, identity: str, before: str | None):
        return await self.move(WorkspaceMember, identity, before, workspace)
