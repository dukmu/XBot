"""Filesystem resource configuration and the executor-facing permission port."""

from collections.abc import Iterator
from pathlib import Path
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, JsonValue
from xcore.api.services import ServiceKey

PathAccess = Literal["allow", "readwrite", "readonly", "deny"]


class PathResource(BaseModel):
    path: str
    access: PathAccess = "readonly"
    model_config = ConfigDict(extra="forbid", frozen=True)


class FilesystemPolicy(BaseModel):
    external_read: PathAccess = "readonly"
    external_write: PathAccess = "deny"
    workspace_read: PathAccess = "allow"
    workspace_write: PathAccess = "allow"
    resources: tuple[PathResource, ...] = ()
    model_config = ConfigDict(extra="forbid", frozen=True)


class PathPermissionsPort(Protocol):
    @property
    def config(self) -> FilesystemPolicy: ...
    @property
    def data_root(self) -> Path: ...
    @property
    def workspace_root(self) -> Path: ...
    @property
    def session_root(self) -> Path | None: ...
    @property
    def artifacts_root(self) -> Path | None: ...

    def resolve_filesystem_args(self, operation: str, args: dict[str, JsonValue]) -> dict[str, JsonValue]: ...
    def check_filesystem_access(
        self, operation: str, args: dict[str, JsonValue], *, temporary: Path | None = None,
    ) -> list[dict[str, JsonValue]]: ...
    def authorize_filesystem(
        self, operation: str, resolved: dict[str, JsonValue], *, temporary: Path | None = None,
    ) -> tuple[PathResource, ...]: ...
    async def filesystem(self, operation: str, args: dict[str, JsonValue]) -> dict[str, JsonValue]: ...
    def resolved_resources(self, once: tuple[PathResource, ...] = ()) -> tuple[PathResource, ...]: ...
    def has_read_restrictions(self) -> bool: ...
    def restriction_roots(self, *, write: bool) -> Iterator[Path]: ...
    def is_managed(self, path: Path) -> bool: ...
    def denied_paths(self) -> set[Path]: ...
    def is_temporary(self, path: Path, temporary: Path | None, *, once: tuple[PathResource, ...] = ()) -> bool: ...
    def allows_path(
        self, path: Path, *, write: bool, once: tuple[PathResource, ...] = (), temporary: Path | None = None,
    ) -> bool: ...
    def default_access(self, *, workspace: bool, write: bool) -> PathAccess: ...
    def inherited_default_access(self, path: Path | None, *, write: bool) -> PathAccess: ...


PATH_PERMISSIONS = ServiceKey[PathPermissionsPort]("permissions.paths")
