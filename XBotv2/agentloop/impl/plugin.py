"""Compose the Agent loop runtime, tool service, and HTTP integration."""

from __future__ import annotations
from XBotv2.persistence.api.contracts import PERSISTENCE
from XBotv2.session.api.storage import COPY_SESSION, SESSION_DISCARDING, SESSION_LEASE, THREAD_REPOSITORY
from XBotv2.agentloop.api.storage import ARCHIVE
from XBotv2.agentloop.api.context import CONTEXT_BUILDER
from XBotv2.agentloop.impl.archive import ArchiveService
from XBotv2.agentloop.impl.artifacts import ArtifactObjects, ArtifactStore

from XBotv2.agentloop.api.contracts import (
    AGENT_LOOP,
    INBOX,
    TOOLS,
    LIST_TOOLS,
)
from xcore.api.context import Context
from xcore.api.services import ServiceKey
from XBotv2.agentloop.impl.engine import Engine
from XBotv2.agentloop.impl.execution import AgentLoop
from XBotv2.agents.api.contracts import AGENT_RUNTIME
from XBotv2.config.api.contracts import SETTINGS
from XBotv2.llm.api.contracts import MODEL
from XBotv2.session.api.contracts import SESSIONS, THREAD_EVENTS
from XBotv2.agentloop.api.state import LOOP_STATE
from XBotv2.agentloop.impl.state import LoopRuntimeState
from XBotv2.agentloop.impl.history import ConversationHistory
from XBotv2.agentloop.impl.context_builder import mount_context
from XBotv2.agentloop.impl.inbox import AgentInbox
from XBotv2.session.api.contracts import SessionKey
from XBotv2.agentloop.impl.tool_registry import ToolRegistry
from XBotv2.agentloop.impl.tool_service import ToolsService
from XBotv2.core.api.tools import Tool
from dataclasses import replace

_ARTIFACT_OBJECTS = ServiceKey[ArtifactObjects]("agentloop.artifact_objects")


async def mount_state(ctx: Context) -> None:
    """Create and hydrate the authoritative thread working set and inbox."""
    launch = ctx.thread_info
    repository = ctx.require(THREAD_REPOSITORY)
    store = ctx.require(ARCHIVE)._store(
        launch.session_id, launch.thread_id, lease=ctx.require(SESSION_LEASE)
    )
    await store.journal.recover()
    history = ConversationHistory(sink=store.history)
    await history.synchronize()
    LoopRuntimeState(
        ctx,
        key=SessionKey(launch.session_id, launch.thread_id),
        history=history,
        turn_count=await store.history.count_turns(),
        resumed=await repository.persisted(),
        variables=ctx.variables,
    )
    await store.executions.interrupt_abandoned()
    pending_inputs = await store.inbox.load()
    ctx.provide(
        INBOX,
        AgentInbox(
            events=ctx,
            sink=store.inbox,
            items=pending_inputs,
        ),
    )


def mount_artifacts(ctx: Context) -> None:
    launch = ctx.thread_info
    store = ctx.require(ARCHIVE)._store(
        launch.session_id, launch.thread_id, lease=ctx.require(SESSION_LEASE)
    )
    ctx.set(
        "artifacts",
        ArtifactStore(
            ctx.thread_paths,
            store.data,
            ctx.require(THREAD_REPOSITORY),
            ctx.require(_ARTIFACT_OBJECTS),
        ),
    )


async def mount_tools(ctx: Context) -> None:
    info = ctx.thread_info
    parent_allows = None
    if info.parent_thread_id:
        parent = await ctx.require(SESSIONS).locate(info.session_id, info.parent_thread_id)
        parent_allows = parent.require(TOOLS).allows_tool
    registry = ToolRegistry(parent_allows)
    tools = ToolsService(registry, events=ctx, runtime_log=ctx.runtime_log, owner=ctx)
    ctx.provide(TOOLS, tools)
    archive_records = ctx.require(ARCHIVE).records_tool(info)
    tools.register(
        replace(
            Tool.from_function(archive_records),
            kind="read",
            disclosure_group="session",
        )
    )
    tools.register(replace(Tool.from_function(tools.presentation.discover_tools), kind="search"))
    ctx.pre_stop(tools.close)
    ctx.on(LIST_TOOLS.name, tools.catalog)


