"""Translate the effective filesystem permissions into sandbox mounts."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Literal
from pydantic import JsonValue
from XBotv2.core.api.variables import RuntimeVariables
from XBotv2.core.api.filesystem import PATH_ACCESS
from XBotv2.core.api.filesystem_worker import WORKER_PATH
from XBotv2.core.api.process import shell_invocation
from XBotv2.permissions.api.paths import PathAccess, PathPermissionsPort, PathResource
from XBotv2.sandbox.impl.bwrap import (
    BubblewrapBackend,
    SANDBOX_TMP,
    SandboxMountSpec,
    SandboxScratch,
    backend_available,
)
from XBotv2.sandbox.api.models import SandboxConfig, SandboxPort


class SandboxExecutor(SandboxPort):
    def __init__(
        self, config: SandboxConfig, *, paths: PathPermissionsPort,
        variables: RuntimeVariables | None = None,
        parent: SandboxExecutor | None = None, scratch: SandboxScratch | None = None,
    ) -> None:
        self.paths = paths
        self._config = config
        self._parent = parent
        self._scratch = parent._scratch if parent is not None else scratch or SandboxScratch()
        self.variables = variables or RuntimeVariables.from_roots(
            workspace=paths.workspace_root,
            data_dir=paths.data_root,
            session_dir=paths.session_root,
        )

    @property
    def enabled(self) -> bool:
        return self._config.enabled or (self._parent is not None and self._parent.enabled)

    @property
    def network(self) -> bool:
        return (not self._config.enabled or self._config.network) and (self._parent is None or self._parent.network)

    @property
    def _backend(self) -> BubblewrapBackend:
        return BubblewrapBackend(self.paths.workspace_root, network=self.network)

    @property
    def backend_available(self) -> bool:
        return backend_available()

    def replace_config(self, config: SandboxConfig) -> None:
        self._config = config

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
        args, stdin = shell_invocation(shell, command)
        return await self._backend.run_to_file(
            args,
            self._mount_specs(),
            output,
            cwd=cwd,
            stdin=stdin,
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
        args, stdin = shell_invocation(shell, command)
        return await self._backend.run(
            args,
            self._mount_specs(),
            cwd=cwd,
            stdin=stdin,
        )

    async def filesystem(self, operation: str, args: dict[str, JsonValue]) -> str | dict[str, JsonValue]:
        if not self.enabled:
            return await self.paths.filesystem(operation, args)
        resolved = self.resolve_filesystem_args(operation, args)
        grants = self.paths.authorize_filesystem(operation, resolved, temporary=SANDBOX_TMP)
        request = json.dumps({"operation": operation, "args": resolved}, ensure_ascii=False)
        return await self._backend.run(
            ["python3", str(WORKER_PATH)],
            self._filesystem_mount_specs(operation, resolved, once=grants),
            cwd="/",
            stdin=request,
        )

    def _mount_specs(self) -> list[SandboxMountSpec]:
        mounts = self._local_mount_specs()
        if self._parent is not None:
            return _intersect_mounts(mounts, self._parent._mount_specs())
        return mounts

    def _local_mount_specs(
        self, *, once: tuple[PathResource, ...] = (), filesystem_worker: bool = False,
    ) -> list[SandboxMountSpec]:
        external_access = self._configured_mount_access(self.paths.config.external_read, self.paths.config.external_write)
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
            # Only the trusted worker needs XBot's interpreter prefix. On Android
            # the prefix also supplies the platform shell and shared libraries.
            runtime_paths = (sys.base_prefix,) if filesystem_worker or sys.platform == "android" else ()
            for path in (
                "/usr",
                "/bin",
                "/sbin",
                "/lib",
                "/lib64",
                *runtime_paths,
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
                source=self.paths.data_root,
                target=self.paths.data_root,
                access="readonly",
                kind="dir",
            )
        )

        workspace_access = self._configured_mount_access(
            self.paths.config.workspace_read,
            self.paths.config.workspace_write,
        )
        if workspace_access is not None:
            mounts.append(
                SandboxMountSpec(
                    source=self.paths.workspace_root,
                    target=self.paths.workspace_root,
                    access=workspace_access,
                    kind="dir",
                )
            )
        else:
            mounts.append(
                SandboxMountSpec(
                    self.paths.workspace_root,
                    self.paths.workspace_root,
                    "readonly",
                    "dir",
                    mask=True,
                )
            )
        if self.paths.session_root is not None:
            mounts.append(
                SandboxMountSpec(
                    source=self.paths.session_root,
                    target=self.paths.session_root,
                    access="readonly",
                    kind="dir",
                )
            )

        if self.paths.artifacts_root is not None and self.paths.artifacts_root.is_dir():
            mounts.append(
                SandboxMountSpec(
                    source=self.paths.artifacts_root,
                    target=self.paths.artifacts_root,
                    access="readonly",
                    kind="dir",
                )
            )

        for rule in reversed(self.paths.resolved_resources(once)):
            if rule.access == "deny":
                continue
            path = Path(rule.path)
            writable = rule.access in {"allow", "readwrite"} and not self.paths.is_managed(path)
            mounts.append(SandboxMountSpec(
                path, path, "readwrite" if writable else "readonly", _path_kind(rule.path),
            ))

        if filesystem_worker and not WORKER_PATH.is_relative_to(self.paths.workspace_root):
            mounts.append(SandboxMountSpec(WORKER_PATH, WORKER_PATH, "readonly", "file"))

        # Runtime policy files stay immutable even when the workspace is writable.
        overlay = Path(self.variables["custom_config_dir"])
        if workspace_access == "readwrite":
            overlay.mkdir(parents=True, exist_ok=True)
        if overlay.is_dir():
            mounts.append(SandboxMountSpec(overlay, overlay, "readonly", "dir"))

        denied = self.paths.denied_paths()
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
        once: tuple[PathResource, ...] = (),
    ) -> list[SandboxMountSpec]:
        """Add per-call mounts for approved paths outside the workspace.

        Mutations mount a parent directory because atomic replace, rename, and
        delete operate on directory entries. These mounts exist only for the
        trusted filesystem worker and do not expand shell access.
        """
        mounts = self._local_mount_specs(once=once, filesystem_worker=True)
        for field, access in PATH_ACCESS.get(operation, ()):
            value = args.get(field)
            if not isinstance(value, str):
                continue
            target = _absolute_path(Path(value))
            write = access == "write"
            if not self.paths.allows_path(target, write=write, once=once, temporary=SANDBOX_TMP):
                continue
            if target.is_relative_to(self.paths.workspace_root) or (
                self.paths.session_root is not None and target.is_relative_to(self.paths.session_root)
            ) or self.paths.is_temporary(target, SANDBOX_TMP, once=once):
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
        if self._parent is not None:
            return _intersect_mounts(mounts, self._parent._filesystem_mount_specs(operation, args))
        return mounts

    def resolve_filesystem_args(self, operation: str, args: dict[str, JsonValue]) -> dict[str, JsonValue]:
        return self.paths.resolve_filesystem_args(operation, args)

    def check_filesystem_access(self, operation: str, args: dict[str, JsonValue]) -> list[dict[str, JsonValue]]:
        return self.paths.check_filesystem_access(operation, args, temporary=SANDBOX_TMP if self.enabled else None)

    @staticmethod
    def _configured_mount_access(
        read_access: PathAccess,
        write_access: PathAccess,
    ) -> Literal["readonly", "readwrite"] | None:
        if write_access in {"allow", "readwrite"}:
            return "readwrite"
        if read_access != "deny":
            return "readonly"
        return None

    def describe(self) -> str:
        if self.enabled:
            available = "available" if self.backend_available else "unavailable"
            return (
                f"Sandbox enabled (bwrap: {available}). Workspace: {self.paths.workspace_root}. "
                f"Workspace access: read={self.paths.default_access(workspace=True, write=False)}, "
                f"write={self.paths.default_access(workspace=True, write=True)}. External access: "
                f"read={self.paths.default_access(workspace=False, write=False)}, "
                f"write={self.paths.default_access(workspace=False, write=True)}. "
                f"Network access: {'enabled' if self.network else 'disabled'}."
            )
        return f"Sandbox disabled. Workspace: {self.paths.workspace_root}."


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
