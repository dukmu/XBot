"""Register the team board owners in the ordinary plugin lifecycle."""

from dataclasses import replace

from xcore.api.services import ServiceKey

from XBotv2.agentloop.api.contracts import TOOLS
from XBotv2.agentloop.api.storage import ARCHIVE
from XBotv2.core.api.tools import Tool
from XBotv2.persistence.api.contracts import PERSISTENCE, SessionScope
from XBotv2.persistence.api.orm import Models
from XBotv2.persistence.api.copy import copy_models
from XBotv2.core.api.domain import OperationThreadScope
from XBotv2.session.api.contracts import SESSION_INFO, SESSIONS, THREAD_INFO
from XBotv2.session.api.storage import COPY_SESSION, SESSION_LEASE, CopySession
from XBotv2.team.api.service import TEAM
from XBotv2.team.impl.http import mount_operations
from XBotv2.team.impl.service import TeamService
from XBotv2.team.impl.storage import FORK_MODELS, MODELS, OWNER
from XBotv2.team.impl.tools import ReadParameters, TeamTools
from XBotv2.loader.api.facets import facet


_DATA = ServiceKey[Models]("teams.data")


async def mount_http(ctx):
    await mount_operations(ctx, ctx.require(_DATA))


@facet(inject=(PERSISTENCE,), provide=(_DATA,))
def mount_process(ctx, config):
    domain = ctx.require(PERSISTENCE).bind(OWNER, *MODELS)
    ctx.provide(_DATA, domain)

    async def copy_session(event: CopySession) -> None:
        if OWNER in event.owners:
            await copy_models(
                domain.at(SessionScope(event.source_session_id)),
                domain.at(SessionScope(event.target_session_id), event.target_lease),
                FORK_MODELS,
            )
            event.completed.add(OWNER)

    ctx.on(COPY_SESSION, copy_session)
    ctx.inject(["server", SESSIONS, ARCHIVE], mount_http)


@facet(inject=(_DATA, SESSION_LEASE, SESSIONS, SESSION_INFO, ARCHIVE), provide=(TEAM,))
def mount_session(ctx, config):
    ctx.provide(TEAM, TeamService(
        ctx.require(_DATA), ctx.require(SESSION_INFO).session_id,
        ctx.require(SESSIONS), ctx.require(ARCHIVE), lease=ctx.require(SESSION_LEASE),
    ))


@facet(inject=(TEAM, THREAD_INFO, TOOLS), supports_subagents=True)
def mount_thread(ctx, config):
    info = ctx.require(THREAD_INFO)
    actor = OperationThreadScope(session_id=info.session_id, thread_id=info.thread_id)
    tools = TeamTools(ctx.require(TEAM), actor)
    tool = Tool.from_function(
        tools.team, parameter_schemas={"selection": ReadParameters.model_json_schema()},
    )
    ctx.require(TOOLS).register(replace(tool, disclosure_group="subagents"))