async def mount_engine(ctx):
    state = ctx.require(LOOP_STATE)
    settings = ctx.require(SETTINGS)
    selection = state.metadata.value.runtime_selection
    store = ctx.require(ARCHIVE)._store(
        ctx.thread_info.session_id, ctx.thread_info.thread_id, lease=ctx.require(SESSION_LEASE),
    )
    engine = Engine(
        model_client=ctx.require(MODEL),
        tools=ctx.require(TOOLS),
        events=ctx,
        state=state,
        user_identity=settings.user_context(),
        memory=settings.memory(),
        max_iterations=selection.limits.max_turns,
        max_tool_calls=selection.limits.max_tool_calls,
        runtime_log=ctx.runtime_log,
        inbox=ctx.require(INBOX),
        record_step=store.journal.record_step,
    )
    runner = AgentLoop(_context=ctx, _engine=engine, interactive=ctx.interactive)
    ctx.provide(AGENT_LOOP, runner)
    ctx.pre_stop(runner.drain)
    await engine.start_session()


async def mount_thread(ctx, config):
    await mount_tools(ctx)
    ctx.inject(
        ["thread_paths", THREAD_REPOSITORY, SESSION_LEASE, _ARTIFACT_OBJECTS], mount_artifacts
    )
    ctx.inject(["artifacts"], mount_context)
    ctx.inject(
        ["thread_info", "variables", THREAD_REPOSITORY, SESSION_LEASE, "artifacts"], mount_state
    )
    ctx.inject(
        [
            "artifacts",
            AGENT_RUNTIME,
            LOOP_STATE,
            INBOX,
            TOOLS,
            SETTINGS,
            MODEL,
            SESSION_LEASE,
            THREAD_EVENTS,
            "interactive",
        ],
        mount_engine,
    )


mount_thread.supports_subagents = True
mount_thread.inject = ("runtime_log", "thread_info", ARCHIVE, SESSIONS)
mount_thread.provide = (TOOLS, INBOX, LOOP_STATE, AGENT_LOOP, "artifacts", CONTEXT_BUILDER)


def mount_session(ctx, config):
    ctx.provide(_ARTIFACT_OBJECTS, ArtifactObjects())


mount_session.inject = ()
mount_session.provide = (_ARTIFACT_OBJECTS,)


def mount_process(ctx, config):
    archive = ArchiveService(ctx.require(PERSISTENCE), ctx.sessions, ctx.runtime_paths)
    ctx.provide(ARCHIVE, archive)
    ctx.on(COPY_SESSION, archive.copy_session)
    ctx.on(SESSION_DISCARDING, archive.discard_display_fields)
    ctx.inject(["server", ARCHIVE], mount_archive_http)
    ctx.inject(["server", "sessions", PERSISTENCE, ARCHIVE], mount_client_http)


mount_process.inject = (PERSISTENCE, "sessions", "runtime_paths")
mount_process.provide = (ARCHIVE,)


async def mount_client_http(ctx):
    from XBotv2.agentloop.impl.client_http import build_router as build_client_router, mount_input_operations
    from XBotv2.server.api.contracts import contribute_router

    await mount_input_operations(ctx)
    await contribute_router(
        ctx,
        owner="xbot.agentloop.client-http",
        router=build_client_router(sessions=ctx.sessions),
    )


async def mount_archive_http(ctx):
    from XBotv2.agentloop.impl.archive_http import build_router as archive_router
    from XBotv2.server.api.contracts import contribute_router

    await contribute_router(
        ctx,
        owner="xbot.agentloop.archive-http",
        router=archive_router(sessions=ctx.sessions, archive=ctx.require(ARCHIVE)),
    )
