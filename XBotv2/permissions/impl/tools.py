"""Request a filesystem grant through the standard permission approval flow."""

from __future__ import annotations

import secrets
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from XBotv2.core.api.parts import TextPart
from XBotv2.core.api.tools import Tool, ToolError, ToolFailed, ToolOutput, ToolSucceeded
from XBotv2.permissions.api.approvals import request_decision
from XBotv2.permissions.api.models import (
    Allowed,
    Approval,
    ApprovalPort,
    Denied,
    NamedPermission,
    PermissionRequest,
    ReviewAction,
)
from XBotv2.permissions.api.paths import PathAccess, PathResource

if TYPE_CHECKING:
    from XBotv2.permissions.impl.paths import FilesystemPermissions


# Identifier used both as the request source (so the client UI can branch
# on it) and in tests. Keep it a module-level constant.
Source = "request_access"

AccessLiteral = Literal["readonly", "readwrite"]

ApplyDecision = Callable[[PermissionRequest, Approval], Awaitable[Approval]]


class RequestAccessTool:
    """Agent Tool handler with explicit permission and settings dependencies."""

    def __init__(
        self,
        approval: ApprovalPort,
        *,
        apply_decision: ApplyDecision,
        session_scope_label: str = "",
        policy: FilesystemPermissions,
    ) -> None:
        self._approval = approval
        self._apply_decision = apply_decision
        self._session_scope_label = session_scope_label
        self._policy = policy

    async def invoke(
        self,
        path: str,
        access: AccessLiteral = "readonly",
        reason: str = "",
    ) -> ToolSucceeded | ToolFailed:
        """Request read or write access to one file or directory under the thread’s path permissions.

        path: Absolute or workspace-relative path. Use the smallest authorized
            directory that covers the task when several descendants are needed.
        access: Choose readonly for reading and readwrite for edits.
        reason: Explain why the upcoming tool call needs this access.

        A one-use grant covers one matching filesystem operation. A human can
        grant session access to the directory and its descendants. If denied,
        report the blocker instead of requesting each descendant separately.
        """
        try:
            normalized_path, access_value = _normalize_request(path, access)
        except ValueError as exc:
            return ToolFailed(
                error=ToolError(code="invalid_access_request", message=str(exc)),
                output=ToolOutput(),
            )
        if not reason.strip():
            return ToolFailed(
                error=ToolError(
                    code="invalid_access_request",
                    message="reason must not be empty",
                ),
                output=ToolOutput(),
            )

        requested = self._policy.resolve_read_path(normalized_path)
        target = requested.resolve()
        if not self._policy.can_grant_resource(requested, access_value):
            return ToolFailed(
                error=ToolError(code="access_denied", message="The path policy forbids this grant."),
                output=ToolOutput(),
            )
        normalized_path = str(target)
        review_action = (
            ReviewAction("filesystem_access", {"path": normalized_path, "access": access_value})
            if target.parent != target else None
        )

        request = PermissionRequest(
            interaction_id=f"path-access:{secrets.token_hex(8)}",
            source=Source,
            subject=NamedPermission(
                tool=Source,
                params={
                    "path": normalized_path,
                    "access": access_value,
                },
            ),
            reason=reason,
            resume_supported=False,
            session_scope_label=self._session_scope_label,
            review_action=review_action,
        )
        decision = await request_decision(self._approval, request, self._apply_decision)
        if not isinstance(decision, Allowed):
            return ToolFailed(
                error=ToolError(
                    code="access_denied",
                    message=decision.reason or "Path access request was denied.",
                ),
                output=ToolOutput(),
            )
        return ToolSucceeded(
            output=ToolOutput(
                parts=(
                    TextPart(
                        text=(
                            f"Path access granted for {normalized_path} "
                            f"({access_value}, scope={decision.scope})."
                        )
                    ),
                ),
            ),
        )

    def as_tool(self) -> Tool:
        return replace(
            Tool.from_function(self.invoke, name=Source),
            disclosure_group="access",
        )


def _normalize_request(path: str, access: str) -> tuple[str, PathAccess]:
    cleaned = path.strip()
    if not cleaned:
        raise ValueError("path must not be empty")
    if access not in ("readonly", "readwrite"):
        raise ValueError("access must be readonly or readwrite")
    return cleaned, access


def build_apply_path_access(
    policy: FilesystemPermissions,
) -> ApplyDecision:
    async def apply_decision(request: PermissionRequest, decision: Approval) -> Approval:
        if not isinstance(decision, Allowed):
            return decision
        if not isinstance(request.subject, NamedPermission):
            raise TypeError("Filesystem resource approvals require a named permission.")
        resource = PathResource.model_validate(request.subject.params)
        path = policy.resolve_read_path(resource.path)
        if path.resolve() != path:
            return Denied(reason="The filesystem resource changed after approval was requested.")
        if not policy.can_grant_resource(path, resource.access):
            return Denied(reason="The path policy forbids this grant.")
        automatic = decision.reviewer == "auto_review"
        if automatic:
            action = request.review_action
            target = action.details.get("path") if action is not None else None
            if not isinstance(target, str) or path.resolve() != Path(target):
                return Denied(reason="The filesystem resource changed after review.")
            path = Path(target)
        if not await policy.grant_resource(str(path), resource.access, once=decision.scope == "once"):
            return Denied(reason="The path policy forbids this grant.")
        return decision

    return apply_decision


__all__ = [
    "AccessLiteral",
    "ApplyDecision",
    "RequestAccessTool",
    "Source",
    "build_apply_path_access",
]
