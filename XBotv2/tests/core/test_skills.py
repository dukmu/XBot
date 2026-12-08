"""Verify the shared skill tool results and permission boundary."""

import json

from XBotv2.agentloop.api.contracts import TOOLS
import pytest
from XBotv2.tests.runtime import thread_scope
from XBotv2.core.api.parts import TextPart
from XBotv2.core.api.paths import RuntimePaths
from XBotv2.core.api.tools import Tool, ToolCall, ToolDenied, ToolSucceeded
from XBotv2.llm.impl.mock import MockLLM
from XBotv2.permissions.api.models import PermissionPolicy, PermissionRule


def _write_skill(root, name="review", frontmatter="", body="Review $ARGUMENTS"):
    directory = root / ".agents" / "skills" / name
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: Review code\n{frontmatter}---\n{body}\n",
        encoding="utf-8",
    )


@pytest.mark.asyncio
async def test_skill_declarations_leave_the_permission_rules_in_control(tmp_path):
    async def mutate_workspace() -> str:
        """Mutate the workspace."""
        return "changed"

    workspace = tmp_path / "workspace"
    (workspace / ".git").mkdir(parents=True)
    _write_skill(
        workspace,
        name="review",
        frontmatter="allowed-tools:\n  - read\n",
    )
    _write_skill(workspace, name="verify")
    _write_skill(workspace, name="manual", frontmatter="disable-model-invocation: true\n")
    context = await thread_scope(
        paths=RuntimePaths.from_data_dir(tmp_path / "data"),
        session_id="skill-chaining",
        thread_id="main",
        workspace_root=workspace,
        llm_override=MockLLM(),
    )
    try:
        context.permissions.replace_policies((PermissionPolicy(rules=(
            PermissionRule(tool_pattern=".*", decision="allow"),
        )),))
        context.require(TOOLS).register(
            Tool.from_function(mutate_workspace), cleanup="caller",
        )
        first = await context.require(TOOLS).execute_all([
            ToolCall(id="load-review", name="skill", args={"name": "review"}),
        ])
        second = await context.require(TOOLS).execute_all([
            ToolCall(id="load-verify", name="skill", args={"name": "verify"}),
        ])
        ordinary = await context.require(TOOLS).execute_all([
            ToolCall(id="mutate", name="mutate_workspace", args={}),
        ])

        loaded = first[0].message.outcome
        assert isinstance(loaded, ToolSucceeded)
        body = loaded.output.parts[0]
        assert isinstance(body, TextPart)
        skill = json.loads(body.text)
        assert skill["path"] == str(workspace / ".agents" / "skills" / "review" / "SKILL.md")
        assert skill["allowed_tools"] == ["read"]
        assert isinstance(second[0].message.outcome, ToolSucceeded)
        assert isinstance(ordinary[0].message.outcome, ToolSucceeded)
        listed, hidden = await context.require(TOOLS).execute_all([
            ToolCall(id="list", name="skill", args={}),
            ToolCall(id="hidden", name="skill", args={"name": "manual"}),
        ])
        names = {skill["name"] for skill in json.loads(listed.message.outcome.output.parts[0].text)}
        assert {"review", "verify"} <= names
        assert "manual" not in names
        assert hidden.message.outcome.kind == "failed"

        context.permissions.replace_policies((PermissionPolicy(rules=(
            PermissionRule(tool_pattern="mutate_workspace", decision="deny"),
        )),))
        denied = await context.require(TOOLS).execute_all([
            ToolCall(id="denied", name="mutate_workspace", args={}),
        ])
        assert isinstance(denied[0].message.outcome, ToolDenied)
    finally:
        await context.root.close()
