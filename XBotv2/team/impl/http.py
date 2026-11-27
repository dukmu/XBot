"""Publish the shared teams operations on the common HTTP carrier."""

from starlette.responses import JSONResponse

from XBotv2.agentloop.api.storage import ARCHIVE
from XBotv2.persistence.api.contracts import Domain, SessionScope
from XBotv2.core.api.domain import OperationThreadScope
from XBotv2.server.api.contracts import contribute_operations, operation
from XBotv2.session.api.contracts import SESSIONS, SessionNotFound, ThreadNotActive
from XBotv2.team.api.models import (
    CAPABILITY,
    VERSION,
    Error,
    ManageRequest,
    PublishRequest,
    ReadRequest,
)
from XBotv2.team.api.service import TEAM
from XBotv2.team.impl.service import TeamService
from XBotv2.team.impl.storage import TeamFailure, TeamStorage


async def mount_operations(ctx, domain: Domain):
    sessions = ctx.require(SESSIONS)
    archive = ctx.require(ARCHIVE)

    async def dispatch(action, request):
        actor = request if isinstance(request, OperationThreadScope) else request.actor
        try:
            try:
                scope = await sessions.locate(actor.session_id, actor.thread_id)
            except ThreadNotActive:
                if action not in {"list", "read"}:
                    raise
                owner = TeamService(
                    TeamStorage(domain.at(SessionScope(actor.session_id)), actor.session_id),
                    sessions,
                    archive,
                )
            else:
                owner = scope.get(TEAM, strict=False)
                if owner is None:
                    return Error(
                        status=503, code="capability_unavailable", message="Teams is disabled"
                    )
            return await getattr(owner, action)(request)
        except TeamFailure as failure:
            return failure.error
        except ThreadNotActive:
            return Error(status=409, code="thread_closed", message="Thread is closed")
        except (SessionNotFound, ValueError):
            return Error(
                status=404, code="thread_not_found", message="Thread does not exist in this session"
            )

    def handler(action):
        async def call(request):
            result = await dispatch(action, request)
            if isinstance(result, Error):
                return JSONResponse(result.model_dump(mode="json"), status_code=result.status)
            return result

        return call

    await contribute_operations(
        ctx,
        *(
            operation(CAPABILITY, f"teams.{action}", CAPABILITY, VERSION, request, handler(action))
            for action, request in (
                ("manage", ManageRequest),
                ("list", OperationThreadScope),
                ("publish", PublishRequest),
                ("read", ReadRequest),
            )
        ),
    )
