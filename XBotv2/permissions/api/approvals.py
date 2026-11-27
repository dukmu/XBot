"""Run a permission approval and audit the result after the owner applies it."""

import asyncio
from collections.abc import Awaitable, Callable

from XBotv2.core.api.runtime_logging import DEFAULT_RUNTIME_LOG
from XBotv2.permissions.api.models import Allowed, Approval, ApprovalPort, Denied, PermissionRequest


async def request_decision(
    approval: ApprovalPort,
    event: PermissionRequest,
    apply: Callable[[PermissionRequest, Approval], Awaitable[Approval]],
) -> Approval:
    log = DEFAULT_RUNTIME_LOG.bind(
        "permissions",
        request_id=event.interaction_id,
        source=event.source,
    )
    log.info("permission.requested")
    outcome = "error"
    decision: Approval = Denied(reason="permission request failed")
    try:
        decision = await approval.request(event)
        decision = await apply(event, decision)
        outcome = "answered"
        return decision
    except asyncio.CancelledError:
        outcome = "cancelled"
        raise
    finally:
        log.info(
            "permission.finished",
            outcome=outcome,
            decision=decision.kind,
            scope=decision.scope if isinstance(decision, Allowed) else "",
        )
