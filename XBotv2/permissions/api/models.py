"""Public service contracts for permission policy and approval."""

from __future__ import annotations
from collections.abc import Callable
from dataclasses import dataclass

from typing import Literal, Protocol
from pydantic import BaseModel, ConfigDict, Field, JsonValue
from XBotv2.core.api.tools import ToolCall
from XBotv2.core.api.domain import ModelRoute


PermissionDecision = Literal["allow", "deny", "ask"]
ApprovalKind = Literal["permission", "sandbox_escape"]
PermissionPathResolver = Callable[[], dict[str, str]]


class PermissionRule(BaseModel):
    tool_pattern: str
    param_patterns: dict[str, str] = Field(default_factory=dict)
    # Full-match regex over every resolved filesystem path argument supported
    # by the named Tool operation. Config variables are expanded before load.
    path_scope: str | None = None
    decision: PermissionDecision
    approval_kind: ApprovalKind | None = None
    model_config = ConfigDict(extra="forbid", frozen=True)


class PermissionPolicy(BaseModel):
    rules: tuple[PermissionRule, ...] = ()
    default_decision: PermissionDecision = "ask"
    model_config = ConfigDict(extra="forbid", frozen=True)


class ApprovalReviewConfig(BaseModel):
    mode: Literal["human", "auto_review"] = "human"
    model_route: ModelRoute | None = None
    timeout_seconds: float = Field(default=30, gt=0, allow_inf_nan=False)
    model_config = ConfigDict(extra="forbid", frozen=True)


class PermissionConfig(PermissionPolicy):
    agent_policies: dict[str, PermissionPolicy] = Field(default_factory=dict)
    review: ApprovalReviewConfig = Field(default_factory=ApprovalReviewConfig)


class ToolPermission(BaseModel):
    kind: Literal["tool"] = "tool"
    tool_call: ToolCall
    model_config = ConfigDict(extra="forbid", frozen=True)


class NamedPermission(BaseModel):
    kind: Literal["named"] = "named"
    tool: str = Field(min_length=1)
    params: dict[str, JsonValue] = Field(default_factory=dict)
    model_config = ConfigDict(extra="forbid", frozen=True)


PermissionSubject = ToolPermission | NamedPermission


@dataclass(frozen=True, slots=True)
class ReviewAction:
    """Owner-prepared evidence for one live approval, never sent to clients."""

    kind: Literal["tool_call", "sandbox_escape", "tool_permission", "sandbox_resource"]
    details: dict[str, JsonValue]


class PermissionRequest(BaseModel):
    kind: Literal["permission_request"] = "permission_request"
    interaction_id: str = Field(min_length=1)
    source: str = Field(min_length=1)
    subject: PermissionSubject
    reason: str
    review_reason: str = Field(default="", max_length=400)
    approval_kind: ApprovalKind = "permission"
    resume_supported: bool = False
    session_scope_label: str = ""
    review_action: ReviewAction | None = Field(default=None, exclude=True, repr=False)
    model_config = ConfigDict(extra="forbid", frozen=True)


class Allowed(BaseModel):
    kind: Literal["allowed"] = "allowed"
    scope: Literal["once", "session"] = "once"
    reviewer: Literal["human", "auto_review"] = "human"
    review_revision: int | None = Field(default=None, exclude=True, repr=False)
    model_config = ConfigDict(extra="forbid", frozen=True)


class Denied(BaseModel):
    kind: Literal["denied"] = "denied"
    reason: str
    model_config = ConfigDict(extra="forbid", frozen=True)


Approval = Allowed | Denied


class ApprovalPort(Protocol):
    async def request(self, request: PermissionRequest) -> Approval: ...
    def is_current(self, approval: Allowed) -> bool: ...
    def take_over_review(self, request_id: str | None) -> bool: ...


class PermissionsPort(Protocol):
    def check(
        self,
        tool_name: str,
        args: dict[str, JsonValue] | None = None,
        *,
        inherited: bool = False,
        path_resolver: PermissionPathResolver | None = None,
    ) -> Literal["allow", "deny", "ask"]: ...
    def explicit_allow(
        self,
        tool_name: str,
        args: dict[str, JsonValue] | None = None,
        *,
        constrain_param: str | None = None,
        inherited: bool = False,
        path_resolver: PermissionPathResolver | None = None,
    ) -> bool: ...
    def grant_once(
        self, tool_name: str, param_patterns: dict[str, str], *, path_scope: str | None = None,
    ) -> None: ...
    def consume_once(self, tool_name: str, args: dict[str, JsonValue]) -> None: ...


__all__ = [
    "Allowed",
    "ApprovalReviewConfig",
    "ApprovalPort",
    "Approval",
    "Denied",
    "PermissionDecision",
    "PermissionPolicy",
    "PermissionRequest",
    "PermissionRule",
    "ReviewAction",
    "PermissionSubject",
    "PermissionsPort",
    "NamedPermission",
    "ToolPermission",
]


from xcore.api.services import ServiceKey

APPROVAL = ServiceKey[ApprovalPort]("approval")
PERMISSIONS = ServiceKey[PermissionsPort]("permissions")
