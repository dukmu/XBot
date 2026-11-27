"""Workspace preferences and their indexed session membership projection."""

from __future__ import annotations

import base64
import json
from collections import Counter
from pathlib import Path
from uuid import uuid4

from XBotv2.core.api.file_io import run_file_io
from XBotv2.persistence.api.contracts import (
    Field,
    Index,
    Model,
    OwnerSchema,
    PageRequest,
    Query,
    Reference,
    ScopedStore,
    ValueType,
)
from XBotv2.session.api.contracts import SessionCatalogChange
from XBotv2.workspaces.api.contracts import (
    WorkspaceNotFound,
    WorkspaceSessionMoveInvalid,
    WorkspaceView,
)

_ORDINAL = Field("ordinal", ValueType.INT)
_ID = Field("id", ValueType.TEXT)
_SESSION = Field("session_id", ValueType.TEXT)
_WORKSPACE = Field("workspace_id", ValueType.TEXT)
_COUNT = Field("session_count", ValueType.INT)
_VISIBLE = Field("visible", ValueType.BOOL)
_ITEM_FIELDS = (
    _ID,
    Field("path", ValueType.TEXT),
    Field("title", ValueType.TEXT),
    Field("created_at", ValueType.TEXT),
    Field("updated_at", ValueType.TEXT),
    _ORDINAL,
    _COUNT,
)
_ITEM = Model(
    "workspaces",
    "global",
    (*_ITEM_FIELDS, _VISIBLE),
    ("id",),
    indexes=(
        Index(("path",), unique=True),
        Index(("visible", "ordinal", "id")),
        Index(("visible", "title")),
    ),
)
_MEMBER = Model(
    "membership",
    "global",
    (_SESSION, _WORKSPACE, _ORDINAL),
    ("session_id",),
    indexes=(Index(("workspace_id", "ordinal", "session_id")),),
    references=(Reference(("workspace_id",), _ITEM.name),),
)
_ARCHIVE = Model(
    "archives",
    "global",
    (_SESSION, _ORDINAL),
    ("session_id",),
    indexes=(Index(("ordinal", "session_id")),),
)
_CHECKPOINT = Model(
    "catalog_checkpoint", "global", (_ID, Field("revision", ValueType.INT)), ("id",)
)
_CHECKPOINT_KEY = ("sessions",)
_VIEW_FIELDS = _ITEM_FIELDS
_UNARCHIVED = "NOT EXISTS (SELECT 1 FROM archives a WHERE a.session_id=m.session_id)"
_VIEW_SQL = "SELECT w.id, w.path, w.title, w.created_at, w.updated_at, w.ordinal, w.session_count FROM workspaces w"
_VIEW = Query(
    "workspace_view", "global", _VIEW_SQL + " WHERE w.visible=1 AND w.id=:id", _VIEW_FIELDS
)
_BY_PATH = Query(
    "workspace_by_path",
    "global",
    "SELECT id, visible FROM workspaces WHERE path=:path",
    (_ID, _VISIBLE),
)
_DUPLICATE_TITLE = Query(
    "duplicate_title",
    "global",
    "SELECT id FROM workspaces WHERE visible=1 AND title=:title AND id<>:id LIMIT 1",
    (_ID,),
)
_PAGE_SPECS = {
    "workspace": (_VIEW_SQL, "w", "id", _VIEW_FIELDS, "w.visible=1"),
    "member": (
        "SELECT m.ordinal, m.session_id FROM membership m",
        "m",
        "session_id",
        (_ORDINAL, _SESSION),
        "m.workspace_id=:workspace AND " + _UNARCHIVED,
    ),
    "archived": (
        "SELECT a.ordinal, a.session_id FROM archives a",
        "a",
        "session_id",
        (_ORDINAL, _SESSION),
        "1",
    ),
}
_PAGES = {
    (kind, backwards): Query(
        f"{kind}_{'previous' if backwards else 'next'}",
        "global",
        f"{base} WHERE {constraint} AND "
        f"(({alias}.ordinal, {alias}.{identity}) {'<' if backwards else '>'} (:ordinal, :id) "
        f"OR (:inclusive AND ({alias}.ordinal, {alias}.{identity})=(:ordinal, :id)))",
        fields,
        order=("ordinal", identity),
        descending=backwards,
    )
    for kind, (base, alias, identity, fields, constraint) in _PAGE_SPECS.items()
    for backwards in (False, True)
}
_MEMBER_SCOPE = " WHERE workspace_id=:workspace"
_ORDINAL_SCOPE = {_MEMBER: _MEMBER_SCOPE, _ITEM: " WHERE visible=1"}
_EXTREMES = {
    (model, maximum): Query(
        f"{model.name}_{'max' if maximum else 'min'}",
        "global",
        f"SELECT {('max' if maximum else 'min')}(ordinal) AS ordinal FROM {model.name}"
        + _ORDINAL_SCOPE.get(model, ""),
        (Field("ordinal", ValueType.INT, nullable=True),),
    )
    for model in (_ITEM, _MEMBER, _ARCHIVE)
    for maximum in (True, False)
}
_SHIFT = {
    (model, backwards): Query(
        f"{model.name}_shift_{'earlier' if backwards else 'later'}",
        "global",
        f"SELECT {identity}, ordinal FROM {model.name}"
        + _ORDINAL_SCOPE[model]
        + " AND "
        + (
            "ordinal>=:target AND ordinal<:source"
            if backwards
            else "ordinal>:source AND ordinal<=:target"
        ),
        (Field(identity, ValueType.TEXT), _ORDINAL),
        order=("ordinal", identity),
        descending=backwards,
    )
    for model, identity in ((_ITEM, "id"), (_MEMBER, "session_id"))
    for backwards in (False, True)
}
SCHEMA = OwnerSchema(
    "workspaces",
    1,
    (_ITEM, _MEMBER, _ARCHIVE, _CHECKPOINT),
    (_VIEW, _BY_PATH, _DUPLICATE_TITLE, *_PAGES.values(), *_EXTREMES.values(), *_SHIFT.values()),
)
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
    row = tx.one(_VIEW, {"id": identity})
    if row is None:
        raise WorkspaceNotFound(identity)
    return _view(row)


