"""Command HTTP routes."""

import re

from fastapi import APIRouter
from xcore.api.context import Context
from XBotv2.agentloop.api.contracts import AGENT_LOOP
from XBotv2.commands.api.contracts import (
    CommandExecution,
    EXECUTE_COMMAND,
    ExecuteCommand,
    LIST_COMMANDS,
)
from XBotv2.commands.api.protocol import (
    CommandListResponse,
    CommandRequest,
    CommandResponse,
    RemoteCommandExecution,
    ScopedCommandRequest,
)
from XBotv2.protocol.api.http_util import HttpServerError
from XBotv2.core.api.operations import EmptyRequest
from XBotv2.server.api.contracts import contribute_operations, contribute_router, operation
from XBotv2.session.api.contracts import SessionsPort


async def _execute_raw(
    sessions: SessionsPort, session_id: str, thread_id: str, raw: str
) -> CommandExecution:
    command, *arguments = re.split(r"[ \t\r\n]", raw.strip(" \t\r\n").removeprefix("/"), maxsplit=1)
    command = command.lower()
    if not command:
        raise HttpServerError("invalid_request", "Command must be non-empty")
    loop = (await sessions.locate(session_id, thread_id)).require(AGENT_LOOP)
    catalog = await loop.invoke(LIST_COMMANDS, EmptyRequest())
    declared = next((item for item in catalog.commands if item.name == command), None)
    return await loop.invoke(
        EXECUTE_COMMAND,
        ExecuteCommand(
            command=command,
            kind="prompt" if declared is not None and declared.kind == "prompt" else "server",
            raw_args=arguments[0] if arguments else "",
            exclusive=declared is None or declared.exclusive,
        ),
    )


def build_commands_router(*, sessions: SessionsPort) -> APIRouter:
    """Command discovery and execution routes (the command plane)."""

    router = APIRouter()

    @router.get(
        "/sessions/{session_id}/threads/{thread_id}/commands",
        operation_id="list_commands",
    )
    async def session_commands(
        session_id: str,
        thread_id: str,
    ) -> CommandListResponse:
        loop = (await sessions.locate(session_id, thread_id)).require(AGENT_LOOP)
        catalog = await loop.invoke(LIST_COMMANDS, EmptyRequest())
        return CommandListResponse(commands=list(catalog.commands))

    @router.post(
        "/sessions/{session_id}/threads/{thread_id}/commands",
        operation_id="run_command",
    )
    async def run_command(
        session_id: str,
        thread_id: str,
        payload: CommandRequest,
    ) -> CommandResponse:
        return CommandResponse(
            data=await _execute_raw(sessions, session_id, thread_id, payload.raw)
        )

    return router


async def mount_http(ctx: Context) -> None:
    sessions = ctx.sessions

    async def execute(payload: ScopedCommandRequest) -> RemoteCommandExecution:
        result = await _execute_raw(sessions, payload.session_id, payload.thread_id, payload.raw)
        return RemoteCommandExecution.model_validate(result.model_dump())

    await contribute_router(
        ctx, owner="xbot.commands.http", router=build_commands_router(sessions=sessions)
    )
    await contribute_operations(
        ctx,
        operation("commands", "command.execute_raw", "commands", 5, ScopedCommandRequest, execute),
    )
