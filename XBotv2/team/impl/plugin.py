"""Register the team board owners in the ordinary plugin lifecycle."""

from dataclasses import replace

from xcore.api.services import ServiceKey

from XBotv2.agentloop.api.contracts import TOOLS
from XBotv2.agentloop.api.storage import ARCHIVE
from XBotv2.core.api.tools import Tool
from XBotv2.persistence.api.contracts import Domain, PERSISTENCE, SessionScope
from XBotv2.persistence.api.copy import copy_records
from XBotv2.core.api.domain import OperationThreadScope
from XBotv2.session.api.contracts import SESSION_INFO, SESSIONS, THREAD_INFO
from XBotv2.session.api.storage import COPY_SESSION, SESSION_LEASE, CopySession
from XBotv2.team.api.service import TEAM
from XBotv2.team.impl.http import mount_operations
from XBotv2.team.impl.service import TeamService
from XBotv2.team.impl.storage import FORK_RECORDS, SCHEMA, TeamStorage
from XBotv2.team.impl.tools import ReadParameters, TeamTools


_DATA = ServiceKey[Domain]("teams.data")


async def mount_http(ctx):
    await mount_operations(ctx, ctx.require(_DATA))


def mount_process(ctx, config):
    domain = ctx.require(PERSISTENCE).bind(SCHEMA)
    ctx.provide(_DATA, domain)

    async def copy_session(event: CopySession) -> None:
        if SCHEMA.owner in event.owners:
            await copy_records(
                domain.at(SessionScope(event.source_session_id)),
                domain.at(SessionScope(event.target_session_id), event.target_lease),
                FORK_RECORDS,
            )
            event.completed.add(SCHEMA.owner)

    ctx.on(COPY_SESSION, copy_session)
    ctx.inject(["server", SESSIONS, ARCHIVE], mount_http)


mount_process.inject = (PERSISTENCE,)
mount_process.provide = (_DATA,)


def mount_session(ctx, config):
    info = ctx.require(SESSION_INFO)
    store = TeamStorage(
        ctx.require(_DATA).at(SessionScope(info.session_id), ctx.require(SESSION_LEASE)),
        info.session_id,
    )
    ctx.provide(TEAM, TeamService(store, ctx.require(SESSIONS), ctx.require(ARCHIVE)))


mount_session.inject = (_DATA, SESSION_LEASE, SESSIONS, SESSION_INFO, ARCHIVE)
mount_session.provide = (TEAM,)


def mount_thread(ctx, config):
    info = ctx.require(THREAD_INFO)
    actor = OperationThreadScope(session_id=info.session_id, thread_id=info.thread_id)
    tools = TeamTools(ctx.require(TEAM), actor)
    tool = Tool.from_function(tools.team)
    tool.parameters["properties"]["selection"] = ReadParameters.model_json_schema()
    ctx.require(TOOLS).register(replace(tool, kind="other", disclosure_group="subagents"))


mount_thread.supports_subagents = True
mount_thread.inject = (TEAM, THREAD_INFO, TOOLS)
mount_thread.provide = ()
