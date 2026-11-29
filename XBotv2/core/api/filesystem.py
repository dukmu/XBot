"""Filesystem operation path arguments and their access requirements."""

from typing import Literal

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
