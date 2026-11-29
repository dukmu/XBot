"""Filesystem operation path arguments and their access requirements."""

from collections.abc import Callable
from os.path import abspath
from pathlib import Path
from typing import Literal

from pydantic import JsonValue

PathAccess = Literal["read", "write"]
PATH_ACCESS: dict[str, tuple[tuple[str, PathAccess], ...]] = {
    "read": (("path", "read"),),
    "read_bytes": (("path", "read"),),
    "stat": (("path", "read"),),
    "list": (("path", "read"),),
    "search": (("path", "read"),),
    "find": (("path", "read"),),
    "write": (("path", "write"),),
    "edit": (("path", "write"),),
    "patch": (("path", "write"),),
    "move": (("source", "write"), ("destination", "write")),
    "copy": (("source", "read"), ("destination", "write")),
    "delete": (("path", "write"),),
    "mkdir": (("path", "write"),),
}


def workspace_path(value: str, workspace: Path) -> Path:
    path = Path(value).expanduser()
    return Path(abspath(path if path.is_absolute() else workspace / path))


def resolve_operation_paths(
    operation: str,
    args: dict[str, JsonValue],
    workspace: Path,
    *,
    resolve_reference: Callable[[str], str] | None = None,
) -> dict[str, JsonValue]:
    resolved = dict(args)
    for field, _ in PATH_ACCESS.get(operation, ()):
        value = args.get(field)
        if isinstance(value, str):
            if resolve_reference is not None:
                value = resolve_reference(value)
            resolved[field] = str(workspace_path(value, workspace))
    return resolved
