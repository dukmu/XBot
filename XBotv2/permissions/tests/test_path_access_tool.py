"""Tests for ``request_access`` agent tool."""

from __future__ import annotations


import pytest

from pathlib import Path

from XBotv2.core.api.tools import ToolSucceeded
from XBotv2.permissions.api.paths import FilesystemPolicy, PathResource
from XBotv2.permissions.impl.paths import FilesystemPermissions
from XBotv2.tests.runtime import sandbox_executor
from XBotv2.permissions.api.models import (
    Allowed,
    Denied,
    NamedPermission,
    PermissionRequest,
)
from XBotv2.permissions.impl.tools import (
    AccessLiteral,
    RequestAccessTool,
    Source,
)


class _RecordingApply:
    def __init__(self) -> None:
        self.calls: list[tuple[PermissionRequest, Allowed | Denied]] = []

    async def __call__(self, request, decision):
        # Mirror the real apply contract: return the (possibly modified)
        # Approval so the tool can inspect the decision.
        self.calls.append((request, decision))
        return decision


class _FakeApproval:
    def __init__(self, response) -> None:
        self.response = response
        self.requests: list[PermissionRequest] = []

    async def request(self, request: PermissionRequest):
        self.requests.append(request)
        return self.response


def _make_tool(approval_response=None):
    approval = _FakeApproval(approval_response)
    apply = _RecordingApply()
    tool = RequestAccessTool(
            approval, apply_decision=apply,
            policy=FilesystemPermissions(FilesystemPolicy(), data_root=Path("/managed"), workspace_root=Path("/workspace")),
        )
    return tool, approval, apply


def _outcome_text(outcome) -> str:
    parts = getattr(outcome, "output", None)
    if parts is None:
        return ""
    return "".join(
        getattr(part, "text", "")
        for part in getattr(parts, "parts", ())
    )


class TestSchema:
    def test_tool_has_request_access_name(self):
        tool, _approval, _apply = _make_tool(approval_response=Allowed(scope="once"))
        from XBotv2.core.api.tools import Tool
        assert isinstance(tool.as_tool(), Tool)
        assert tool.as_tool().name == "request_access"

    def test_schema_advertises_path_access_reason(self):
        tool, _approval, _apply = _make_tool(approval_response=Allowed(scope="once"))
        schema = tool.as_tool().parameters
        props = schema["properties"]
        assert "path" in props and "access" in props and "reason" in props
        assert tuple(props["access"]["enum"]) == AccessLiteral.__args__ == ("readonly", "readwrite")


class TestInputValidation:
    @pytest.mark.parametrize(
        "path, access, reason",
        [
            ("", "readonly", "x"),
            ("   ", "readonly", "x"),
            ("/tmp", "bogus", "x"),
                ("/tmp", "readonly", ""),
            ("/tmp", "readonly", "   "),
        ],
    )
    @pytest.mark.asyncio
    async def test_invalid_request_rejected_before_approval(self, path, access, reason):
        tool, approval, apply = _make_tool(approval_response=Allowed(scope="once"))
        outcome = await tool.invoke(path=path, access=access, reason=reason)
        assert outcome.error.code == "invalid_access_request"
        # Approval must NOT have been consulted for invalid input — saving
        # the human a pointless interaction.
        assert approval.requests == []
        assert apply.calls == []

    @pytest.mark.asyncio
    async def test_reason_is_stripped_before_check(self):
        tool, approval, _apply = _make_tool(approval_response=Allowed(scope="once"))
        outcome = await tool.invoke(path="/tmp", access="readonly", reason="\t ")
        assert outcome.error.code == "invalid_access_request"


