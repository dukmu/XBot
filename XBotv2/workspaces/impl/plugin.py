"""Provide the process Workspace registry through XCore dependencies."""

from __future__ import annotations

from pydantic import JsonValue
from xcore.api.context import Context
from XBotv2.persistence.api.contracts import Global, PERSISTENCE
from XBotv2.session.api.replay import REPLAY_POOL
from XBotv2.session.api.contracts import (
    SESSION_RESOURCE_CHANGED,
    SESSION_RESOURCE_REMOVED,
    SessionResourceChanged,
    SessionResourceRemoved,
)
from XBotv2.workspaces.impl.service import WorkspaceRegistry
from XBotv2.workspaces.impl.storage import SCHEMA
from XBotv2.workspaces.api.contracts import (
    WORKSPACES,
    WORKSPACE_EVENTS,
    WORKSPACE_DIRECTORIES,
    ARCHIVED_SESSIONS_CHANGED,
    WORKSPACE_ORDER_CHANGED,
    WORKSPACE_SESSION_ORDER_CHANGED,
    WORKSPACE_RESOURCE_CHANGED,
    WORKSPACE_RESOURCE_REMOVED,
)
from XBotv2.workspaces.api.events import WorkspaceCatalogChange
from XBotv2.workspaces.impl.events import WorkspaceEventStream
from XBotv2.workspaces.impl.directories import DirectoryBrowser
from XBotv2.workspaces.impl.protocol import build_router
from XBotv2.server.api.contracts import contribute_router


async def mount_http(ctx: Context) -> None:
    await contribute_router(
        ctx,
        owner="xbot.workspaces.http",
        router=build_router(
            workspaces=ctx.require(WORKSPACES),
            workspace_events=ctx.require(WORKSPACE_EVENTS),
            directories=ctx.require(WORKSPACE_DIRECTORIES),
        ),
    )


class WorkspaceSessionHandlers:
    def __init__(self, registry: WorkspaceRegistry) -> None:
        self._registry = registry

    async def changed(self, event: SessionResourceChanged) -> None:
        if event.added:
            await self._registry.sync_on_session_event()

    async def removed(self, _event: SessionResourceRemoved) -> None:
        await self._registry.sync_on_session_event()


class WorkspaceCatalogHandlers:
    def __init__(self, stream: WorkspaceEventStream) -> None:
        self._stream = stream

    def publish(self, event: WorkspaceCatalogChange) -> None:
        self._stream.publish(event)


class WorkspacesPlugin:
    name = "xbot.workspaces"
    inject = ["runtime_log", "sessions", PERSISTENCE, "workspace_root", REPLAY_POOL]

    async def apply(self, ctx: Context, config: dict[str, JsonValue] | None = None) -> None:
        stream = WorkspaceEventStream(pool=ctx.require(REPLAY_POOL))
        ctx.dispose(stream.close)
        registry = WorkspaceRegistry(
            ctx.require(PERSISTENCE).bind(SCHEMA).at(Global()),
            ctx.sessions,
            ctx,
            ctx.runtime_log,
        )
        await registry.ensure(ctx.workspace_root)
        handlers = WorkspaceSessionHandlers(registry)
        catalog = WorkspaceCatalogHandlers(stream)
        from XBotv2.session.api.events import COLLECT_CATALOG_CURSOR

        async def collect_catalog_cursor(event):
            event.value = stream.sequence

        ctx.on(COLLECT_CATALOG_CURSOR, collect_catalog_cursor)
        ctx.on(SESSION_RESOURCE_CHANGED, handlers.changed)
        ctx.on(SESSION_RESOURCE_REMOVED, handlers.removed)
        ctx.on(SESSION_RESOURCE_CHANGED, catalog.publish)
        ctx.on(SESSION_RESOURCE_REMOVED, catalog.publish)
        ctx.on(WORKSPACE_RESOURCE_CHANGED, catalog.publish)
        ctx.on(WORKSPACE_RESOURCE_REMOVED, catalog.publish)
        ctx.on(WORKSPACE_ORDER_CHANGED, catalog.publish)
        ctx.on(WORKSPACE_SESSION_ORDER_CHANGED, catalog.publish)
        ctx.on(ARCHIVED_SESSIONS_CHANGED, catalog.publish)
        ctx.set(WORKSPACES, registry)
        ctx.set(WORKSPACE_EVENTS, stream)
        ctx.set(WORKSPACE_DIRECTORIES, DirectoryBrowser(ctx.workspace_root))
        ctx.inject(
            ["server", WORKSPACES, WORKSPACE_EVENTS, WORKSPACE_DIRECTORIES],
            mount_http,
        )


async def mount_process(ctx, config):
    await WorkspacesPlugin().apply(ctx, config)


mount_process.inject = getattr(WorkspacesPlugin, "inject", ())
mount_process.provide = ("workspaces", "workspace_events", "workspace_directories")
mount_process.Config = getattr(WorkspacesPlugin, "Config", None)
