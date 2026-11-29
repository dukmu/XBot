"""Agent-facing tool owned by the sandbox component.

The ``request_sandbox_access`` tool is the agent-initiated counterpart to
``/sandbox add``: it presents a single sandbox resource rule to the human
through the permission approval flow. Session-wide grants and
``/sandbox add`` share the same settings helper. One-use and child-thread
grants are kept by the live sandbox policy.
"""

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
from XBotv2.sandbox.api.models import PathAccess, SandboxResourceConfig
from XBotv2.sandbox.impl.settings import add_resource

if TYPE_CHECKING:
    from XBotv2.config.api.contracts import SettingsPort
    from XBotv2.sandbox.impl.policy import SandboxPolicy


# Identifier used both as the request source (so the client UI can branch
# on it) and in tests. Keep it a module-level constant.
Source = "request_sandbox_access"

# Literal accepted by the tool signature. Mirrors ``PathAccess`` plus the
# ``allow`` alias documented in ``SandboxConfig.resources``.
AccessLiteral = Literal["allow", "readwrite", "readonly", "deny"]

_ACCESS_BY_NAME: dict[str, PathAccess] = {
    "allow": "allow",
    "readwrite": "readwrite",
    "rw": "readwrite",
    "readonly": "readonly",
    "ro": "readonly",
    "deny": "deny",
}

# The apply callable passes the approval through after updating sandbox policy.
ApplyDecision = Callable[[PermissionRequest, Approval], Awaitable[Approval]]


class RequestSandboxAccessTool:
    """Agent Tool handler with explicit permission and settings dependencies."""

    def __init__(
        self,
        approval: ApprovalPort,
        *,
        apply_decision: ApplyDecision,
        session_scope_label: str = "",
        policy: SandboxPolicy | None = None,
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
        """Request read or write access to one path while keeping the sandbox active.

        path: Absolute or workspace-relative path to grant access to.
        access: Required access level for the resource (``allow`` /
            ``readwrite`` / ``readonly`` / ``deny``). Choose ``readonly`` when enough.
        reason: Explain why the upcoming tool call needs this access.

        A one-use grant applies to a matching file tool call. A human can grant
        session access. Explicit denies and the parent sandbox remain in force.
        """
        try:
            normalized_path, access_value = _normalize_request(path, access)
        except ValueError as exc:
            return ToolFailed(
                error=ToolError(code="invalid_sandbox_request", message=str(exc)),
                output=ToolOutput(),
            )
        if not reason.strip():
            return ToolFailed(
                error=ToolError(
                    code="invalid_sandbox_request",
                    message="reason must not be empty",
                ),
                output=ToolOutput(),
            )

        review_action = None
        if self._policy is not None:
            if not self._policy.enabled:
                return ToolFailed(
                    error=ToolError(code="sandbox_inactive", message="Sandbox is off. Use the normal file tool."),
                    output=ToolOutput(),
                )
            path = self._policy.resolve_read_path(normalized_path)
            target = path.resolve()
            if not self._policy.can_grant_resource(path, access_value):
                return ToolFailed(
                    error=ToolError(code="sandbox_access_denied", message="The sandbox policy forbids this grant."),
                    output=ToolOutput(),
                )
            if access_value != "deny" and target.parent != target:
                review_action = ReviewAction("sandbox_resource", {"path": str(target), "access": access_value})

        request = PermissionRequest(
            interaction_id=f"sandbox-access:{secrets.token_hex(8)}",
            source=Source,
            subject=NamedPermission(
                tool="sandbox.add_resource",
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
                    code="sandbox_access_denied",
                    message=getattr(decision, "reason", "") or "Sandbox access request was denied.",
                ),
                output=ToolOutput(),
            )
        return ToolSucceeded(
            output=ToolOutput(
                parts=(
                    TextPart(
                        text=(
                            f"Sandbox access granted for {normalized_path} "
                            f"({access_value}, scope={decision.scope})."
                        )
                    ),
                ),
            ),
        )

    def as_tool(self) -> Tool:
        return replace(
            Tool.from_function(self.invoke, name="request_sandbox_access"),
            disclosure_group="access",
        )


def _normalize_request(path: str, access: str) -> tuple[str, PathAccess]:
    cleaned = path.strip()
    if not cleaned:
        raise ValueError("path must not be empty")
    access_value = _ACCESS_BY_NAME.get(access.lower())
    if access_value is None:
        raise ValueError(
            "access must be one of: allow, readwrite, readonly, deny",
        )
    return cleaned, access_value


def build_apply_sandbox_access(
    settings: SettingsPort,
    policy: SandboxPolicy,
    *,
    thread_scoped: bool = False,
) -> ApplyDecision:
    async def apply_decision(request: PermissionRequest, decision: Approval) -> Approval:
        if not isinstance(decision, Allowed):
            return decision
        if not isinstance(request.subject, NamedPermission):
            raise TypeError("Sandbox resource approvals require a named permission.")
        resource = SandboxResourceConfig.model_validate(request.subject.params)
        path = policy.resolve_read_path(resource.path)
        if not policy.can_grant_resource(path, resource.access):
            return Denied(reason="The sandbox policy forbids this grant.")
        automatic = decision.reviewer == "auto_review"
        if automatic:
            action = request.review_action
            target = action.details.get("path") if action is not None else None
            if not isinstance(target, str) or path.resolve() != Path(target):
                return Denied(reason="The sandbox resource changed after review.")
            path = Path(target)
        once = decision.scope == "once"
        if once and resource.access == "deny":
            return Denied(reason="A deny resource rule requires session scope.")
        if once or thread_scoped:
            if not policy.grant_resource(str(path), resource.access, once=once):
                return Denied(reason="The requested resource exceeds the parent thread's sandbox.")
        else:
            await add_resource(settings, str(path.resolve()), resource.access)
        return decision

    return apply_decision


__all__ = [
    "AccessLiteral",
    "ApplyDecision",
    "RequestSandboxAccessTool",
    "Source",
    "build_apply_sandbox_access",
]
