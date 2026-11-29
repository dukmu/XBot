"""Agent-facing tools owned by the permissions plugin."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
import secrets
import re
from typing import TYPE_CHECKING
from XBotv2.core.api.tools import tool_parameters_schema
from XBotv2.core.api.parts import TextPart
from XBotv2.core.api.tools import Tool, ToolError, ToolFailed, ToolOutput, ToolSucceeded
from XBotv2.permissions.api.models import Allowed, Approval, ApprovalPort, NamedPermission, PermissionRequest
from XBotv2.permissions.api.models import PermissionsPort, ReviewAction
from XBotv2.permissions.api.approvals import request_decision
from XBotv2.permissions.impl.patterns import compile_pattern
from XBotv2.permissions.impl.rules import resolved_paths

if TYPE_CHECKING:
    from XBotv2.agentloop.api.contracts import ToolsPort


def exact_permission_args(tool: Tool, patterns: dict[str, str]) -> dict[str, str] | None:
    """A named request is reviewable when every argument has one literal value."""
    schema = tool_parameters_schema(tool)
    properties = schema.get("properties", {})
    if schema.get("additionalProperties") is not False or patterns.keys() != properties.keys():
        return None
    args = {}
    for name, pattern in patterns.items():
        value = re.sub(r"\\(.)", r"\1", pattern)
        if properties[name].get("type") != "string" or re.escape(value) != pattern:
            return None
        args[name] = value
    if tool.sandbox_escape is not None and tool.sandbox_escape(args) is not None:
        return None
    return args


async def request_tool_permission(
    tool: str,
    params: dict[str, str],
    reason: str,
    *,
    approval: ApprovalPort,
    apply_permission_decision: Callable[
        [PermissionRequest, Approval], Awaitable[Approval]
    ],
    review_action: ReviewAction | None = None,
) -> ToolSucceeded | ToolFailed:
    """Ask the human to approve a restricted permission rule for one tool."""
    if not tool.strip():
        raise ValueError("tool must not be empty")
    if not reason.strip():
        raise ValueError("reason must not be empty")
    for name, pattern in params.items():
        if not name.strip():
            raise ValueError("parameter names must not be empty")
        compile_pattern(pattern)
    payload = PermissionRequest(
        interaction_id=f"permission:{secrets.token_hex(8)}",
        source="request_permission",
        subject=NamedPermission(tool=tool, params=params),
        reason=reason,
        review_action=review_action,
    )
    result = await request_decision(approval, payload, apply_permission_decision)
    if not isinstance(result, Allowed):
        return ToolFailed(error=ToolError(code="permission_rejected", message=result.reason or f"Permission was not granted for {tool}."), output=ToolOutput())
    scope = result.scope
    return ToolSucceeded(output=ToolOutput(parts=(TextPart(text=f"Permission granted for {tool} ({scope})."),)))


class RequestPermissionTool:
    """Agent Tool handler with explicit permission dependencies."""

    def __init__(
        self,
        approval: ApprovalPort,
        apply_permission_decision: Callable[
            [PermissionRequest, Approval], Awaitable[Approval]
        ],
        *,
        tools: ToolsPort | None = None,
        permissions: PermissionsPort | None = None,
        workspace: Path | None = None,
        artifacts=None,
    ) -> None:
        self._approval = approval
        self._apply_permission_decision = apply_permission_decision
        self._tools = tools
        self._permissions = permissions
        self._workspace = workspace
        self._artifacts = artifacts

    async def invoke(
        self,
        tool: str,
        params: dict[str, str],
        reason: str,
    ) -> ToolSucceeded | ToolFailed:
        """Request tool permission in advance for a future matching call.

        tool: Exact registered tool name.
        params: Parameter names mapped to full-match regular expressions.
            Omitted parameters are unconstrained; constrain every argument
            that defines the intended authorization scope.
        reason: Explain why subsequent calls need this scope.

        Call a tool directly for its normal approval prompt. This tool grants
        permission only. Sandbox path limits and explicit denies stay in force.
        """
        target = self._tools.resolve(tool) if self._tools is not None else None
        if self._tools is not None and target is None:
            return ToolFailed(
                error=ToolError(code="tool_unavailable", message=f"Tool {tool!r} is unavailable in this thread."),
                output=ToolOutput(),
            )
        args = exact_permission_args(target, params) if target is not None else None
        review_action = None
        if args is not None and target is not None:
            if self._permissions is not None and self._permissions.check(tool, args) == "deny":
                return ToolFailed(error=ToolError(code="permission_rejected", message="Policy denies the requested tool call."), output=ToolOutput())
            # A future grant must bind one filesystem target or a fully literal
            # call that has no shell execution environment to rebind later.
            try:
                paths = resolved_paths(tool, dict(args), self._workspace, self._artifacts)
            except (OSError, RuntimeError, ValueError):
                paths = None
            if paths is not None and len(paths) <= 1 and target.kind != "execute":
                review_action = ReviewAction("tool_permission", {
                    "tool": tool, "tool_kind": target.kind, "arguments": dict(args),
                    "resolved_path": next(iter(paths.values()), None),
                })
        return await request_tool_permission(
            tool,
            params,
            reason,
            approval=self._approval,
            apply_permission_decision=self._apply_permission_decision,
            review_action=review_action,
        )

    def as_tool(self) -> Tool:
        return replace(
            Tool.from_function(self.invoke, name="request_permission"), disclosure_group="access"
        )
