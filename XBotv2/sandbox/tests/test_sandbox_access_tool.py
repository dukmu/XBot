"""Tests for ``request_sandbox_access`` agent tool."""

from __future__ import annotations

import json

import pytest

from XBotv2.core.api.tools import ToolSucceeded
from XBotv2.permissions.api.models import (
    Allowed,
    Denied,
    NamedPermission,
    PermissionRequest,
)
from XBotv2.sandbox.impl.tools import (
    AccessLiteral,
    RequestSandboxAccessTool,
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
    tool = RequestSandboxAccessTool(approval, apply_decision=apply)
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
    def test_access_literal_matches_path_access_values(self):
        assert AccessLiteral.__args__ == ("allow", "readwrite", "readonly", "deny")

    def test_tool_has_request_sandbox_access_name(self):
        tool, _approval, _apply = _make_tool(approval_response=Allowed(scope="once"))
        from XBotv2.core.api.tools import Tool
        assert isinstance(tool.as_tool(), Tool)
        assert tool.as_tool().name == "request_sandbox_access"

    def test_schema_advertises_path_access_reason(self):
        tool, _approval, _apply = _make_tool(approval_response=Allowed(scope="once"))
        schema = tool.as_tool().parameters
        props = schema["properties"]
        assert "path" in props and "access" in props and "reason" in props
        # ``path`` and ``reason`` are free-form strings; ``access`` is the
        # four-value enum that lets the runtime reject typos.
        assert props["access"]["enum"] == ["allow", "readwrite", "readonly", "deny"]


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
        assert outcome.error.code == "invalid_sandbox_request"
        # Approval must NOT have been consulted for invalid input — saving
        # the human a pointless interaction.
        assert approval.requests == []
        assert apply.calls == []

    @pytest.mark.asyncio
    async def test_reason_is_stripped_before_check(self):
        tool, approval, _apply = _make_tool(approval_response=Allowed(scope="once"))
        outcome = await tool.invoke(path="/tmp", access="readonly", reason="\t ")
        assert outcome.error.code == "invalid_sandbox_request"


class TestApprovalPath:
    @pytest.mark.asyncio
    async def test_human_denial_yields_sandbox_access_denied(self):
        tool, _approval, apply = _make_tool(
            approval_response=Denied(reason="not needed"),
        )
        outcome = await tool.invoke(
            path="/data", access="readonly", reason="need it",
        )
        assert outcome.error.code == "sandbox_access_denied"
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
        assert request.source == Source
        assert isinstance(request.subject, NamedPermission)
        assert request.subject.tool == "sandbox.add_resource"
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
    @pytest.mark.parametrize("existing", [
        [],
        [{"path": "/old", "access": "readonly"}, {"path": "/other", "access": "readonly"}],
        [{"path": "/data", "access": "readonly"}],
    ])
    async def test_grant_preserves_inherited_denies_in_session_resources(self, existing):
        from XBotv2.config.api.contracts import SessionPluginConfig
        from XBotv2.sandbox.impl.policy import SandboxPolicy
        from XBotv2.sandbox.impl.tools import build_apply_sandbox_access

        writes = []
        inherited = {"path": "/inherited", "access": "deny"}

        class Settings:
            def plugin_config(self, plugin_id):
                assert plugin_id == "sandbox"
                return SessionPluginConfig(
                    effective={"resources": [inherited, *existing]},
                    overrides={"resources": existing},
                    revision="sandbox-revision",
                )

            async def replace_plugin_config(self, plugin_id, revision, overrides):
                writes.append((plugin_id, revision, overrides))

        tool = RequestSandboxAccessTool(
            _FakeApproval(Allowed(scope="session")),
            apply_decision=build_apply_sandbox_access(Settings(), SandboxPolicy()),
        )
        outcome = await tool.invoke(path="/data", access="readwrite", reason="upgrade")

        assert isinstance(outcome, ToolSucceeded)
        assert writes == [("sandbox", "sandbox-revision", {
            "resources": [{"path": "/data", "access": "readwrite"}, inherited, *existing],
        })]

    @pytest.mark.asyncio
    async def test_main_thread_one_use_grant_stays_out_of_session_settings(self, tmp_path):
        from XBotv2.sandbox.api.models import SandboxConfig
        from XBotv2.sandbox.impl.policy import SandboxPolicy
        from XBotv2.sandbox.impl.tools import build_apply_sandbox_access

        policy = SandboxPolicy(SandboxConfig(workspace_write="deny"), workspace_root=tmp_path)
        if not policy.backend_available:
            pytest.skip("bubblewrap is required to verify the actual shell")
        tool = RequestSandboxAccessTool(
            _FakeApproval(Allowed(scope="once")),
            apply_decision=build_apply_sandbox_access(object(), policy),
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
        assert all(rid.startswith("sandbox-access:") for rid in ids)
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
        tool = RequestSandboxAccessTool(approval, apply_decision=apply)
        await tool.invoke(path="/x", access="readonly", reason="why")
        assert len(seen) == 1
