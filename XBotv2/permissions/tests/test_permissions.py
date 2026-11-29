"""Permission evaluation over canonical typed policies and grants."""

import re
import pytest
from XBotv2.core.api.tools import ToolCall
from XBotv2.core.api.variables import RuntimeVariables
from XBotv2.permissions.api.models import PermissionPolicy, PermissionRule
from XBotv2.permissions.impl.rules import permission_rule_for_tool_call
from XBotv2.permissions.impl.system import PermissionSystem


def _policy(
    *rules: PermissionRule,
    default: str = "ask",
) -> PermissionPolicy:
    return PermissionPolicy(rules=rules, default_decision=default)


def _rule(tool: str, decision: str, **params: str) -> PermissionRule:
    return PermissionRule(
        tool_pattern=tool,
        param_patterns=params,
        decision=decision,
    )


def test_policy_default_is_explicit_and_deny_has_precedence():
    permissions = PermissionSystem(_policy(
        _rule(".*", "allow"),
        _rule("shell", "deny"),
        default="ask",
    ))

    assert permissions.check("read") == "allow"
    assert permissions.check("shell") == "deny"
    assert PermissionSystem(_policy(default="deny")).check("unknown") == "deny"


def test_parent_and_child_policies_form_a_restrictive_intersection():
    parent = PermissionSystem(_policy(_rule("shell", "deny"), default="allow"))
    child = PermissionSystem(
        _policy(_rule("shell", "allow"), default="allow"), parent=parent,
    )
    assert child.check("shell") == "deny"

    parent.replace_policies((_policy(_rule("shell", "allow")),))
    child.replace_policies((_policy(_rule("shell", "allow")),))
    assert child.check("shell") == "allow"


def test_child_approval_can_satisfy_inherited_ask_without_sharing_grants():
    parent = PermissionSystem(_policy(default="ask"))
    child = PermissionSystem(_policy(default="allow"), parent=parent)
    sibling = PermissionSystem(_policy(default="allow"), parent=parent)
    grandchild = PermissionSystem(_policy(default="allow"), parent=child)
    assert child.check("read") == "ask"
    child.grant_once("read", {})
    assert child.check("read") == "allow"
    assert parent.check("read") == "ask"
    assert sibling.check("read") == grandchild.check("read") == "ask"

    parent.grant_once("read", {})
    child.consume_once("read", {})
    assert parent.check("read") == "allow"
    assert child.check("read") == "ask"

    child.grant_once("read", {})
    parent.replace_policies((_policy(_rule("read", "deny")),))
    assert child.check("read") == "deny"


def test_parent_path_rule_uses_childs_resolved_target(tmp_path):
    parent = PermissionSystem(_policy(PermissionRule(
        tool_pattern="read", path_scope=re.escape(str(tmp_path / "child" / "private.txt")),
        decision="deny",
    )), variables=RuntimeVariables({"workspace": tmp_path / "parent"}))
    child = PermissionSystem(_policy(default="allow"), parent=parent,
                             variables=RuntimeVariables({"workspace": tmp_path / "child"}))
    assert parent.check("read", {"path": "private.txt"}) == "ask"
    child.grant_once("read", {})
    assert child.check("read", {"path": "private.txt"}) == "deny"


def test_parameter_rules_require_every_declared_parameter():
    permissions = PermissionSystem(_policy(
        _rule("edit", "allow", path=r"notes\.md", mode="write"),
    ))

    assert permissions.check("edit", {"path": "notes.md", "mode": "write"}) == "allow"
    assert permissions.check("edit", {"path": "notes.md"}) == "ask"
    assert permissions.check("edit", {"path": "other.md", "mode": "write"}) == "ask"


def test_once_grant_is_consumed_only_for_the_matching_call():
    permissions = PermissionSystem(_policy(default="ask"))
    arguments = {"path": "report.txt", "content": "done"}
    permissions.grant_once("edit", {"path": r"report\.txt", "content": "done"})

    assert permissions.check("edit", {**arguments, "content": "other"}) == "ask"
    assert permissions.check("edit", arguments) == "allow"
    permissions.consume_once("edit", arguments)
    assert permissions.check("edit", arguments) == "ask"


