"""HTTP routes for user input requests."""

from fastapi import APIRouter

from XBotv2.interactions.api.contracts import CLIENT_EVENTS, InteractionNotPending
from XBotv2.interactions.api.models import Answered, InputCancelled
from XBotv2.interactions.api.protocol import (
    InteractionResponse,
    PendingSessionInteractions,
    PendingThreadInteraction,
    UserInputResponseRequest,
)
from XBotv2.interactions.api.responses import respond
from XBotv2.protocol.api.http_util import HttpServerError
from XBotv2.session.api.contracts import SessionsPort


def build_router(*, sessions: SessionsPort) -> APIRouter:
    router = APIRouter()

    @router.get("/sessions/{session_id}/interactions/pending", operation_id="list_pending_interactions")
    async def pending_interactions(session_id: str) -> PendingSessionInteractions:
        items = []
        for scope in await sessions.scopes(session_id):
            events = scope.get(CLIENT_EVENTS, strict=False)
            if events is not None:
                items.extend(
                    PendingThreadInteraction(
                        thread_id=scope.thread_info.thread_id, request=request.model_dump(mode="json"),
                    )
                    for request in events.pending_interactions()
                )
        return PendingSessionInteractions(items=tuple(items))

    @router.post(
        "/sessions/{session_id}/threads/{thread_id}/interactions/user-input",
        operation_id="respond_user_input",
    )
    async def post_user_input(
        session_id: str,
        thread_id: str,
        payload: UserInputResponseRequest,
    ) -> InteractionResponse:
        resolution = (
            InputCancelled(reason="User skipped the question")
            if payload.skip else Answered(answer=payload.answer)
        )
        try:
            receipt = await respond(
                sessions, session_id, thread_id, payload.request_id, resolution
            )
        except InteractionNotPending as exc:
            raise HttpServerError("interaction_no_longer_pending", str(exc), status=410) from exc
        return InteractionResponse(
            request_id=receipt.interaction_id, pending_interactions=list(receipt.pending_ids),
        )

    return router
