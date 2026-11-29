"""Publish the shared teams operations on the common HTTP carrier."""

from starlette.responses import JSONResponse

from XBotv2.agentloop.api.storage import ARCHIVE
from XBotv2.persistence.api.contracts import Domain
from XBotv2.core.api.domain import OperationThreadScope
from XBotv2.server.api.contracts import contribute_operations, operation
from XBotv2.session.api.contracts import SESSIONS
from XBotv2.team.api.models import (
    CAPABILITY,
    VERSION,
    ManageRequest,
    PublishRequest,
    ReadRequest,
)
from XBotv2.team.impl.service import TeamService
from XBotv2.team.impl.storage import TeamFailure


async def mount_operations(ctx, domain: Domain):
    sessions = ctx.require(SESSIONS)
    archive = ctx.require(ARCHIVE)

    def handler(method):
        async def call(request):
            actor = request if isinstance(request, OperationThreadScope) else request.actor
            try:
                service = await TeamService.for_actor(domain, sessions, archive, actor)
                return await method(service, request)
            except TeamFailure as failure:
                error = failure.error
                return JSONResponse(error.model_dump(mode="json"), status_code=error.status)

        return call

    await contribute_operations(
        ctx,
        *(
            operation(CAPABILITY, f"teams.{action}", CAPABILITY, VERSION, request, handler(method))
            for action, request, method in (
                ("manage", ManageRequest, lambda team, request: team.manage(request)),
                ("list", OperationThreadScope, lambda team, request: team.list(request)),
                ("publish", PublishRequest, lambda team, request: team.publish(request)),
                ("read", ReadRequest, lambda team, request: team.read(request)),
            )
        ),
    )