def test_deny_policy_cannot_be_overridden_by_a_grant():
    permissions = PermissionSystem(_policy(_rule("edit", "deny")))
    permissions.grant_once("edit", {"path": r"report\.txt"})
    assert permissions.check("edit", {"path": "report.txt"}) == "deny"


def test_rule_for_call_uses_tool_owned_selectors_and_typed_decision():
    call = ToolCall(id="call-1", name="edit", args={
        "path": "notes.md",
        "mode": "write",
        "content": "large private document",
    })
    rule = permission_rule_for_tool_call(
        call,
        selectors=("path", "mode"),
        decision="allow",
    )

    assert rule == PermissionRule(
        tool_pattern="edit",
        param_patterns={"mode": "write", "path": r"notes\.md"},
        decision="allow",
    )
    assert "content" not in rule.param_patterns


def test_rule_for_undeclared_tool_constrains_all_scalar_arguments():
    rule = permission_rule_for_tool_call(
        ToolCall(id="call-1", name="custom", args={
            "target": "a",
            "new_argument": "b",
            "nested": {"secret": "not a scalar"},
        }),
        decision="allow",
    )
    assert rule.param_patterns == {"new_argument": "b", "target": "a"}


def test_workspace_path_scope_checks_all_paths_and_resolves_symlinks(tmp_path):
    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside"
    workspace.mkdir()
    outside.mkdir()
    (workspace / "link").symlink_to(outside, target_is_directory=True)
    permissions = PermissionSystem(
        _policy(PermissionRule(
            tool_pattern="(?:read|edit|path|search)",
            path_scope=re.escape(str(workspace)) + r"/.*",
            decision="allow",
        )),
        variables=RuntimeVariables({"workspace": workspace}),
    )

    assert permissions.check("edit", {"path": "notes.md", "mode": "write"}) == "allow"
    assert permissions.check("edit", {"path": "../outside/x", "mode": "write"}) == "ask"
    assert permissions.check("edit", {"path": "link/x", "mode": "write"}) == "ask"


def test_invalid_patterns_are_rejected_when_policy_is_installed():
    with pytest.raises(ValueError, match="Invalid permission regular expression"):
        PermissionSystem(_policy(_rule("[", "allow")))
    with pytest.raises(ValueError, match="Invalid permission regular expression"):
        PermissionSystem(_policy(PermissionRule(
            tool_pattern="edit",
            path_scope="[",
            decision="allow",
        )))


def test_path_scope_is_a_full_match_regex_over_resolved_paths(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    permissions = PermissionSystem(_policy(PermissionRule(
        tool_pattern="edit",
        path_scope=re.escape(str(workspace)) + r"/notes-.*\.md",
        decision="allow",
    )), variables=RuntimeVariables({"workspace": workspace}))

    assert permissions.check("edit", {
        "path": str(workspace / "notes-one.md"), "mode": "write",
    }) == "allow"
    assert permissions.check("edit", {
        "path": str(workspace / "notes-one.txt"), "mode": "write",
    }) == "ask"


def test_single_dollar_braces_survive_config_expansion_for_regex_matching(tmp_path):
    literal_dir = tmp_path / "${workspace}"
    literal_dir.mkdir()
    pattern = r".*/\$\{workspace\}/literal\.md"
    expanded = RuntimeVariables({"workspace": tmp_path}).expand_config(pattern)
    assert expanded == pattern

    permissions = PermissionSystem(_policy(PermissionRule(
        tool_pattern="edit",
        path_scope=expanded,
        decision="allow",
    )), variables=RuntimeVariables({"workspace": tmp_path}))
    assert permissions.check("edit", {
        "path": str(literal_dir / "literal.md"), "mode": "write",
    }) == "allow"


def test_shell_omitted_cwd_is_matched_against_runtime_workspace(tmp_path):
    workspace = str(tmp_path.resolve())
    permissions = PermissionSystem(
        _policy(_rule("shell", "allow", cwd=re.escape(workspace))),
        variables=RuntimeVariables({"workspace": workspace}),
    )
    assert permissions.check("shell", {"command": "pwd"}) == "allow"
