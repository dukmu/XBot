"""Permissions-owned transport and validation for live approvals."""

from xcore.api.context import Context
from XBotv2.core.api.runtime_logging import DEFAULT_RUNTIME_LOG
from XBotv2.interactions.api.contracts import ClientEventsPort
from XBotv2.permissions.api.models import Allowed, Approval, ApprovalPort, Denied, PermissionRequest
from XBotv2.permissions.impl.review import PermissionReviewer


class ApprovalService(ApprovalPort):
    """Permissions-owned transport and validation for live approvals."""

    def __init__(
        self, client_events: ClientEventsPort | None, *,
        reviewer: PermissionReviewer | None = None, origin: Context | None = None,
    ) -> None:
        self._client_events = client_events
        self._reviewer = reviewer
        self._origin = origin

    def is_current(self, approval: Allowed) -> bool:
        return approval.reviewer == "human" or (
            self._reviewer is not None and self._origin is not None and self._origin.is_active
            and self._reviewer.config.mode == "auto_review"
            and self._reviewer.revision == approval.review_revision
        )

    async def request(self, request: PermissionRequest) -> Approval:
        reviewer, origin = self._reviewer, self._origin
        if reviewer is not None and origin is not None and reviewer.config.mode == "auto_review":
            revision = reviewer.revision
            verdict = await reviewer.review(origin, request)
            if verdict.decision == "approve_once":
                await reviewer.publish(origin, request, "approved", verdict.reason)
                if revision == reviewer.revision and origin.is_active:
                    return Allowed(scope="once", reviewer="auto_review", review_revision=revision)
                reason = "Approval settings changed."
            elif verdict.decision == "deny":
                await reviewer.publish(origin, request, "denied", verdict.reason)
                return Denied(reason="Automatic review denied this request. Use a safer approach or ask the user.")
            else:
                reason = verdict.reason
            await reviewer.publish(origin, request, "needs_human", reason)
            request = request.model_copy(update={"review_reason": reason})
        result = await self._client_events.request(request) if self._client_events else None
        if result is None:
            status = "unavailable"
        elif isinstance(result, (Allowed, Denied)):
            status = result.kind
        else:
            raise TypeError(f"Permission request received {type(result).__name__} resolution")
        DEFAULT_RUNTIME_LOG.bind("permissions").info(
            "permission.response",
            request_id=request.interaction_id,
            status=status,
        )
        if result is None:
            return Denied(reason="unavailable")
        return result
