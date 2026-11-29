"""Approval contracts owned by the permissions plugin."""

from typing import Literal

from pydantic import Field

from XBotv2.protocol.api.models import WireModel
from XBotv2.permissions.api.models import Approval


class PermissionResponseRequest(WireModel):
    request_id: str = Field(min_length=1)
    decision: Literal["allow", "deny"]
    scope: Literal["once", "session"] = "once"


class PermissionResponseRecorded(WireModel):
    kind: Literal["permission_response_recorded"] = "permission_response_recorded"
    interaction_id: str = Field(min_length=1)
    approval: Approval
    pending_ids: tuple[str, ...] = ()


class PermissionReviewTakeoverRequest(WireModel):
    request_id: str | None = Field(default=None, min_length=1)


class PermissionReviewStatus(WireModel):
    kind: Literal["permission_review"] = "permission_review"
    interaction_id: str
    thread_id: str
    subject: str
    status: Literal["reviewing", "approved", "denied", "needs_human", "cancelled"]
    reason: str = ""


__all__ = [
    "PermissionResponseRequest",
    "PermissionResponseRecorded",
    "PermissionReviewTakeoverRequest",
    "PermissionReviewStatus",
]
