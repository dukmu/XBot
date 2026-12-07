"""Resolve coretools filesystem calls to physical operations."""

from typing import Literal

from pydantic import JsonValue

EditMode = Literal["write", "replace", "patch"]


def infer_edit_mode(*, content: JsonValue, patch: JsonValue) -> EditMode:
    if patch is not None:
        return "patch"
    return "write" if content is not None else "replace"


_MERGED_TOOL_OPERATIONS = {
    "read": {
        "auto": "read",
        "utf8": "read",
        "binary": "read_bytes",
        "stat": "stat",
        "media": "read_bytes",
        "list": "list",
    },
    "edit": {
        "write": "write",
        "replace": "edit",
        "patch": "patch",
    },
    "path": {
        "move": "move",
        "copy": "copy",
        "delete": "delete",
        "mkdir": "mkdir",
    },
    "search": {
        "content": "search",
        "name": "find",
    },
}
_MERGED_TOOL_DEFAULTS = {
    "read": "auto",
    "edit": "replace",
    "path": "mkdir",
    "search": "content",
}


def resolve_operation(tool_name: str, args: dict[str, JsonValue]) -> str | None:
    """Resolve the concrete filesystem operation one tool call performs.

    Merged tools (``read`` / ``edit`` / ``path`` / ``search``) select the
    backend operation from their ``mode`` / ``operation`` argument, so
    permission path checks must resolve per call instead of per tool name.
    """
    modes = _MERGED_TOOL_OPERATIONS.get(tool_name)
    if modes is not None:
        selector = "operation" if tool_name == "path" else "mode"
        mode = args.get(selector)
        if tool_name == "edit" and mode is None:
            mode = infer_edit_mode(content=args.get("content"), patch=args.get("patch"))
        return modes.get(
            str(mode or ""),
            modes[_MERGED_TOOL_DEFAULTS[tool_name]],
        )
    return None

