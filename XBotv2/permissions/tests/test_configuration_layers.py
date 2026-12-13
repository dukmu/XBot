"""Permission decisions use the same resolved tree as the policy API."""

import pytest
import yaml

from XBotv2.permissions.api.paths import PATH_PERMISSIONS
from XBotv2.config.api.events import PLUGIN_CONFIG_CHANGED
from XBotv2.core.api.errors import OperationError
from XBotv2.core.api.paths import RuntimePaths
from XBotv2.llm.impl.mock import MockLLM
from XBotv2.permissions.impl.commands import _set_rule
from XBotv2.runtime import open_runtime
from XBotv2.session.api.contracts import OpenSession, OpenThread, SESSIONS


def write_policy(path, *, rules, default="ask"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(
            [
                {
                    "id": "permissions",
                    "config": {
                        "default_decision": default,
                        "rules": [
                            {"tool_pattern": tool, "decision": decision} for tool, decision in rules
                        ],
                    },
                }
            ]
        ),
        encoding="utf-8",
    )


async def test_resolved_policy_and_agent_boundaries_through_loader(tmp_path, monkeypatch):
    monkeypatch.setenv("MINIMAX_API_TOKEN", "test")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test")
    paths = RuntimePaths.from_data_dir(tmp_path / "data")
    write_policy(
        paths.config_dir / "plugins.yaml",
        rules=[
            ("new_tool", "allow"),
            ("blocked", "deny"),
            ("edit", "allow"),
        ],
    )
    plain = tmp_path / "plain"
    workspace = tmp_path / "workspace"
    plain.mkdir()
    workspace.mkdir()
    write_policy(
        workspace / ".xbot" / "plugins.yaml",
        rules=[
            ("new_tool", "deny"),
            ("blocked", "allow"),
            ("edit", "allow"),
        ],
    )
    write_policy(
        paths.session("session-policy").config_file,
        rules=[
            ("new_tool", "allow"),
            ("blocked", "deny"),
            ("edit", "allow"),
        ],
        default="deny",
    )
    root = await open_runtime(paths=paths)
    manager = root.require(SESSIONS)

    async def open_session(sid, directory, agent=None):
        return await manager.open(
            OpenSession(
                sid,
                "main",
                str(directory),
                None,
                "new",
                False,
                selected_agent=agent,
                model_override=MockLLM(),
            )
        )

    try:
        global_scope = await open_session("global", plain)
        assert global_scope.permissions.check("new_tool") == "allow"
        assert global_scope.permissions.check("unknown") == "ask"
        assert global_scope.permissions.check("blocked") == "deny"
        global_scope.permissions.grant_once("blocked", {})
        assert global_scope.permissions.check("blocked") == "deny"

        workspace_scope = await open_session("workspace", workspace)
        assert workspace_scope.permissions.check("new_tool") == "deny"
        assert workspace_scope.permissions.check("blocked") == "allow"

        session_scope = await open_session("session-policy", workspace)
        assert session_scope.permissions.check("new_tool") == "allow"
        assert session_scope.permissions.check("blocked") == "deny"
        assert session_scope.permissions.check("unknown") == "deny"
        policy = session_scope.settings.plugin_config("permissions").effective
        assert policy["default_decision"] == "deny"

        await _set_rule(session_scope.settings, "new_tool", "ask")
        assert session_scope.permissions.check("new_tool") == "ask"
        session_scope.permissions.grant_once("new_tool", {})
        assert session_scope.permissions.check("new_tool") == "allow"
        session_scope.permissions.consume_once("new_tool", {})
        assert session_scope.permissions.check("new_tool") == "ask"
        assert (
            session_scope.settings.plugin_config("permissions").effective["default_decision"]
            == "deny"
        )

        parent = await open_session("parent", plain, "Explorer")
        assert parent.permissions.check("edit") == "deny"
        child = await manager.open_thread(
            OpenThread(
                "parent",
                "child",
                "main",
                str(plain),
                None,
                "new",
                False,
                selected_agent="default",
                model_override=MockLLM(),
            )
        )
        child.permissions.grant_once("edit", {})
        assert child.permissions.check("edit") == "deny"
    finally:
        await root.close()


