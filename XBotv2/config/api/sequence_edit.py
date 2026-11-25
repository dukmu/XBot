"""Edit the source slices of a YAML sequence and verify the resulting tree."""

from dataclasses import dataclass

import yaml
from yaml.nodes import MappingNode, ScalarNode, SequenceNode

from XBotv2.config.api.outline import OutlineEdit, SourceSpan, document_outline
from XBotv2.config.api.protocol import ConfigurationProblem, ListEditRequest


@dataclass(frozen=True, slots=True)
class _Layout:
    items: tuple[SourceSpan, ...]
    flow_end: int | None = None
    indent: bytes = b""
    newline: bytes = b"\n"


def _flow_layout(data: bytes, offset: int) -> _Layout:
    items = []
    begin = offset + 1
    depth = 1
    quote = 0
    at = begin
    while at < len(data) and data[at] not in b"\r\n":
        byte = data[at]
        if quote:
            if quote == ord('"') and byte == ord("\\"):
                at += 1
                if at == len(data) or data[at] in b"\r\n":
                    break
            elif byte == quote:
                if quote == ord("'") and data[at + 1 : at + 2] == b"'":
                    at += 1
                else:
                    quote = 0
        elif byte in b"\"'":
            quote = byte
        elif byte in b"[{":
            depth += 1
        elif byte in b"]}" and depth > 1:
            depth -= 1
        elif depth == 1 and byte in b",]":
            piece = data[begin:at]
            value = piece.strip(b" \t")
            if value:
                start = begin + len(piece) - len(piece.lstrip(b" \t"))
                items.append(SourceSpan(start=start, end=start + len(value)))
            if byte == ord("]"):
                return _Layout(tuple(items), flow_end=at)
            begin = at + 1
        at += 1
    raise ValueError("Open multiline flow lists in the YAML editor.")


def _block_layout(data: bytes, offset: int) -> _Layout:
    line = data.rfind(b"\n", 0, offset) + 1
    indent = data[line:offset]
    if indent.strip(b" "):
        raise ValueError("Open compact nested lists in the YAML editor.")
    newline = b"\r\n" if b"\r\n" in data else b"\n"
    items = []
    start = end = None
    while line < len(data):
        next_line = data.find(b"\n", line)
        stop = len(data) if next_line == -1 else next_line
        line_end = stop - (data[stop - 1 : stop] == b"\r")
        row = data[line:line_end]
        code = row.lstrip(b" ")
        padding = len(row) - len(code)
        if code and not code.startswith(b"#"):
            if padding <= len(indent):
                if padding < len(indent) or not (code == b"-" or code.startswith((b"- ", b"-\t"))):
                    break
                if start is not None:
                    items.append(SourceSpan(start=start, end=end))
                start = line
            end = line_end
        elif code.startswith(b"#") and padding > len(indent):
            end = line_end
        line = stop + 1
    if start is not None:
        items.append(SourceSpan(start=start, end=end))
    if not items:
        raise ValueError("This list can be edited in the YAML source.")
    return _Layout(tuple(items), indent=indent, newline=newline)


def _project(content: str, apply=None, offset: int = -1):
    if len(content.encode("utf-8")) > 512 * 1024:
        raise ValueError("Open this large document in the YAML editor.")
    remaining = 4096

    def visit(node, depth=0):
        nonlocal remaining
        remaining -= 1
        if depth > 48 or remaining < 0:
            raise ValueError("Open this large or recursive document in the YAML editor.")
        if node is None:
            return ()
        if isinstance(node, ScalarNode):
            return (node.tag, node.value)
        if isinstance(node, MappingNode):
            return (
                node.tag,
                tuple(
                    (visit(key, depth + 1), visit(value, depth + 1)) for key, value in node.value
                ),
            )
        values = [visit(value, depth + 1) for value in node.value]
        if apply is not None and node.start_mark.index == offset:
            apply(values)
        return (node.tag, tuple(values))

    return visit(yaml.compose(content, Loader=yaml.SafeLoader))


def edit_outline_list(request: ListEditRequest) -> OutlineEdit:
    outline = document_outline(request.content)
    if outline.error:
        return OutlineEdit(error=outline.error)
    try:
        return _edit(request, outline.nodes)
    except (ValueError, yaml.YAMLError, RecursionError) as exc:
        return OutlineEdit(error=ConfigurationProblem(code="list_edit_failed", message=str(exc)))


def _edit(request: ListEditRequest, nodes) -> OutlineEdit:
    if not 0 <= request.index < len(nodes):
        raise ValueError("Choose a node in the current draft.")
    node = nodes[request.index]
    action = request.operation
    append = action == "add" and node.list_offset is not None
    if append:
        offset = node.list_offset
    elif node.member is not None:
        offset = node.member.offset
    else:
        raise ValueError("Choose a list or one of its items.")
    data = request.content.encode("utf-8")
    layout = (
        _flow_layout(data, offset)
        if data[offset : offset + 1] == b"["
        else _block_layout(data, offset)
    )
    items = layout.items
    index = len(items) - 1 if append else node.member.index
    if not append and not 0 <= index < len(items):
        raise ValueError("This list can be edited in the YAML source.")
    flow = layout.flow_end is not None

    def splice(start: int, end: int, replacement: bytes = b"") -> bytes:
        return data[:start] + replacement + data[end:]

    if action == "add":
        if not request.value.strip() or "\n" in request.value or "\r" in request.value:
            raise ValueError("Enter one YAML value on a single line.")
        value = _project(request.value)
        if not value:
            raise ValueError("Enter one YAML value on a single line.")
        literal = request.value.encode("utf-8")
        at = items[index].end if items else offset + 1
        prefix = (b", " if items else b"") if flow else layout.newline + layout.indent + b"- "
        candidate = splice(at, at, prefix + literal)
    elif action == "remove":
        item = items[index]
        if len(items) == 1:
            candidate = (
                splice(item.start, layout.flow_end)
                if flow
                else splice(item.start, item.end, layout.indent + b"[]")
            )
        elif flow:
            candidate = (
                splice(item.start, items[index + 1].start)
                if index + 1 < len(items)
                else splice(items[index - 1].end, item.end)
            )
        else:
            end = item.end
            if data.startswith(layout.newline, end):
                end += len(layout.newline)
            candidate = splice(item.start, end)
    else:
        neighbor = index + (-1 if action == "move_up" else 1)
        if not 0 <= neighbor < len(items):
            raise ValueError("This item is already at the end of the list in that direction.")
        first, second = (items[n] for n in sorted((index, neighbor)))
        candidate = splice(
            first.start,
            second.end,
            data[second.start : second.end]
            + data[first.end : second.start]
            + data[first.start : first.end],
        )

    applied = False

    def apply(values):
        nonlocal applied
        if applied or len(values) != len(items):
            raise ValueError(
                "This list shares values or has a layout that requires the YAML editor."
            )
        applied = True
        if action == "add":
            values.insert(index + 1, value)
        elif action == "remove":
            values.pop(index)
        else:
            values[index], values[neighbor] = values[neighbor], values[index]

    expected = _project(request.content, apply, len(data[:offset].decode("utf-8")))
    edited = candidate.decode("utf-8")
    if not applied or _project(edited) != expected:
        raise ValueError("This operation would change other YAML values. Use the source editor.")
    return OutlineEdit(content=edited)
