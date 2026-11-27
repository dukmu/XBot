"""Permissions-owned transport and validation for live approvals."""

from XBotv2.core.api.runtime_logging import DEFAULT_RUNTIME_LOG
from XBotv2.interactions.api.contracts import ClientEventsPort
from XBotv2.permissions.api.models import Allowed, Approval, ApprovalPort, Denied, PermissionRequest


class ApprovalService(ApprovalPort):
    """Permissions-owned transport and validation for live approvals."""

    def __init__(self, client_events: ClientEventsPort | None) -> None:
        self._client_events = client_events

    async def request(self, request: PermissionRequest) -> Approval:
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