async def test_subagent_path_override_preserves_its_configured_tool_policy(tmp_path):
    paths = RuntimePaths.from_data_dir(tmp_path / "data")
    paths.config_dir.mkdir(parents=True)
    (paths.config_dir / "plugins.yaml").write_text(
        """- id: permissions
  config:
    rules:
    - {tool_pattern: shell, decision: allow}
    agent_policies:
      reviewer:
        rules:
        - {tool_pattern: shell, decision: deny}
        paths:
          workspace_write: deny
""",
        encoding="utf-8",
    )
    agents = tmp_path / ".agents"
    agents.mkdir()
    (agents / "reviewer.md").write_text(
        "---\ndescription: Review the workspace\nmode: subagent\nplugin_config:\n  permissions:\n    paths:\n"
        "      external_read: deny\n---\nReview.\n",
        encoding="utf-8",
    )
    root = await open_runtime(paths=paths)
    try:
        manager = root.require(SESSIONS)
        parent = await manager.open(OpenSession(
            "permissions", "main", str(tmp_path), None, "new", False, model_override=MockLLM(),
        ))
        child = await manager.open_thread(OpenThread(
            "permissions", "child", "main", str(tmp_path), None, "new", False,
            selected_agent="reviewer", model_override=MockLLM(),
        ))
        assert parent.permissions.check("shell") == "allow"
        assert child.permissions.check("shell") == "deny"
        policy = child.require(PATH_PERMISSIONS).config
        assert (policy.external_read, policy.workspace_write) == ("deny", "deny")
    finally:
        await root.close()


async def test_session_policy_updates_each_live_thread_with_its_own_variables(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("MINIMAX_API_TOKEN", "test")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test")
    paths = RuntimePaths.from_data_dir(tmp_path / "data")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    write_policy(
        paths.session("shared").config_file,
        rules=[
            ("tool_$${thread_id}", "deny"),
            ("edit", "allow"),
            ("target", "ask"),
        ],
        default="allow",
    )
    root = await open_runtime(paths=paths)
    manager = root.require(SESSIONS)
    try:
        main = await manager.open(
            OpenSession(
                "shared",
                "main",
                str(workspace),
                None,
                "new",
                False,
                model_override=MockLLM(),
            )
        )

        async def child(name, agent="default"):
            return await manager.open_thread(
                OpenThread(
                    "shared",
                    name,
                    "main",
                    str(workspace),
                    None,
                    "new",
                    False,
                    selected_agent=agent,
                    model_override=MockLLM(),
                )
            )

        first = await child("first")
        second = await child("second", "Explorer")
        other = await manager.open(
            OpenSession(
                "other",
                "main",
                str(workspace),
                None,
                "new",
                False,
                model_override=MockLLM(),
            )
        )
        assert first.permissions.check("tool_first") == "deny"
        assert first.permissions.check("tool_second") == "allow"
        assert second.permissions.check("tool_second") == "deny"
        assert second.permissions.check("edit") == "deny"
        assert first.permissions.check("tool_main") == "deny"
        first.permissions.grant_once("tool_main", {})
        assert first.permissions.check("tool_main") == "deny"

        await _set_rule(first.settings, "target", "deny")
        permission_settings = first.settings.plugin_config("permissions")
        overrides = {
            "external_read": "deny",
            "resources": [{"path": "/tmp/$${thread_id}", "access": "readonly"}],
        }

        def broken_listener(_event):
            raise RuntimeError("temporary listener failure")

        remove_listener = main.on(PLUGIN_CONFIG_CHANGED, broken_listener, prepend=True)
        try:
            with pytest.raises(OperationError) as failure:
                await first.settings.replace_plugin_config(
                    "permissions", permission_settings.revision, {**permission_settings.overrides, "paths": overrides},
                )
            assert failure.value.code == "configuration_refresh_failed"
            assert failure.value.retryable
            assert main.require(PATH_PERMISSIONS).config.external_read == "readonly"
            assert second.require(PATH_PERMISSIONS).config.external_read == "deny"
        finally:
            remove_listener()

        saved = first.settings.plugin_config("permissions")
        assert saved.overrides["paths"] == overrides
        await first.settings.replace_plugin_config("permissions", saved.revision, saved.overrides)
        for scope, thread in ((main, "main"), (first, "first"), (second, "second")):
            assert scope.permissions.check("target") == "deny"
            assert (
                scope.settings.plugin_config("permissions").effective["rules"][1]["tool_pattern"]
                == f"tool_{thread}"
            )
            path_config = scope.require(PATH_PERMISSIONS).config
            assert path_config.external_read == "deny"
            assert {resource.path for resource in path_config.resources} == {f"/tmp/{thread}"}
        assert first.permissions.check("tool_first") == "deny"
        assert second.permissions.check("tool_second") == "deny"
        assert second.permissions.check("edit") == "deny"
        assert other.require(PATH_PERMISSIONS).config.external_read == "readonly"
        assert other.permissions.check("target") != "deny"
        later = await child("later")
        assert later.permissions.check("target") == "deny"
        assert later.permissions.check("tool_later") == "deny"
        assert later.require(PATH_PERMISSIONS).config.external_read == "deny"
        assert later.require(PATH_PERMISSIONS).config.resources[0].path == "/tmp/later"
    finally:
        await root.close()
