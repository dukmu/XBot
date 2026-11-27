"""Process-level durable Workspace registry."""

import asyncio
from datetime import datetime, timezone
from pathlib import Path

from XBotv2.workspaces.impl.storage import WorkspaceStorage
from XBotv2.workspaces.api.contracts import (
    WorkspaceListing,
    WorkspaceSessionPage,
    WorkspaceSessionNotFound,
    WorkspaceResourceChanged,
    WorkspaceResourceRemoved,
    WorkspaceOrderChanged,
    WorkspaceSessionOrderChanged,
    ArchivedSessionsChanged,
    WORKSPACE_RESOURCE_CHANGED,
    WORKSPACE_RESOURCE_REMOVED,
    WORKSPACE_ORDER_CHANGED,
    WORKSPACE_SESSION_ORDER_CHANGED,
    ARCHIVED_SESSIONS_CHANGED,
)
from XBotv2.core.api.runtime_logging import DEFAULT_RUNTIME_LOG
from XBotv2.core.api.errors import OperationError


def _now():
    return datetime.now(timezone.utc).isoformat()


def _limit(limit):
    if not 1 <= limit <= 100:
        raise ValueError("limit must be between 1 and 100")


class WorkspaceRegistry:
    def __init__(self, store, sessions, events, runtime_log=DEFAULT_RUNTIME_LOG):
        self._storage = WorkspaceStorage(store)
        self._sessions = sessions
        self._events = events
        self._log = runtime_log.bind("workspaces")
        self._lock = asyncio.Lock()
        self._catalog_lock = asyncio.Lock()

    async def sync_catalog(self) -> None:
        while True:
            async with self._catalog_lock:
                after = await self._storage.catalog_revision()
                changes = await self._sessions.catalog_changes(after)
                if not changes:
                    return
                result = await self._storage.apply_catalog(after, changes, _now())
                if result is None:
                    continue
            views, removed_archives = result
            for view in views:
                await self._events.emit(WORKSPACE_RESOURCE_CHANGED, WorkspaceResourceChanged(view))
            for session_id in removed_archives:
                await self._events.emit(
                    ARCHIVED_SESSIONS_CHANGED, ArchivedSessionsChanged(session_id, False)
                )

    async def sync_on_session_event(self) -> None:
        try:
            await self.sync_catalog()
        except OperationError as error:
            self._log.warning("workspaces.catalog_sync.deferred", code=error.code, error=str(error))

    async def list(self, *, limit=100, cursor=None):
        _limit(limit)
        await self.sync_catalog()
        rows, next_cursor, previous_cursor = await self._storage.page("workspace", limit, cursor)
        return WorkspaceListing(
            items=rows,
            next_cursor=next_cursor,
            previous_cursor=previous_cursor,
        )

    async def _session_page(self, kind, limit, cursor, workspace_id=None):
        _limit(limit)
        await self.sync_catalog()
        rows, next_cursor, previous_cursor = await self._storage.page(
            kind, limit, cursor, workspace_id
        )
        summaries = []
        workspace_path = (await self._workspace(workspace_id)).path if kind == "member" else None
        for session_id in rows:
            try:
                summary = await self._sessions.catalog_summary(session_id)
            except (FileNotFoundError, LookupError):
                continue
            if (
                kind == "member"
                and not summary.unreadable
                and summary.workspace_root != workspace_path
            ):
                continue
            summaries.append(summary)
        archived = [s.session_id for s in summaries] if kind == "archived" else []
        return WorkspaceSessionPage(
            sessions=tuple(summaries),
            next_cursor=next_cursor,
            previous_cursor=previous_cursor,
            archived_session_ids=tuple(archived),
        )

    async def list_sessions(self, workspace_id, *, limit=100, cursor=None):
        return await self._session_page("member", limit, cursor, workspace_id)

    async def list_archived(self, *, limit=100, cursor=None):
        return await self._session_page("archived", limit, cursor)

    async def _workspace(self, workspace_id):
        return await self._storage.view(workspace_id)

    async def create(self, path):
        resolved = Path(path).expanduser().resolve()
        if not resolved.is_dir():
            raise ValueError("Workspace path must be an existing directory")
        return await self._register(resolved)

    async def ensure(self, path):
        _, created = await self._register(path)
        return created

    async def _register(self, path):
        path = str(Path(path).expanduser().resolve())
        now = _now()
        async with self._lock:
            view, created = await self._storage.register(path, now)
        if created:
            await self._events.emit(WORKSPACE_RESOURCE_CHANGED, WorkspaceResourceChanged(view))
        return view, created

    async def rename(self, workspace_id, title):
        title = title.strip()
        if not title:
            raise ValueError("Workspace title must be non-empty")
        async with self._lock:
            view = await self._storage.rename(workspace_id, title, _now())
        await self._events.emit(WORKSPACE_RESOURCE_CHANGED, WorkspaceResourceChanged(view))
        return view

    async def delete(self, workspace_id):
        await self.sync_catalog()
        async with self._lock:
            found = await self._storage.delete(workspace_id)
        if found:
            await self._events.emit(
                WORKSPACE_RESOURCE_REMOVED, WorkspaceResourceRemoved(workspace_id)
            )
        return found

    async def insert_before(self, workspace_id, before_workspace_id):
        async with self._lock:
            changed = await self._storage.move_workspace(workspace_id, before_workspace_id)
        if changed:
            await self._events.emit(
                WORKSPACE_ORDER_CHANGED, WorkspaceOrderChanged(workspace_id, before_workspace_id)
            )

    async def insert_session_before(self, workspace_id, session_id, before_session_id):
        await self.sync_catalog()
        async with self._lock:
            changed, view = await self._storage.move_session(
                workspace_id, session_id, before_session_id
            )
        if changed:
            await self._events.emit(
                WORKSPACE_SESSION_ORDER_CHANGED,
                WorkspaceSessionOrderChanged(workspace_id, session_id, before_session_id),
            )
        return view

    async def set_archived(self, session_id, archived):
        while True:
            await self.sync_catalog()
            revision = await self._storage.catalog_revision()
            if not self._sessions.session_exists(session_id):
                raise WorkspaceSessionNotFound(f"Session {session_id!r} was not found")
            async with self._lock:
                result = await self._storage.set_archived(session_id, archived, revision)
            if result is not None:
                changed, view = result
                break
        if changed:
            if view is not None:
                await self._events.emit(WORKSPACE_RESOURCE_CHANGED, WorkspaceResourceChanged(view))
            await self._events.emit(
                ARCHIVED_SESSIONS_CHANGED, ArchivedSessionsChanged(session_id, archived)
            )
