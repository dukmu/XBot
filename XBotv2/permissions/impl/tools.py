"""Agent-facing tools owned by the permissions plugin."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import replace
import secrets
from XBotv2.core.api.parts import TextPart
from XBotv2.core.api.tools import Tool, ToolError, ToolFailed, ToolOutput, ToolSucceeded
from XBotv2.permissions.api.models import Allowed, Approval, ApprovalPort, NamedPermission, PermissionRequest
from XBotv2.permissions.api.approvals import request_decision
from XBotv2.permissions.impl.patterns import compile_pattern


async def request_tool_permission(
    tool: str,
    params: dict[str, str],
    reason: str,
    *,
    approval: ApprovalPort,
    apply_permission_decision: Callable[
        [PermissionRequest, Approval], Awaitable[Approval]
    ],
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
    )
    result = await request_decision(approval, payload, apply_permission_decision)
    if not isinstance(result, Allowed):
        return ToolFailed(error=ToolError(code="permission_rejected", message=f"Permission was not granted for {tool}."), output=ToolOutput())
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
        tools=None,
    ) -> None:
        self._approval = approval
        self._apply_permission_decision = apply_permission_decision
        self._tools = tools

    async def invoke(
        self,
        tool: str,
        params: dict[str, str],
        reason: str,
    ) -> ToolSucceeded | ToolFailed:
        """Request a permission rule for future calls; never execute the target tool.

        tool: Exact registered tool name.
        params: Parameter names mapped to full-match regular expressions.
            Omitted parameters are unconstrained; constrain every argument
            that defines the intended authorization scope.
        reason: Explain why subsequent calls need this scope.

        The human chooses whether approval covers one matching future call or
        this Agent thread's session; the Agent does not choose that scope.
        Session grants survive resume; once grants are not persisted.
        It does not change sandbox policy or override deny rules.
        """
        if self._tools is not None and self._tools.resolve(tool) is None:
            return ToolFailed(
                error=ToolError(code="tool_unavailable", message=f"Tool {tool!r} is unavailable in this thread."),
                output=ToolOutput(),
            )
        return await request_tool_permission(
            tool,
            params,
            reason,
            approval=self._approval,
            apply_permission_decision=self._apply_permission_decision,
        )

    def as_tool(self) -> Tool:
        return replace(
            Tool.from_function(self.invoke, name="request_permission"), disclosure_group="access"
        )
