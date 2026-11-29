"""Canonical permission-policy evaluation."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from functools import cache, partial
from pydantic import JsonValue
from XBotv2.core.api.variables import RuntimeVariables
from XBotv2.permissions.api.models import (
    PermissionDecision,
    PermissionPathResolver,
    PermissionPolicy,
    PermissionRule,
    PermissionsPort,
)
from XBotv2.permissions.impl.patterns import compile_pattern, fullmatch, matching_budget
from XBotv2.permissions.impl.rules import effective_args, resolved_paths


def _permission_value(value: JsonValue) -> str:
    if isinstance(value, (Mapping, list, tuple)):
        try:
            return json.dumps(
                value,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            )
        except (TypeError, ValueError) as exc:
            raise ValueError("Permission parameters must be JSON-compatible") from exc
    return str(value)


def _validate_rule(rule: PermissionRule) -> None:
    compile_pattern(rule.tool_pattern)
    for pattern in rule.param_patterns.values():
        compile_pattern(pattern)
    if rule.path_scope is not None:
        compile_pattern(rule.path_scope)


def _grant_rule(
    tool_name: str, param_patterns: Mapping[str, str], path_scope: str | None,
) -> PermissionRule:
    if not tool_name.strip():
        raise ValueError("Permission tool name must not be empty")
    return PermissionRule(
        tool_pattern=re.escape(tool_name),
        param_patterns={
            str(name): str(pattern) for name, pattern in param_patterns.items()
        },
        path_scope=path_scope,
        decision="allow",
    )


class PermissionSystem:
    """Evaluate canonical policies with deny/grant/allow/ask precedence."""

    def __init__(
        self,
        policy: PermissionPolicy | None = None,
        *,
        policies: Sequence[PermissionPolicy] = (),
        variables: RuntimeVariables | None = None,
        parent: PermissionsPort | None = None,
        artifacts=None,
    ) -> None:
        self.artifacts = artifacts
        self.variables = variables or RuntimeVariables()
        self.parent = parent
        self._policies: tuple[PermissionPolicy, ...] = ()
        self._session_grants: tuple[PermissionRule, ...] = ()
        self._once_grants: list[PermissionRule] = []
        initial = (policy,) if policy is not None else ()
        self.replace_policies((*initial, *policies))

    def replace_policies(self, policies: Sequence[PermissionPolicy]) -> None:
        resolved = tuple(policies)
        for policy in resolved:
            for rule in policy.rules:
                _validate_rule(rule)
        self._policies = resolved

    def replace_session_grants(self, grants: Sequence[PermissionRule]) -> None:
        resolved = tuple(grants)
        for rule in resolved:
            if rule.decision != "allow":
                raise ValueError("Session permission grants must allow")
            _validate_rule(rule)
        self._session_grants = resolved

    def grant_once(
        self, tool_name: str, param_patterns: dict[str, str], *, path_scope: str | None = None,
    ) -> None:
        rule = _grant_rule(tool_name, param_patterns, path_scope)
        _validate_rule(rule)
        if rule not in self._once_grants:
            self._once_grants.append(rule)

    def check(
        self,
        tool_name: str,
        args: dict[str, JsonValue] | None = None,
        *,
        inherited: bool = False,
        path_resolver: PermissionPathResolver | None = None,
    ) -> PermissionDecision:
        with matching_budget():
            effective = effective_args(
                tool_name,
                args or {},
                self.variables.get("workspace"),
            )
            if self.parent is not None and path_resolver is None:
                path_resolver = self._path_resolver(tool_name, effective)
            local = self._check_local(tool_name, effective, path_resolver)
            if local == "deny":
                return "deny"
            parent = self.parent.check(
                tool_name, effective, inherited=True, path_resolver=path_resolver,
            ) if self.parent is not None else "allow"
            if parent == "deny":
                return "deny"
            if not inherited and self._matches_grant(tool_name, effective, path_resolver=path_resolver):
                return "allow"
            return "ask" if "ask" in (parent, local) else "allow"

    def _check_local(
        self,
        tool_name: str,
        args: dict[str, JsonValue],
        path_resolver: PermissionPathResolver | None = None,
    ) -> PermissionDecision:
        if any(
            rule.decision == "deny" and self._rule_matches(rule, tool_name, args, path_resolver)
            for policy in self._policies
            for rule in policy.rules
        ):
            return "deny"
        decisions = tuple(
            self._policy_decision(policy, tool_name, args, path_resolver)
            for policy in self._policies
        )
        if "deny" in decisions:
            return "deny"
        if "ask" in decisions:
            return "ask"
        return "allow"

    def _matches_grant(
        self, tool_name: str, args: dict[str, JsonValue], *, constrain_param: str | None = None,
        path_resolver: PermissionPathResolver | None = None,
    ) -> bool:
        return any(
            (constrain_param is None or (
                rule.approval_kind == "sandbox_escape" and constrain_param in rule.param_patterns
            ))
            and self._rule_matches(rule, tool_name, args, path_resolver)
            for grants in (self._once_grants, self._session_grants)
            for rule in grants
        )

    def _policy_decision(
        self,
        policy: PermissionPolicy,
        tool_name: str,
        args: dict[str, JsonValue],
        path_resolver: PermissionPathResolver | None,
    ) -> PermissionDecision:
        for decision in ("allow", "ask"):
            if any(
                rule.decision == decision
                and self._rule_matches(rule, tool_name, args, path_resolver)
                for rule in policy.rules
            ):
                return decision
        return policy.default_decision

    def consume_once(self, tool_name: str, args: dict[str, JsonValue]) -> None:
        with matching_budget():
            effective = effective_args(
                tool_name,
                args,
                self.variables.get("workspace"),
            )
            for index, grant in enumerate(self._once_grants):
                if self._rule_matches(grant, tool_name, effective):
                    self._once_grants.pop(index)
                    break

    def explicit_allow(
        self,
        tool_name: str,
        args: dict[str, JsonValue] | None = None,
        *,
        constrain_param: str | None = None,
        inherited: bool = False,
        path_resolver: PermissionPathResolver | None = None,
    ) -> bool:
        with matching_budget():
            effective = effective_args(
                tool_name,
                args or {},
                self.variables.get("workspace"),
            )
            if self.parent is not None and path_resolver is None:
                path_resolver = self._path_resolver(tool_name, effective)
            if self._check_local(tool_name, effective, path_resolver) == "deny":
                return False
            if not inherited and self._matches_grant(
                tool_name, effective, constrain_param=constrain_param, path_resolver=path_resolver,
            ):
                return self.parent is None or self.parent.check(
                    tool_name, effective, inherited=True, path_resolver=path_resolver,
                ) != "deny"
            if self.parent is not None and not self.parent.explicit_allow(
                tool_name,
                effective,
                constrain_param=constrain_param,
                inherited=True,
                path_resolver=path_resolver,
            ):
                return False
            return any(
                rule.decision == "allow"
                and (constrain_param is None or constrain_param in rule.param_patterns)
                and self._rule_matches(rule, tool_name, effective, path_resolver)
                for policy in self._policies
                for rule in policy.rules
            )

    def _path_resolver(self, tool_name: str, args: dict[str, JsonValue]) -> PermissionPathResolver:
        # Every ancestor evaluates the filesystem target in the requesting thread's workspace.
        return cache(partial(resolved_paths, tool_name, args, self.variables.get("workspace"), self.artifacts))

    def _rule_matches(
        self,
        rule: PermissionRule,
        tool_name: str,
        args: dict[str, JsonValue],
        path_resolver: PermissionPathResolver | None = None,
    ) -> bool:
        if not fullmatch(rule.tool_pattern, tool_name):
            return False
        if not all(
            name in args and fullmatch(pattern, _permission_value(args[name]))
            for name, pattern in rule.param_patterns.items()
        ):
            return False
        return rule.path_scope is None or self._all_paths_match(
            rule.path_scope,
            tool_name,
            args,
            path_resolver,
        )

    def _all_paths_match(
        self,
        scope: str,
        tool_name: str,
        args: dict[str, JsonValue],
        path_resolver: PermissionPathResolver | None,
    ) -> bool:
        try:
            paths = (
                path_resolver() if path_resolver is not None
                else resolved_paths(tool_name, args, self.variables.get("workspace"), self.artifacts)
            )
        except (OSError, RuntimeError, ValueError):
            return False
        return bool(paths) and all(fullmatch(scope, path) for path in paths.values())


__all__ = ["PermissionSystem"]