def _extreme(tx, model, maximum, workspace=None, default=0):
    params = {"workspace": workspace} if model == _MEMBER else {}
    value = tx.one(_EXTREMES[model, maximum], params)["ordinal"]
    return value if value is not None else default


class WorkspaceStorage:
    def __init__(self, store: ScopedStore) -> None:
        self._store = store

    async def view(self, identity: str) -> WorkspaceView:
        return await run_file_io(self._store.read, lambda tx: _require_view(tx, identity))

    async def page(self, kind, limit, cursor=None, workspace_id=None):
        position = _decode(cursor) if cursor is not None else None
        backwards = bool(position and position[2].startswith("previous"))
        query = _PAGES[kind, backwards]
        identity = "id" if kind == "workspace" else "session_id"
        boundary = {
            "ordinal": position[0] if position else -(2**63),
            "id": position[1] if position else "",
            "inclusive": bool(position and position[2].endswith("_inclusive")),
        }
        if kind == "member":
            boundary["workspace"] = workspace_id

        def read(tx):
            if kind == "member":
                _require_view(tx, workspace_id)
            page = tx.page(query, boundary, PageRequest(limit, _PAGE_BYTES))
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
        row = tx.one(_BY_PATH, {"path": path})
        if row is not None:
            identity = row["id"]
            restored = show and not row["visible"]
            if restored:
                tx.update(
                    _ITEM,
                    (identity,),
                    {
                        "visible": True,
                        "updated_at": now,
                        "ordinal": _extreme(tx, _ITEM, True, default=-1) + 1,
                    },
                )
            return identity, restored
        identity = f"ws_{uuid4().hex[:12]}"
        tx.insert(
            _ITEM,
            {
                "id": identity,
                "path": path,
                "title": Path(path).name or path,
                "created_at": now,
                "updated_at": now,
                "ordinal": _extreme(tx, _ITEM, True, default=-1) + 1,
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
        row = tx.get(_CHECKPOINT, _CHECKPOINT_KEY)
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
                member = tx.get(_MEMBER, key)
                unarchived = tx.get(_ARCHIVE, key) is None
                if change.workspace_root is None:
                    if member is not None:
                        tx.delete(_MEMBER, key)
                        touched.add(member["workspace_id"])
                        counts[member["workspace_id"]] -= int(unarchived)
                    if tx.delete(_ARCHIVE, key) == "changed":
                        removed_archives.append(change.session_id)
                    continue

                workspace_id, _ = self._ensure_workspace(tx, change.workspace_root, now)
                if member is not None and member["workspace_id"] == workspace_id:
                    continue
                values = {
                    "workspace_id": workspace_id,
                    "ordinal": _extreme(tx, _MEMBER, False, workspace_id, 1) - 1,
                }
                if member is None:
                    tx.insert(_MEMBER, {"session_id": change.session_id, **values})
                else:
                    tx.update(_MEMBER, key, values)
                    touched.add(member["workspace_id"])
                    counts[member["workspace_id"]] -= int(unarchived)
                touched.add(workspace_id)
                counts[workspace_id] += int(unarchived)

            revision = changes[-1].revision
            if after:
                tx.update(_CHECKPOINT, _CHECKPOINT_KEY, {"revision": revision})
            else:
                tx.insert(_CHECKPOINT, {"id": _CHECKPOINT_KEY[0], "revision": revision})
            views = []
            for identity in sorted(touched):
                row = tx.get(_ITEM, (identity,))
                tx.update(
                    _ITEM,
                    (identity,),
                    {"updated_at": now, "session_count": row["session_count"] + counts[identity]},
                )
                if row["visible"]:
                    views.append(_require_view(tx, identity))
            return tuple(views), removed_archives

        return await run_file_io(self._store.write, write)

    async def rename(self, identity: str, title: str, now: str) -> WorkspaceView:
        def write(tx):
            if tx.one(_DUPLICATE_TITLE, {"title": title, "id": identity}) is not None:
                raise ValueError(f"Workspace title {title!r} is already in use")
            if (
                tx.update(
                    _ITEM, (identity,), {"title": title, "updated_at": now}, {"visible": True}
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
                tx.update(_ITEM, (identity,), {"visible": False}, {"visible": True}) == "changed"
            ),
        )

    async def set_archived(self, session_id: str, archived: bool, revision: int):
        def write(tx):
            if self._checkpoint(tx) != revision:
                return None
            member = tx.get(_MEMBER, (session_id,))
            present = tx.get(_ARCHIVE, (session_id,)) is not None
            if present == archived:
                return False, None
            if archived:
                tx.insert(
                    _ARCHIVE,
                    {
                        "session_id": session_id,
                        "ordinal": _extreme(tx, _ARCHIVE, True, default=-1) + 1,
                    },
                )
            else:
                tx.delete(_ARCHIVE, (session_id,))
            if member is None:
                return True, None
            key = (member["workspace_id"],)
            row = tx.get(_ITEM, key)
            tx.update(_ITEM, key, {"session_count": row["session_count"] + (-1 if archived else 1)})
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
            query = _SHIFT[model, backwards]
            params = {"target": target, "source": source_pos}
            if workspace is not None:
                params["workspace"] = workspace
            key = "id" if model == _ITEM else "session_id"
            cursor = None
            while True:
                page = tx.page(query, params, PageRequest(128, _PAGE_BYTES, cursor))
                for row in page.rows:
                    tx.update(
                        model, (row[key],), {"ordinal": row["ordinal"] + (1 if backwards else -1)}
                    )
                if page.next is None:
                    break
                cursor = page.next
            tx.update(model, (identity,), {"ordinal": target})
            return True, _require_view(tx, workspace) if workspace is not None else None

        return await run_file_io(self._store.write, write)

    async def move_workspace(self, identity: str, before: str | None) -> bool:
        changed, _ = await self.move(_ITEM, identity, before)
        return changed

    async def move_session(self, workspace: str, identity: str, before: str | None):
        return await self.move(_MEMBER, identity, before, workspace)
