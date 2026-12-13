"""Filesystem permissions, shared by tool authorization and sandbox mounts."""

from __future__ import annotations

import asyncio
from pathlib import Path
from collections.abc import Iterator
from functools import partial

from pydantic import JsonValue

from XBotv2.core.api.artifacts import ArtifactStorePort
from XBotv2.core.api.filesystem import PATH_ACCESS, resolve_operation_paths, workspace_path
from XBotv2.core.api.filesystem_worker import execute
from XBotv2.permissions.api.paths import FilesystemPolicy, PathAccess, PathPermissionsPort, PathResource
from XBotv2.permissions.impl.storage import PermissionGrants


class FilesystemPermissions:
    def __init__(
        self, config: FilesystemPolicy, *, data_root: Path, workspace_root: Path,
        session_root: Path | None = None, artifacts_root: Path | None = None,
        artifacts: ArtifactStorePort | None = None, parent: PathPermissionsPort | None = None,
        store: PermissionGrants | None = None,
    ) -> None:
        self.config = config
        self.data_root = Path(data_root).resolve()
        self.workspace_root = Path(workspace_root).resolve()
        self.session_root = session_root.resolve() if session_root is not None else None
        self.artifacts_root = artifacts_root.resolve() if artifacts_root is not None else None
        self.artifacts = artifacts
        self._parent = parent
        self._store = store
        self._lock = asyncio.Lock()
        self._grants: list[PathResource] = []
        self._once: list[PathResource] = []

    def resolved_resources(self, once: tuple[PathResource, ...] = ()) -> tuple[PathResource, ...]:
        return tuple(
            PathResource(path=self.resolve_resource_path(rule.path), access=rule.access)
            for rule in (*once, *self._grants, *self.config.resources)
        )

    def allows_path(
        self, path: Path, *, write: bool, once: tuple[PathResource, ...] = (), temporary: Path | None = None,
    ) -> bool:
        return self._path_decision(path, write=write, once=once, temporary=temporary) == "allow"

    def authorize_filesystem(
        self, operation: str, resolved: dict[str, JsonValue], *, temporary: Path | None = None,
    ) -> tuple[PathResource, ...]:
        once = self._matching_once(operation, resolved, temporary)
        issues = self._check_resolved_access(operation, resolved, once, temporary)
        if issues:
            raise PermissionError(self.denial_message(issues))
        for grant in once:
            self._once.remove(grant)
        return once

    async def filesystem(self, operation: str, args: dict[str, JsonValue]) -> dict[str, JsonValue]:
        resolved = self.resolve_filesystem_args(operation, args)
        once = self.authorize_filesystem(operation, resolved)
        read_entry = (
            partial(self.allows_path, write=False, once=once)
            if self.has_read_restrictions() else None
        )
        return execute(operation, resolved, read_entry=read_entry)

    def denial_message(
        self, issues: list[dict[str, JsonValue]], *, request_available: bool = False,
    ) -> str:
        details = ", ".join(
            f"{'write' if issue['write'] else 'read'} access to {issue['path']}" for issue in issues
        )
        message = f"Path permissions denied {details}."
        if not request_available:
            return message
        if all(self.can_grant_resource(
            Path(str(issue["path"])), "readwrite" if issue["write"] else "readonly",
        ) for issue in issues):
            return f"{message} Use request_access for the smallest authorized file or enclosing directory that covers the work."
        return f"{message} The configured boundary forbids a grant. Report the blocked operation to the user."

    async def restore(self) -> None:
        if self._store is not None:
            self._grants = await self._store.read_paths()

    @property
    def grants(self) -> tuple[PathResource, ...]:
        return tuple(self._grants)

    async def grant_resource(self, path: str, access: PathAccess, *, once: bool) -> bool:
        target = self.resolve_read_path(path)
        if (once and access == "deny") or not self.can_grant_resource(target, access):
            return False
        grant = PathResource(path=str(target.resolve()), access=access)
        if once:
            self._once = [grant, *(item for item in self._once if item != grant)]
        else:
            async with self._lock:
                # Persist only after checking the ceiling again under the same lock.
                if not self.can_grant_resource(target, access):
                    return False
                await self._replace_grants(
                    [grant, *(item for item in self._grants if item.path != grant.path)],
                )
        return True

    async def remove_resource(self, index: int) -> PathResource:
        async with self._lock:
            if not 1 <= index <= len(self._grants):
                raise ValueError(f"Path rule index must be between 1 and {len(self._grants)}.")
            grants = list(self._grants)
            removed = grants.pop(index - 1)
            await self._replace_grants(grants)
            return removed

    async def _replace_grants(self, grants: list[PathResource]) -> None:
        if self._store is not None:
            await self._store.replace_paths(grants)
        self._grants = grants

    def can_grant_resource(self, path: Path, access: PathAccess) -> bool:
        if access == "deny":
            return True
        target = path.resolve()
        write = access in {"allow", "readwrite"}
        if write and self._protected_write(path, target):
            return False
        if self._explicitly_denied(path, target):
            return False
        return self._parent is None or (
            self._parent.allows_path(target, write=False)
            and (not write or self._parent.allows_path(target, write=True))
        )

    def resolve_resource_path(self, path: str) -> str:
        p = Path(path)
        return str(p.resolve() if p.is_absolute() else (self.data_root / p).resolve())

    def resolve_read_path(self, path: str) -> Path:
        return workspace_path(path, self.workspace_root)

    def resolve_filesystem_args(
        self,
        operation: str,
        args: dict[str, JsonValue],
    ) -> dict[str, JsonValue]:
        return resolve_operation_paths(
            operation, args, self.workspace_root,
            resolve_reference=self.artifacts.resolve_model_path if self.artifacts is not None else None,
        )

    def check_filesystem_access(
        self,
        operation: str,
        args: dict[str, JsonValue],
        *,
        temporary: Path | None = None,
    ) -> list[dict[str, JsonValue]]:
        resolved = self.resolve_filesystem_args(operation, args)
        once = self._matching_once(operation, resolved, temporary)
        return self._check_resolved_access(operation, resolved, once, temporary)

    def _check_resolved_access(
        self,
        operation: str,
        resolved: dict[str, JsonValue],
        once: tuple[PathResource, ...],
        temporary: Path | None,
    ) -> list[dict[str, JsonValue]]:
        decisions = []
        for field, access in PATH_ACCESS.get(operation, ()):
            value = resolved.get(field)
            if not isinstance(value, str):
                continue
            write = access == "write"
            path = Path(value)
            decision = self._path_decision(path, write=write, once=once, temporary=temporary)
            if decision == "allow" and (
                operation in {"copy", "move"} or operation == "delete" and resolved.get("recursive")
            ):
                target = path.resolve()
                source = Path(str(resolved["source"])) if field == "destination" and "source" in resolved else None
                blocked = next((
                    root for root in self.restriction_roots(write=write)
                    if target in root.parents
                    and (root.exists() or root.is_symlink()
                         or source is not None and (source / root.relative_to(target)).exists())
                    and not self.allows_path(root, write=write, once=once, temporary=temporary)
                ), None)
                if blocked is not None:
                    decisions.append({"field": field, "path": str(blocked), "write": write, "decision": "deny"})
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

    def _matching_once(
        self, operation: str, args: dict[str, JsonValue], temporary: Path | None,
    ) -> tuple[PathResource, ...]:
        if not self._once:
            return ()
        matches = []
        for field, access in PATH_ACCESS.get(operation, ()):
            value = args.get(field)
            if not isinstance(value, str):
                continue
            target = Path(value).resolve()
            write = access == "write"
            if self._path_decision(Path(value), write=write, temporary=temporary) == "allow":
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

    def denied_paths(self) -> set[Path]:
        return {
            Path(self.resolve_resource_path(rule.path))
            for rule in (*self._grants, *self.config.resources) if rule.access == "deny"
        }

    def _explicitly_denied(self, path: Path, target: Path) -> bool:
        return any(path.is_relative_to(root) or target.is_relative_to(root) for root in self.denied_paths())

    def is_managed(self, path: Path) -> bool:
        return self._protected_write(path, path)

    def has_read_restrictions(self) -> bool:
        return bool(self.denied_paths()) or "deny" in (
            self.config.workspace_read, self.config.external_read,
        ) or self._parent is not None and self._parent.has_read_restrictions()

    def _managed_roots(self) -> Iterator[Path]:
        yield self.data_root
        yield self.workspace_root / ".xbot"
        for root in (self.session_root, self.artifacts_root):
            if root is not None:
                yield root
        if self.artifacts is not None:
            yield from map(Path, self.artifacts.managed_roots())

    def restriction_roots(self, *, write: bool) -> Iterator[Path]:
        yield self.workspace_root
        if write:
            yield from self._managed_roots()
            yield from (
                Path(rule.path) for rule in self.resolved_resources() if rule.access in {"readonly", "deny"}
            )
        else:
            yield from self.denied_paths()
        if self._parent is not None:
            yield from self._parent.restriction_roots(write=write)

    def _protected_write(self, lexical: Path, target: Path) -> bool:
        return any(lexical.is_relative_to(root) or target.is_relative_to(root) for root in self._managed_roots())

    def _path_decision(
        self, path: Path, *, write: bool, once: tuple[PathResource, ...] = (),
        temporary: Path | None = None,
    ) -> str:
        if self._parent is not None and not self._parent.allows_path(path, write=write, temporary=temporary):
            return "deny"
        lexical = workspace_path(str(path), self.workspace_root)
        target = path.resolve()
        if self._explicitly_denied(lexical, target):
            return "deny"
        if self.is_temporary(lexical, temporary, once=once):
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
        access = self._configured_access(target, write=write)
        depth = 0
        for rule in self.resolved_resources(once):
            rule_path = Path(rule.path)
            if len(rule_path.parts) > depth and target.is_relative_to(rule_path):
                depth = len(rule_path.parts)
                access = rule.access
        return _access_decision(access, write=write)

    def is_temporary(
        self, path: Path, temporary: Path | None, *, once: tuple[PathResource, ...] = (),
    ) -> bool:
        if temporary is None or not path.is_relative_to(temporary):
            return False
        explicit = [self.workspace_root, self.data_root, self.session_root, self.artifacts_root]
        explicit.extend(Path(self.resolve_resource_path(rule.path)) for rule in (*once, *self._once, *self._grants, *self.config.resources))
        return not any(
            root is not None and root.is_relative_to(temporary) and path.is_relative_to(root)
            for root in explicit
        )

    def _configured_access(self, path: Path | None, *, write: bool) -> PathAccess:
        if path is not None and path.is_relative_to(self.workspace_root):
            return self.config.workspace_write if write else self.config.workspace_read
        return self.config.external_write if write else self.config.external_read

    def default_access(self, *, workspace: bool, write: bool) -> PathAccess:
        path = self.workspace_root if workspace else None
        return self.inherited_default_access(path, write=write)

    def inherited_default_access(self, path: Path | None, *, write: bool) -> PathAccess:
        access = self._configured_access(path, write=write)
        if self._parent is None or _access_decision(access, write=write) == "deny":
            return access
        inherited = self._parent.inherited_default_access(path, write=write)
        return inherited if _access_decision(inherited, write=write) == "deny" else access


def _access_decision(access: PathAccess, *, write: bool) -> str:
    return "allow" if access in {"allow", "readwrite"} or not write and access == "readonly" else "deny"
