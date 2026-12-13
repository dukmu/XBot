"""HTTP endpoint for the permissions owner's approval responses."""

from fastapi import APIRouter

from XBotv2.interactions.api.contracts import InteractionNotPending
from XBotv2.interactions.api.protocol import InteractionResponse
from XBotv2.interactions.api.responses import respond
from XBotv2.permissions.api.models import APPROVAL, Allowed, Denied
from XBotv2.permissions.api.protocol import PermissionResponseRequest, PermissionReviewTakeoverRequest
from XBotv2.protocol.api.http_util import HttpServerError
from XBotv2.session.api.contracts import SessionsPort, ThreadNotActive


def build_router(*, sessions: SessionsPort) -> APIRouter:
    router = APIRouter()

    @router.post(
        "/sessions/{session_id}/threads/{thread_id}/interactions/permission-response",
        operation_id="respond_permission",
    )
    async def post_permission_response(
        session_id: str,
        thread_id: str,
        payload: PermissionResponseRequest,
    ) -> InteractionResponse:
        resolution = (
            Allowed(scope=payload.scope)
            if payload.decision == "allow"
            else Denied(reason="permission denied")
        )
        try:
            receipt = await respond(sessions, session_id, thread_id, payload.request_id, resolution)
        except InteractionNotPending as exc:
            raise HttpServerError("interaction_no_longer_pending", str(exc), status=410) from exc
        return InteractionResponse(
            request_id=receipt.interaction_id, pending_interactions=list(receipt.pending_ids),
        )

    @router.post(
        "/sessions/{session_id}/threads/{thread_id}/interactions/permission-review/takeover",
        operation_id="take_over_permission_review",
    )
    async def post_review_takeover(
        session_id: str,
        thread_id: str,
        payload: PermissionReviewTakeoverRequest,
    ) -> bool:
        try:
            thread = await sessions.locate(session_id, thread_id)
        except ThreadNotActive:
            return False
        approval = thread.get(APPROVAL, strict=False)
        return approval is not None and approval.take_over_review(payload.request_id)

    return router
