"""Final tool guard owned by the permissions plugin."""

from __future__ import annotations
from copy import deepcopy
from pathlib import Path
import uuid

from typing import Awaitable, Callable
from XBotv2.agentloop.api.contracts import ToolRegistration
from XBotv2.core.api.tools import GuardDecision, SandboxEscape, ToolCall
from XBotv2.core.api.process import shell_cwd
from XBotv2.permissions.api.models import Allowed, Approval, ApprovalPort, PermissionsPort
from XBotv2.permissions.api.models import PermissionRequest, ReviewAction, ToolPermission
from XBotv2.permissions.api.events import PERMISSION_REQUESTED, PermissionRequested
from XBotv2.permissions.api.approvals import request_decision
from XBotv2.permissions.impl.rules import resolved_paths
from XBotv2.core.api.runtime_logging import DEFAULT_RUNTIME_LOG


class PermissionGuard:
    """Resolve tri-state policy through explicit permission dependencies."""

    def __init__(
        self,
        permissions: PermissionsPort,
        approval: ApprovalPort,
        emit: Callable[[str, object], Awaitable[object]],
        apply_decision: Callable[[PermissionRequest, Approval], Awaitable[Approval]],
        *,
        workspace: Path | None = None,
        artifacts=None,
        sandbox_enabled: Callable[[], Awaitable[bool]] | None = None,
    ) -> None:
        self._permissions = permissions
        self._approval = approval
        self._emit = emit
        self._apply_decision = apply_decision
        self._workspace = workspace or Path.cwd()
        self._artifacts = artifacts
        self._sandbox_enabled = sandbox_enabled

    def _review_action(
        self, tool_call: ToolCall, entry: ToolRegistration, escape: SandboxEscape | None,
    ) -> ReviewAction | None:
        args = deepcopy(tool_call.args)
        details = {"tool": tool_call.name, "tool_kind": entry.tool.kind, "arguments": args}
        if escape is not None and entry.tool.kind != "execute":
            return None
        try:
            paths = resolved_paths(tool_call.name, args, self._workspace, self._artifacts)
            if paths:
                details["resolved_paths"] = paths
            if entry.tool.kind == "execute":
                if not isinstance(args.get("command"), str):
                    return None
                if escape is not None and not str(args.get("justification") or "").strip():
                    return None
                cwd = args.get("cwd")
                cwd = cwd if isinstance(cwd, str) else None
                details["cwd"] = str(Path(shell_cwd(str(self._workspace), cwd)).resolve())
        except (OSError, RuntimeError, ValueError):
            return None
        return ReviewAction("sandbox_escape" if escape is not None else "tool_call", details)

    async def _sandbox_escape(self, tool_call: ToolCall, entry: ToolRegistration) -> SandboxEscape | None:
        escape = (
            entry.tool.sandbox_escape(tool_call.args)
            if entry.tool.sandbox_escape is not None
            else None
        )
        if escape is not None and self._sandbox_enabled is not None and not await self._sandbox_enabled():
            return None
        return escape

    async def check(self, tool_call: ToolCall, entry: ToolRegistration) -> GuardDecision | None:
        args = dict(tool_call.args)
        escape = await self._sandbox_escape(tool_call, entry)
        decision = self._permissions.check(tool_call.name, args)
        if (
            escape is not None
            and decision == "allow"
            and not self._permissions.explicit_allow(
                tool_call.name,
                args,
                constrain_param=escape.argument,
            )
        ):
            decision = "ask"
        reason = (
            f"Permission denied for tool: {tool_call.name}"
            if decision == "deny"
            else escape.reason
            if decision == "ask" and escape is not None
            else f"Permission approval required for tool: {tool_call.name}."
            if decision == "ask"
            else ""
        )
        DEFAULT_RUNTIME_LOG.bind("permissions").info(
            "permission.checked", call_id=tool_call.id, tool=tool_call.name, decision=decision,
        )
        if decision == "allow":
            self._permissions.consume_once(tool_call.name, args)
            return None
        if decision == "deny":
            return GuardDecision("deny", reason, source="permissions")
        event = PermissionRequest(
            interaction_id=f"permission:{uuid.uuid4().hex}",
            source="permission_system",
            subject=ToolPermission(tool_call=tool_call),
            reason=reason,
            approval_kind="sandbox_escape" if escape is not None else "permission",
            session_scope_label="Allow this command for the session" if escape is not None else "",
            review_action=self._review_action(tool_call, entry, escape),
        )
        await self._emit(
            PERMISSION_REQUESTED,
            PermissionRequested(
                request=event,
            ),
        )
        result = await request_decision(self._approval, event, self._apply_decision)
        if not isinstance(result, Allowed):
            return GuardDecision("deny", result.reason or reason, source="permissions")
        if await self._sandbox_escape(tool_call, entry) != escape:
            return GuardDecision("deny", "Sandbox state changed during approval.", source="permissions")
        if (
            self._permissions.check(tool_call.name, tool_call.args) == "deny"
            or (escape is not None or result.reviewer == "auto_review") and (
                event.review_action != self._review_action(tool_call, entry, escape)
                or result.reviewer == "auto_review" and not self._approval.is_current(result)
            )
        ):
            return GuardDecision(
                "deny",
                reason or f"Permission denied for tool: {tool_call.name}",
                source="permissions",
            )
        self._permissions.consume_once(tool_call.name, args)
        return None
