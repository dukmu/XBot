"""Sandbox policy with BubblewrapBackend for tool execution.

BubblewrapBackend controls the total lifecycle of sandboxed tool calls:
mount setup, process spawn, communication, cancellation, and result formatting.
Path access is enforced at the OS level through mount specifications, not
through Python-level path extraction and checking.
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Literal
from pydantic import JsonValue
from XBotv2.core.api.variables import RuntimeVariables
from XBotv2.core.api.tools import GuardDecision, ToolCall
from XBotv2.agentloop.api.contracts import ToolRegistration
from XBotv2.core.api.filesystem import PATH_ACCESS
from XBotv2.core.api.filesystem_worker import WORKER_PATH
from XBotv2.coretools.api.filesystem import resolve_operation
from XBotv2.sandbox.impl.bwrap import (
    BubblewrapBackend,
    SANDBOX_TMP,
    SandboxMountSpec,
    SandboxScratch,
    backend_available,
)
from XBotv2.sandbox.api.models import PathAccess, SandboxConfig, SandboxPort


@dataclass
class SandboxResourceRule:
    path: str
    access: PathAccess = "readonly"


class SandboxPolicy(SandboxPort):
    def __init__(
        self,
        config: SandboxConfig | None = None,
        *,
        data_root: Path | str = "/tmp/xbotv2-data",
        workspace_root: Path | str = "/tmp/xbotv2-workspace",
        session_root: Path | str | None = None,
        artifacts_root: Path | str | None = None,
        enabled: bool = True,
        network: bool = True,
        external_read: str = "readonly",
        external_write: str = "deny",
        workspace_read: str = "allow",
        workspace_write: str = "allow",
        variables: RuntimeVariables | None = None,
        artifacts=None,
        parent: SandboxPolicy | None = None,
        scratch: SandboxScratch | None = None,
    ) -> None:
        self.artifacts = artifacts
        self._enabled = enabled
        self._parent = parent
        self._scratch = parent._scratch if parent is not None else scratch or SandboxScratch()
        self.data_root = Path(data_root).resolve()
        self.workspace_root = Path(workspace_root).resolve()
        self.session_root = Path(session_root).resolve() if session_root is not None else None
        self.artifacts_root = Path(artifacts_root).resolve() if artifacts_root is not None else None
        self._network = network
        self.external_read = external_read
        self.external_write = external_write
        self.workspace_read = workspace_read
        self.workspace_write = workspace_write
        self.variables = variables or RuntimeVariables.from_roots(
            workspace=self.workspace_root,
            data_dir=self.data_root,
            session_dir=self.session_root,
        )
        self._rules: list[SandboxResourceRule] = []
        self._grants: list[SandboxResourceRule] = []
        self._once: list[SandboxResourceRule] = []

        if config:
            self._load_config(config)

    @property
    def enabled(self) -> bool:
        return self._enabled or (self._parent is not None and self._parent.enabled)

    @property
    def network(self) -> bool:
        return (not self._enabled or self._network) and (self._parent is None or self._parent.network)

    @property
    def _backend(self) -> BubblewrapBackend:
        return BubblewrapBackend(self.workspace_root, network=self.network)

    @property
    def backend_available(self) -> bool:
        return backend_available()

    def add_rule(self, path: str, access: PathAccess) -> SandboxResourceRule:
        rule = SandboxResourceRule(path=path, access=access)
        self._rules.insert(0, rule)
        return rule

    def replace_config(self, config: SandboxConfig) -> None:
        """Replace policy state without invalidating runtime references.

        The single ``_load_config`` loader owns how a config maps onto policy
        state, so a new ``SandboxConfig`` field can never be forgotten here
        (the previous hand-copied field list silently kept stale values).
        """
        self._rules = []
        self._load_config(config)

    def grant_resource(self, path: str, access: PathAccess, *, once: bool) -> bool:
        target = self.resolve_read_path(path).resolve()
        if (once and access == "deny") or not self.can_grant_resource(target, access):
            return False
        grants = self._once if once else self._grants
        grant = SandboxResourceRule(path=str(target), access=access)
        if grant in grants:
            grants.remove(grant)
        grants.insert(0, grant)
        return True

    def can_grant_resource(self, path: Path, access: PathAccess) -> bool:
        if not self.enabled:
            return False
        if access == "deny":
            return True
        target = path.resolve()
        write = access in {"allow", "readwrite"}
        if write and self._protected_write(path, target):
            return False
        if self._explicitly_denied(path, target):
            return False
        return self._parent is None or (
            self._parent._path_decision(target, write=False) == "allow"
            and (not write or self._parent._path_decision(target, write=True) == "allow")
        )

    # ------------------------------------------------------------------
    # Sandbox capabilities (system I/O isolated via bwrap)
    # ------------------------------------------------------------------

    async def run_shell_to_file(
        self,
        command: str,
        output: Path,
        *,
        shell=None,
        cwd=None,
    ) -> int:
        shell = shell or os.environ.get("SHELL")
        if not shell:
            raise RuntimeError("SHELL is not set in the XBot process environment")
        mounts = self._mount_specs()
        return await self._backend.run_to_file(
            [shell, "-lc", command],
            mounts,
            output,
            cwd=cwd,
        )

    async def run_shell(
        self,
        command: str,
        *,
        shell: str | None = None,
        cwd: str | None = None,
    ) -> str:
        shell = shell or os.environ.get("SHELL")
        if not shell:
            raise RuntimeError("SHELL is not set in the XBot process environment")
        spec = self._mount_specs()
        return await self._backend.run(
            [shell, "-lc", command],
            spec,
            cwd=cwd,
        )

    async def filesystem(self, operation: str, args: dict[str, JsonValue]) -> str:
        resolved = self.resolve_filesystem_args(operation, args)
        grants = self._matching_once(operation, resolved)
        if self.check_filesystem_access(operation, resolved, once=grants):
            raise PermissionError("Sandbox access denied for filesystem operation")
        request = json.dumps({"operation": operation, "args": resolved}, ensure_ascii=False)
        mounts = self._filesystem_mount_specs(operation, resolved, once=grants)
        for grant in grants:
            self._once.remove(grant)
        return await self._backend.run(
            ["python3", str(WORKER_PATH)],
            mounts,
            cwd="/",
            stdin=request,
        )

    # ------------------------------------------------------------------
    # Mount spec assembly
    # ------------------------------------------------------------------

    def _mount_specs(self) -> list[SandboxMountSpec]:
        if not self._enabled and self._parent is not None:
            return self._parent._mount_specs()
        mounts = self._local_mount_specs()
        if self._parent is not None and self._parent.enabled:
            return _intersect_mounts(mounts, self._parent._mount_specs())
        return mounts

    def _local_mount_specs(self, *, once: tuple[SandboxResourceRule, ...] = ()) -> list[SandboxMountSpec]:
        external_access = self._configured_mount_access(self.external_read, self.external_write)
        mounts = [
            SandboxMountSpec(
                Path("/"),
                Path("/"),
                external_access or "readonly",
                "dir",
                mask=external_access is None,
            ),
            SandboxMountSpec(self._scratch.path, SANDBOX_TMP, "readwrite", "dir"),
        ]
        if external_access is None:
            # A hidden host root still needs the interpreter, shell and shared libraries.
            for path in (
                "/usr",
                "/bin",
                "/sbin",
                "/lib",
                "/lib64",
                sys.base_prefix,
                "/etc/ld.so.cache",
                "/etc/alternatives",
                "/etc/ssl",
                "/etc/resolv.conf",
                "/etc/hosts",
                *(("/system", "/apex", "/vendor", "/product", "/odm", "/linkerconfig")
                  if sys.platform == "android" else ()),
            ):
                source = Path(path).resolve()
                if source.exists():
                    mounts.append(
                        SandboxMountSpec(source, Path(path), "readonly", _path_kind(str(source)))
                    )
        mounts.append(
            SandboxMountSpec(
                source=self.data_root,
                target=self.data_root,
                access="readonly",
                kind="dir",
            )
        )

        workspace_access = self._configured_mount_access(
            self.workspace_read,
            self.workspace_write,
        )
        if workspace_access is not None:
            mounts.append(
                SandboxMountSpec(
                    source=self.workspace_root,
                    target=self.workspace_root,
                    access=workspace_access,
                    kind="dir",
                )
            )
        else:
            mounts.append(
                SandboxMountSpec(
                    self.workspace_root,
                    self.workspace_root,
                    "readonly",
                    "dir",
                    mask=True,
                )
            )
        if self.session_root is not None:
            mounts.append(
                SandboxMountSpec(
                    source=self.session_root,
                    target=self.session_root,
                    access="readonly",
                    kind="dir",
                )
            )

        if self.artifacts_root is not None and self.artifacts_root.is_dir():
            mounts.append(
                SandboxMountSpec(
                    source=self.artifacts_root,
                    target=self.artifacts_root,
                    access="readonly",
                    kind="dir",
                )
            )

        for rule in reversed((*once, *self._grants, *self._rules)):
            resolved = self.resolve_resource_path(rule.path)
            if self.session_root is not None and Path(resolved).is_relative_to(self.session_root):
                continue
            kind = _path_kind(resolved)
            if rule.access == "readwrite":
                mounts.append(SandboxMountSpec(Path(resolved), Path(resolved), "readwrite", kind))
            elif rule.access == "readonly":
                mounts.append(SandboxMountSpec(Path(resolved), Path(resolved), "readonly", kind))
            elif rule.access == "allow":
                mounts.append(SandboxMountSpec(Path(resolved), Path(resolved), "readwrite", kind))

        worker = WORKER_PATH
        if not worker.is_relative_to(self.workspace_root):
            mounts.append(SandboxMountSpec(worker, worker, "readonly", "file"))

        # Runtime policy files stay immutable even when the workspace is writable.
        overlay = Path(self.variables["custom_config_dir"])
        if workspace_access == "readwrite":
            overlay.mkdir(parents=True, exist_ok=True)
        if overlay.is_dir():
            mounts.append(SandboxMountSpec(overlay, overlay, "readonly", "dir"))

        denied = self._denied_paths()
        if not denied:
            return mounts
        return [
            *(mount for mount in mounts if not any(mount.target.is_relative_to(path) for path in denied)),
            *(SandboxMountSpec(path, path, "readonly", _path_kind(str(path)), mask=True)
              for path in denied if denied.isdisjoint(path.parents)),
        ]

    def _filesystem_mount_specs(
        self,
        operation: str,
        args: dict[str, JsonValue],
        *,
        once: tuple[SandboxResourceRule, ...] = (),
    ) -> list[SandboxMountSpec]:
        """Add per-call mounts for approved paths outside the workspace.

        Mutations mount a parent directory because atomic replace, rename, and
        delete operate on directory entries. These mounts exist only for the
        trusted filesystem worker and do not expand shell access.
        """
        if not self._enabled and self._parent is not None:
            return self._parent._filesystem_mount_specs(operation, args)
        mounts = self._local_mount_specs(once=once)
        for field, access in PATH_ACCESS.get(operation, ()):
            value = args.get(field)
            if not isinstance(value, str):
                continue
            target = _absolute_path(Path(value))
            write = access == "write"
            if self._path_decision(target, write=write, once=once) != "allow":
                continue
            if target.is_relative_to(self.workspace_root) or (
                self.session_root is not None and target.is_relative_to(self.session_root)
            ) or self._inside_private_tmp(target):
                continue
            parent = _nearest_existing_parent(target)
            if parent == Path("/"):
                continue
            if write:
                resolved_target = target.resolve()
                mounts = [
                    mount for mount in mounts if mount.target not in {target, resolved_target}
                ]
            required_access = "readwrite" if write else "readonly"
            if not _mount_covers(mounts, parent, write=write):
                mounts.append(
                    SandboxMountSpec(
                        source=parent,
                        target=parent,
                        access=required_access,
                        kind="dir",
                    )
                )
        if self._parent is not None and self._parent.enabled:
            return _intersect_mounts(mounts, self._parent._filesystem_mount_specs(operation, args))
        return mounts

    # ------------------------------------------------------------------
    # Path helpers
    # ------------------------------------------------------------------

    def resolve_resource_path(self, path: str) -> str:
        p = Path(path)
        return str(p.resolve() if p.is_absolute() else (self.data_root / p).resolve())

    def resolve_read_path(self, path: str) -> Path:
        p = Path(path)
        if p.is_absolute():
            return _absolute_path(p)
        return _absolute_path(self.workspace_root / p)

    def resolve_write_path(self, path: str) -> Path:
        p = Path(path)
        if p.is_absolute():
            return _absolute_path(p)
        return _absolute_path(self.workspace_root / p)

    def resolve_filesystem_args(
        self,
        operation: str,
        args: dict[str, JsonValue],
    ) -> dict[str, JsonValue]:
        resolved = dict(args)
        for field, access in PATH_ACCESS.get(operation, ()):
            value = args.get(field)
            if not isinstance(value, str):
                continue
            if self.artifacts is not None:
                value = self.artifacts.resolve_model_path(value)
            write = access == "write"
            path = self.resolve_write_path(value) if write else self.resolve_read_path(value)
            resolved[field] = str(path)
        return resolved

    def check_filesystem_access(
        self,
        operation: str,
        args: dict[str, JsonValue],
        *,
        once: tuple[SandboxResourceRule, ...] | None = None,
    ) -> list[dict[str, JsonValue]]:
        if not self.enabled:
            return []
        resolved = self.resolve_filesystem_args(operation, args)
        if once is None:
            once = self._matching_once(operation, resolved)
        decisions = []
        for field, access in PATH_ACCESS.get(operation, ()):
            value = resolved.get(field)
            if not isinstance(value, str):
                continue
            write = access == "write"
            decision = self._path_decision(Path(value), write=write, once=once)
            if decision != "allow":
                decisions.append(
                    {
                        "field": field,
                        "path": value,
                        "write": write,
                        "decision": decision,
                    }
                )
        return decisions

    def _matching_once(self, operation: str, args: dict[str, JsonValue]) -> tuple[SandboxResourceRule, ...]:
        if not self._enabled or not self._once:
            return ()
        matches = []
        for field, access in PATH_ACCESS.get(operation, ()):
            value = args.get(field)
            if not isinstance(value, str):
                continue
            target = Path(value).resolve()
            write = access == "write"
            if self._path_decision(Path(value), write=write) == "allow":
                continue
            grant = next((
                rule for rule in self._once
                if target.is_relative_to(rule.path)
                and _access_decision(rule.access, write=write) == "allow"
                and self.can_grant_resource(Path(rule.path), rule.access)
            ), None)
            if grant is not None and grant not in matches:
                matches.append(grant)
        return tuple(matches)

    def check_tool_access(
        self,
        tool_name: str,
        args: dict[str, JsonValue],
    ) -> list[dict[str, JsonValue]]:
        operation = resolve_operation(tool_name, args)
        return self.check_filesystem_access(operation, args) if operation else []

    def make_guard(
        self,
    ) -> Callable[[ToolCall, ToolRegistration], GuardDecision | None]:
        """Return a monotonic execution guard for the tool pipeline.

        The guard receives ``(tool_call, entry)`` and returns ``None`` to
        let the call through (including an escalated shell — the permission
        layer owns that approval), or a ``deny`` :class:`GuardDecision` when
        the policy rejects a path.  Enforcement-only: the sandbox never
        asks; human approval is exclusively the permission layer's job.
        """

        return self._guard

    def _guard(self, tool_call: ToolCall, _entry: ToolRegistration) -> GuardDecision | None:
        if not self.enabled:
            return None
        args = dict(tool_call.args or {})
        issues = self.check_tool_access(tool_call.name, args)
        if not issues:
            return None
        details = "; ".join(
            f"{'write' if issue['write'] else 'read'} access: {issue['path']}" for issue in issues
        )
        return GuardDecision("deny", f"Sandbox denied {details}", source="sandbox")

    def _denied_paths(self) -> set[Path]:
        return {
            Path(self.resolve_resource_path(rule.path))
            for rule in (*self._grants, *self._rules) if rule.access == "deny"
        }

    def _explicitly_denied(self, path: Path, target: Path) -> bool:
        return any(path.is_relative_to(root) or target.is_relative_to(root) for root in self._denied_paths())

    def _protected_write(self, lexical: Path, target: Path) -> bool:
        roots = (self.data_root, self.workspace_root / ".xbot", self.session_root, self.artifacts_root)
        managed = (Path(root) for root in self.artifacts.managed_roots()) if self.artifacts is not None else ()
        return any(
            root is not None and (lexical.is_relative_to(root) or target.is_relative_to(root))
            for root in (*roots, *managed)
        )

    def _path_decision(
        self, path: Path, *, write: bool, once: tuple[SandboxResourceRule, ...] = (),
    ) -> str:
        if self._parent is not None and self._parent._path_decision(path, write=write) != "allow":
            return "deny"
        if not self._enabled:
            return "allow"
        lexical = _absolute_path(path)
        target = path.resolve()
        if self._explicitly_denied(lexical, target):
            return "deny"
        if self._inside_private_tmp(lexical):
            return "allow"
        if write and self._protected_write(lexical, target):
            return "deny"
        if self.artifacts is not None and any(
            target.is_relative_to(Path(root)) for root in self.artifacts.managed_roots()
        ):
            return "deny" if write else "allow"
        if self.session_root is not None and target.is_relative_to(self.session_root):
            return "deny" if write else "allow"
        if self.artifacts_root is not None and target.is_relative_to(self.artifacts_root):
            return "deny" if write else "allow"
        for rule in sorted(
            (*once, *self._grants, *self._rules),
            key=lambda rule: len(Path(self.resolve_resource_path(rule.path)).parts),
            reverse=True,
        ):
            rule_path = Path(self.resolve_resource_path(rule.path))
            if target.is_relative_to(rule_path):
                return _access_decision(rule.access, write=write)
        return _access_decision(self._configured_access(target, write=write), write=write)

    def _inside_private_tmp(self, path: Path) -> bool:
        if not self.enabled or not path.is_relative_to(SANDBOX_TMP):
            return False
        explicit = [self.workspace_root, self.data_root, self.session_root, self.artifacts_root]
        explicit.extend(Path(self.resolve_resource_path(rule.path)) for rule in (*self._once, *self._grants, *self._rules))
        return not any(
            root is not None and root.is_relative_to(SANDBOX_TMP) and path.is_relative_to(root)
            for root in explicit
        )

    def _configured_access(self, path: Path | None, *, write: bool) -> str:
        if path is not None and path.is_relative_to(self.workspace_root):
            return self.workspace_write if write else self.workspace_read
        return self.external_write if write else self.external_read

    def default_access(self, *, workspace: bool, write: bool) -> str:
        path = self.workspace_root if workspace else None
        return self._inherited_default_access(path, write=write)

    def _inherited_default_access(self, path: Path | None, *, write: bool) -> str:
        if not self._enabled:
            return self._parent._inherited_default_access(path, write=write) if self._parent else "allow"
        access = self._configured_access(path, write=write)
        if self._parent is None or _access_decision(access, write=write) == "deny":
            return access
        inherited = self._parent._inherited_default_access(path, write=write)
        return inherited if _access_decision(inherited, write=write) == "deny" else access

    @staticmethod
    def _configured_mount_access(
        read_access: str,
        write_access: str,
    ) -> Literal["readonly", "readwrite"] | None:
        if _access_decision(write_access, write=True) == "allow":
            return "readwrite"
        if _access_decision(read_access, write=False) == "allow":
            return "readonly"
        return None

    def describe(self) -> str:
        if self.enabled:
            available = "available" if self.backend_available else "unavailable"
            return (
                f"Sandbox enabled (bwrap: {available}). Workspace: {self.workspace_root}. "
                f"Workspace access: read={self.default_access(workspace=True, write=False)}, "
                f"write={self.default_access(workspace=True, write=True)}. External access: "
                f"read={self.default_access(workspace=False, write=False)}, "
                f"write={self.default_access(workspace=False, write=True)}. "
                f"Network access: {'enabled' if self.network else 'disabled'}."
            )
        return f"Sandbox disabled. Workspace: {self.workspace_root}."

    # ------------------------------------------------------------------
    # Config loading / serialisation
    # ------------------------------------------------------------------

    def _load_config(self, config: SandboxConfig) -> None:
        self._enabled = config.enabled
        self._network = config.network
        self.external_read = config.external_read
        self.external_write = config.external_write
        self.workspace_read = config.workspace_read
        self.workspace_write = config.workspace_write
        for resource in config.resources:
            self._rules.append(SandboxResourceRule(path=resource.path, access=resource.access))

    def export_config(self) -> dict[str, JsonValue]:
        """Serialize the live sandbox config back to the format
        used by global, session, and workspace configuration."""
        d: dict[str, JsonValue] = {
            "enabled": self._enabled,
            "network": self._network,
            "external_read": self.external_read,
            "external_write": self.external_write,
            "workspace_read": self.workspace_read,
            "workspace_write": self.workspace_write,
        }
        rules = [
            {"path": r.path, "access": r.access}
            for r in self._rules
            if r.path != str(self.workspace_root)
            and (self.session_root is None or r.path != str(self.session_root))
        ]
        if rules:
            d["resources"] = rules
        return d

    def save(self, path: Path | str) -> None:
        """Persist the live sandbox config to *path* as YAML.

        The file is written atomically: a temporary sibling is
        created, populated, and then renamed over *path*.
        """

        import tempfile

        import yaml

        target = Path(path)
        content = yaml.safe_dump(
            self.export_config(),
            allow_unicode=True,
            sort_keys=False,
            default_flow_style=False,
        )
        fd, tmp = tempfile.mkstemp(dir=str(target.parent), prefix=".sandbox-", suffix=".tmp")
        try:
            os.write(fd, content.encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, str(target))


def _path_kind(path_str: str) -> Literal["file", "dir"]:
    p = Path(path_str)
    if p.exists() and p.is_file():
        return "file"
    return "dir"


def _intersect_mounts(
    local: list[SandboxMountSpec], ceiling: list[SandboxMountSpec],
) -> list[SandboxMountSpec]:
    """Intersect the actual bind/mask trees at every mount boundary."""
    def index(specs):
        result = {}
        for spec in specs:
            if spec.target != Path("/") or spec.target not in result:
                result[spec.target] = spec
        return result

    def binding(specs, path):
        for target in (path, *path.parents):
            spec = specs.get(target)
            if spec is not None:
                return spec, spec.source / path.relative_to(target)
        raise ValueError(f"No sandbox root covers {path}")

    own, parent = index(local), index(ceiling)
    mounts = []
    for target in sorted(own.keys() | parent.keys(), key=lambda path: (len(path.parts), str(path))):
        left, source = binding(own, target)
        right, parent_source = binding(parent, target)
        access = "readonly" if "readonly" in (left.access, right.access) else "readwrite"
        exact = own.get(target) or parent[target]
        mounts.append(SandboxMountSpec(
            source, target, access, exact.kind,
            mask=left.mask or right.mask or source != parent_source,
        ))
    return mounts


def _nearest_existing_parent(path: Path) -> Path:
    parent = path.parent
    while parent != parent.parent and not parent.exists():
        parent = parent.parent
    return parent


def _mount_covers(
    mounts: list[SandboxMountSpec],
    path: Path,
    *,
    write: bool,
) -> bool:
    return any(
        (mount.kind == "dir" and path.is_relative_to(mount.target))
        and (not write or mount.access == "readwrite")
        for mount in mounts
    )


def _absolute_path(path: Path) -> Path:
    return Path(os.path.abspath(path.expanduser()))


def _access_decision(access: str, *, write: bool) -> str:
    """Enforce-only access decision: no approval channel in the sandbox.

    ``allow``/``readwrite`` permit the access, ``readonly`` permits reads
    only, and every other value (including legacy ``ask``) fails closed to
    ``deny``.  Human approval belongs to the permission layer, never here.
    """
    if access in {"allow", "readwrite"}:
        return "allow"
    if not write and access == "readonly":
        return "allow"
    return "deny"
