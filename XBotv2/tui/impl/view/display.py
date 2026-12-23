"""Display terminal text without giving its content control over the screen."""

from __future__ import annotations

import re

import regex
from rich.cells import cell_len

_TERMINAL_CODES = re.compile(
    r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]"
    r"|(?:\x1b\]|\x9d)[^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c)"
)
_NONPRINTING = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u2028-\u202e\u2066-\u2069]")
_GRAPHEMES = regex.compile(r"\X")


def terminal_body(text: str) -> str:
    text = _TERMINAL_CODES.sub("", text).replace("\r\n", "\n")
    return _NONPRINTING.sub(lambda match: ascii(match[0])[1:-1], text)


def terminal_label(text: str) -> str:
    return terminal_body(text).replace("\n", " ").replace("\t", " ")


def clip_cells(text: str, width: int) -> str:
    """Clip a single row at a grapheme boundary using terminal cell width."""
    if width <= 0:
        return ""
    if cell_len(text) <= width:
        return text
    used = 0
    end = 0
    for match in _GRAPHEMES.finditer(text):
        used += cell_len(match[0])
        if used >= width:
            break
        end = match.end()
    return text[:end] + "…"


def diff_style(line: str) -> str:
    """Use the same palette for tool edits and configuration previews."""
    if line.startswith(("@@", "--- ", "+++ ")):
        return "dim"
    if line.startswith("+"):
        return "green"
    if line.startswith("-"):
        return "red"
    return ""