class TestApprovalPath:
    @pytest.mark.asyncio
    async def test_human_denial_yields_access_denied(self):
        tool, _approval, apply = _make_tool(
            approval_response=Denied(reason="not needed"),
        )
        outcome = await tool.invoke(
            path="/data", access="readonly", reason="need it",
        )
        assert outcome.error.code == "access_denied"
        # The tool calls apply unconditionally; the sandbox
        # apply callable is expected to be a no-op pass-through on denial.
        assert len(apply.calls) == 1
        _request, decision = apply.calls[0]
        assert isinstance(decision, Denied)

    @pytest.mark.asyncio
    async def test_approval_payload_uses_named_permission_with_resource(self):
        tool, approval, _apply = _make_tool(approval_response=Allowed(scope="once"))
        await tool.invoke(path="/data", access="readonly", reason="for foo")
        assert len(approval.requests) == 1
        request = approval.requests[0]
        assert request.interaction_id
        assert request.source == Source
        assert isinstance(request.subject, NamedPermission)
        assert request.subject.tool == "request_access"
        assert request.subject.params == {"path": "/data", "access": "readonly"}
        assert request.reason == "for foo"

    @pytest.mark.asyncio
    async def test_grant_calls_apply_with_allowed_decision(self):
        tool, approval, apply = _make_tool(
            approval_response=Allowed(scope="session"),
        )
        outcome = await tool.invoke(
            path="/data", access="readonly", reason="for foo",
        )
        assert len(apply.calls) == 1
        request, decision = apply.calls[0]
        assert isinstance(decision, Allowed) and decision.scope == "session"
        assert request is approval.requests[0]
        text = _outcome_text(outcome)
        assert "granted" in text.lower()
        assert "/data" in text
        assert "readonly" in text
        assert "session" in text

    @pytest.mark.asyncio
    async def test_session_grant_cannot_remove_a_configured_deny(self, tmp_path):
        from XBotv2.permissions.impl.tools import build_apply_path_access

        forbidden = tmp_path / "blocked"
        permitted = tmp_path / "allowed"
        config = FilesystemPolicy(
            workspace_write="deny", resources=(PathResource(path=str(forbidden), access="deny"),),
        )
        paths = FilesystemPermissions(config, data_root=tmp_path / "data", workspace_root=tmp_path)
        approval = _FakeApproval(Allowed(scope="session"))
        tool = RequestAccessTool(approval, policy=paths, apply_decision=build_apply_path_access(paths))
        assert isinstance(await tool.invoke(str(permitted), "readwrite", "upgrade"), ToolSucceeded)
        assert paths.grants == (PathResource(path=str(permitted), access="readwrite"),)
        assert (await tool.invoke(str(forbidden), "readonly", "read")).error.code == "access_denied"
        assert len(approval.requests) == 1

    @pytest.mark.asyncio
    async def test_one_use_grant_applies_to_one_filesystem_operation(self, tmp_path):
        from XBotv2.permissions.impl.tools import build_apply_path_access

        policy = sandbox_executor(workspace_root=tmp_path, path_config=FilesystemPolicy(workspace_write="deny"))
        if not policy.backend_available:
            pytest.skip("bubblewrap is required to verify the actual shell")
        tool = RequestAccessTool(
            _FakeApproval(Allowed(scope="once")),
            policy=policy.paths,
            apply_decision=build_apply_path_access(policy.paths),
        )
        (tmp_path / "granted").mkdir()
        assert isinstance(await tool.invoke("granted", "readwrite", "one write"), ToolSucceeded)
        command = "if (touch test.txt) 2>/dev/null; then echo written; else echo blocked; fi"
        assert await policy.run_shell(command, shell="/bin/sh", cwd=str(tmp_path)) == "blocked\n"
        assert not (tmp_path / "test.txt").exists()
        assert policy.check_filesystem_access("mkdir", {"path": "other-dir"})
        args = {"path": "granted/test-dir"}
        assert not policy.check_filesystem_access("mkdir", args)
        await policy.filesystem("mkdir", args)
        assert (tmp_path / "granted/test-dir").is_dir()
        assert policy.check_filesystem_access("mkdir", args)

    @pytest.mark.asyncio
    async def test_request_id_is_unique_and_prefixed(self):
        tool, approval, _apply = _make_tool(approval_response=Allowed(scope="once"))
        await tool.invoke(path="/a", access="readonly", reason="r1")
        await tool.invoke(path="/b", access="readonly", reason="r2")
        ids = [r.interaction_id for r in approval.requests]
        assert len(ids) == 2
        assert ids[0] != ids[1]
        assert all(rid.startswith("path-access:") for rid in ids)
        assert all(len(rid.split(":", 1)[1]) == 16 for rid in ids)


class TestApply:
    @pytest.mark.asyncio
    async def test_approval_is_applied_before_success(self):
        """Apply an allowed decision before reporting success."""
        seen: list[tuple[PermissionRequest, Allowed | Denied]] = []

        async def apply(request, decision):
            seen.append((request, decision))
            return decision

        approval = _FakeApproval(Allowed(scope="once"))
        tool = RequestAccessTool(
            approval, apply_decision=apply,
            policy=FilesystemPermissions(FilesystemPolicy(), data_root=Path("/managed"), workspace_root=Path("/workspace")),
        )
        await tool.invoke(path="/x", access="readonly", reason="why")
        assert len(seen) == 1
