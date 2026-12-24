"""Command HTTP routes."""

import asyncio
import re
from collections import OrderedDict
from dataclasses import dataclass
from uuid import UUID

from fastapi import APIRouter, Header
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


@dataclass(slots=True)
class _Receipt:
    result: asyncio.Future[CommandResponse | None]
    expiry: asyncio.TimerHandle | None = None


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
    # A lost HTTP response must not cause a second invocation. Only retain
    # bounded, short-lived results for clients opting in with a random key.
    receipts: OrderedDict[tuple[str, str, UUID], _Receipt] = OrderedDict()

    @router.get(
        "/sessions/{session_id}/threads/{thread_id}/commands/results/{receipt}",
        operation_id="read_command_result",
    )
    async def read_result(session_id: str, thread_id: str, receipt: UUID) -> CommandResponse:
        entry = receipts.get((session_id, thread_id, receipt))
        result = await asyncio.shield(entry.result) if entry is not None else None
        if result is None:
            raise HttpServerError("result_unavailable", "Command outcome is unknown. Check the thread before retrying.", 404)
        return result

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
        x_command_receipt: UUID | None = Header(default=None),
    ) -> CommandResponse:
        async def execute() -> CommandResponse:
            return CommandResponse(data=await _execute_raw(sessions, session_id, thread_id, payload.raw))

        if x_command_receipt is None:
            return await execute()
        key = (session_id, thread_id, x_command_receipt)
        if key in receipts:
            raise HttpServerError("duplicate_request", "Command receipt already in use.", 409)
        if len(receipts) >= 32:
            _, oldest = receipts.popitem(last=False)
            if oldest.expiry is not None:
                oldest.expiry.cancel()
        loop = asyncio.get_running_loop()
        entry = receipts[key] = _Receipt(loop.create_future())
        result = None
        try:
            result = await execute()
            return result
        finally:
            entry.result.set_result(result)
            if receipts.get(key) is entry:
                entry.expiry = loop.call_later(30, receipts.pop, key, None)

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
