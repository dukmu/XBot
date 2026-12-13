"""Resolve a pending response through the thread that owns the interaction."""

from XBotv2.interactions.api.contracts import (
    CLIENT_EVENTS,
    InteractionNotPending,
    InteractionReceipt,
    InteractionResolution,
)
from XBotv2.session.api.contracts import SessionsPort


async def respond(
    sessions: SessionsPort,
    session_id: str,
    thread_id: str,
    request_id: str,
    resolution: InteractionResolution,
) -> InteractionReceipt:
    scope = await sessions.locate(session_id, thread_id)
    router = scope.get(CLIENT_EVENTS, strict=False)
    if router is None:
        raise InteractionNotPending(request_id)
    try:
        return router.resolve(request_id, resolution)
    except TypeError as exc:
        raise InteractionNotPending(str(exc)) from exc
