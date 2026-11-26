"""Register the team board owners in the ordinary plugin lifecycle."""

from dataclasses import replace

from XBotv2.agentloop.api.contracts import TOOLS
from XBotv2.core.api.tools import Tool
from XBotv2.persistence.api.contracts import PERSISTENCE
from XBotv2.protocol.api.models import OperationThreadScope
from XBotv2.session.api.contracts import SESSION_INFO, SESSIONS, THREAD_INFO
from XBotv2.session.api.storage import FORK_COPY_STATE
from XBotv2.team.api.service import TEAM
from XBotv2.team.impl.http import mount_operations
from XBotv2.team.impl.service import TeamService
from XBotv2.team.impl.storage import TeamStorage
from XBotv2.team.impl.tools import ReadParameters, TeamTools


def mount_process(ctx, config):
    async def copy_state(event):
        await TeamStorage(ctx.require(PERSISTENCE), event.target_session_id).reset_fork_receipts()
        event.handled.add("teams")

    ctx.on(FORK_COPY_STATE, copy_state)
    ctx.inject(["server", SESSIONS, PERSISTENCE], mount_operations)


mount_process.inject = (PERSISTENCE,)
mount_process.provide = ()


def mount_session(ctx, config):
    info = ctx.require(SESSION_INFO)
    ctx.provide(
        TEAM, TeamService(ctx, ctx.require(PERSISTENCE), ctx.require(SESSIONS), info.session_id)
    )


mount_session.inject = (PERSISTENCE, SESSIONS, SESSION_INFO)
mount_session.provide = (TEAM,)


def mount_thread(ctx, config):
    info = ctx.require(THREAD_INFO)
    actor = OperationThreadScope(session_id=info.session_id, thread_id=info.thread_id)
    tools = TeamTools(ctx.require(TEAM), actor)
    tool = Tool.from_function(tools.team)
    tool.parameters["properties"]["selection"] = ReadParameters.model_json_schema()
    ctx.require(TOOLS).register(replace(tool, kind="other", disclosure_group="subagents"))


mount_thread.inject = (TEAM, THREAD_INFO, TOOLS)
mount_thread.provide = ()
