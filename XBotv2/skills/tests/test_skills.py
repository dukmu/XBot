"""Standard skill discovery, lazy loading, and prompt expansion."""

from XBotv2.agentloop.api.contracts import TOOLS
from pathlib import Path

import pytest
from XBotv2.tests.runtime import thread_scope
from XBotv2.core.api.paths import RuntimePaths
from XBotv2.llm.impl.mock import MockLLM
from XBotv2.skills.impl.registry import SkillRegistry
from XBotv2.skills.impl.skill_tool import expand_arguments


def _write_skill(root, name="review", frontmatter="", body="Review $ARGUMENTS"):
    directory = root / ".agents" / "skills" / name
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: Review code\n{frontmatter}---\n{body}\n",
        encoding="utf-8",
    )


def test_registry_discovers_valid_project_skill(tmp_path):
    (tmp_path / ".git").mkdir()
    _write_skill(tmp_path)
    registry = SkillRegistry()
    registry.discover(tmp_path)
    skill = registry.load_skill("review")
    assert skill is not None
    assert skill.scope == "project"
    assert registry.list_skills()[0].content == ""
    assert skill.content == "Review $ARGUMENTS\n"


def test_project_skill_precedes_same_named_global_skill(tmp_path):
    workspace = tmp_path / "workspace"
    global_root = tmp_path / "global"
    (workspace / ".git").mkdir(parents=True)
    _write_skill(workspace, body="project")
    global_skill = global_root / "review"
    global_skill.mkdir(parents=True)
    (global_skill / "SKILL.md").write_text(
        "---\nname: review\ndescription: Global\n---\nglobal\n", encoding="utf-8",
    )
    registry = SkillRegistry()
    registry.discover(workspace, global_dirs=[global_root])
    assert registry.load_skill("review").content == "project\n"


@pytest.mark.parametrize("frontmatter", [
    "disable-model-invocation: 'true'\n",
    "allowed-tools:\n  - shell(git *\n",
    "allowed-tools: false\n",
    "compatibility: ''\n",
    "license: 123\n",
    "metadata: {version: 1}\n",
    "user-invocable: maybe\n",
])
def test_registry_rejects_malformed_owned_fields(tmp_path, frontmatter):
    (tmp_path / ".git").mkdir()
    _write_skill(tmp_path, frontmatter=frontmatter)
    registry = SkillRegistry()
    registry.discover(tmp_path)
    assert registry.load_skill("review") is None


def test_registry_reads_space_separated_skill_tools_with_command_arguments(tmp_path):
    (tmp_path / ".git").mkdir()
    _write_skill(
        tmp_path,
        frontmatter=(
            "allowed-tools: Read Bash(git status:*)\ndisallowed-tools: Write\n"
            "license: Apache-2.0\ncompatibility: Requires Git\nmetadata: {version: '1.0'}\n"
        ),
    )
    registry = SkillRegistry()
    registry.discover(tmp_path)
    skill = registry.load_skill("review")
    assert skill.allowed_tools == ("Read", "Bash(git status:*)")
    assert skill.metadata == {"version": "1.0"}


def test_loading_uses_current_body_and_does_not_evaluate_it(tmp_path):
    _write_skill(tmp_path, body="old")
    registry = SkillRegistry()
    registry.discover(tmp_path)
    _write_skill(tmp_path, body="all=$ARGUMENTS first=$1 second=$2 value=!`pwd`")
    assert expand_arguments(registry.load_skill("review").content, "one two") == (
        "all=one two first=one second=two value=!`pwd`\n"
    )


@pytest.mark.parametrize("location", ["workspace", "home", "configured"])
async def test_skill_expansion_works_without_commands_or_sandbox(tmp_path, monkeypatch, location):
    import asyncio

    from XBotv2.agentloop.api.contracts import AGENT_LOOP
    from XBotv2.commands.api.contracts import COMMANDS
    from XBotv2.core.api.provider import ProviderUser
    from XBotv2.sandbox.api.models import SANDBOX
    from XBotv2.session.api.contracts import THREAD_EVENTS

    workspace = tmp_path / "workspace"
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    workspace.mkdir()
    directory = {"workspace": workspace, "home": home, "configured": workspace / "shared"}[location]
    _write_skill(directory, body="Review the proposed change. Input: $ARGUMENTS")
    plugins = [{"id": "commands", "disabled": True}, {"id": "sandbox", "disabled": True}]
    if location == "configured":
        plugins.append({"id": "skills", "config": {"global_dirs": ["shared/.agents/skills"]}})
    model = MockLLM([{"content": "Reviewed"}])
    scope = await thread_scope(
        paths=RuntimePaths.from_data_dir(tmp_path / "data"),
        workspace_root=workspace,
        llm_override=model,
        extra_plugins=plugins,
    )
    events = scope.require(THREAD_EVENTS).subscribe()
    try:
        assert not scope.has(COMMANDS)
        assert not scope.has(SANDBOX)
        assert scope.require(TOOLS).resolve("skill").disclosure_group == "skills"
        await scope.require(AGENT_LOOP).send_message("/review this change", "skill-input")
        async with asyncio.timeout(5):
            async for frame in events:
                if frame.event.kind == "turn_ended":
                    break
        user_text = [
            part.text for message in model.request_history[0].messages
            if isinstance(message, ProviderUser) for part in message.parts if part.kind == "text"
        ]
        assert any("Review the proposed change. Input: this change" in text for text in user_text)
    finally:
        await events.aclose()
        await scope.root.close()
