"""Edit the source slices of YAML collections and verify the resulting tree."""

import json
from dataclasses import dataclass

import yaml
from yaml.nodes import MappingNode, ScalarNode

from XBotv2.config.api.outline import OutlineEdit, SourceSpan, document_outline, edit_outline_value
from XBotv2.config.api.protocol import ConfigurationProblem, ListEditRequest, MappingEditRequest


@dataclass(frozen=True, slots=True)
class _Layout:
    items: tuple[SourceSpan, ...]
    flow_end: int | None = None
    indent: bytes = b""
    newline: bytes = b"\n"
    compact_prefix: bytes = b""


def _flow_layout(data: bytes, offset: int) -> _Layout:
    items = []
    begin = offset + 1
    closing = ord("]") if data[offset] == ord("[") else ord("}")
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
        elif depth == 1 and byte in (ord(","), closing):
            piece = data[begin:at]
            value = piece.strip(b" \t")
            if value:
                start = begin + len(piece) - len(piece.lstrip(b" \t"))
                items.append(SourceSpan(start=start, end=start + len(value)))
            if byte == closing:
                return _Layout(tuple(items), flow_end=at)
            begin = at + 1
        at += 1
    raise ValueError("Open multiline flow collections in the YAML editor.")


def _block_layout(data: bytes, offset: int, key_lines: set[int] | None = None) -> _Layout:
    line = data.rfind(b"\n", 0, offset) + 1
    indent = data[line:offset]
    compact_prefix = b""
    if indent.strip(b" "):
        if key_lines is None or indent.strip(b" ") != b"-" or not indent.endswith(b" "):
            raise ValueError("Open this collection layout in the YAML editor.")
        compact_prefix, indent = indent, b" " * len(indent)
    line_number = data.count(b"\n", 0, line)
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
            list_item = padding == len(indent) and (
                code == b"-" or code.startswith((b"- ", b"-\t"))
            )
            starts_item = list_item if key_lines is None else line_number in key_lines
            if starts_item:
                if start is not None:
                    items.append(SourceSpan(start=start, end=end))
                start = line
            elif padding <= len(indent) and not (key_lines is not None and list_item):
                break
            end = line_end
        elif code.startswith(b"#") and padding > len(indent):
            end = line_end
        line = stop + 1
        line_number += 1
    if start is not None:
        items.append(SourceSpan(start=start, end=end))
    if not items:
        raise ValueError("This collection can be edited in the YAML source.")
    return _Layout(tuple(items), indent=indent, newline=newline, compact_prefix=compact_prefix)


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
            values = [(visit(key, depth + 1), visit(value, depth + 1)) for key, value in node.value]
        else:
            values = [visit(value, depth + 1) for value in node.value]
        if apply is not None and node.start_mark.index == offset:
            apply(values)
        return (node.tag, tuple(values))

    return visit(yaml.compose(content, Loader=yaml.SafeLoader))


def _splice(data: bytes, start: int, end: int, replacement: bytes = b"") -> bytes:
    return data[:start] + replacement + data[end:]


def _insert(
    data: bytes, layout: _Layout, offset: int, index: int, value: bytes, prefix: bytes
) -> bytes:
    at = layout.items[index].end if layout.items else offset + 1
    if layout.flow_end is not None:
        prefix = b", " if layout.items else b""
    else:
        prefix = layout.newline + layout.indent + prefix
    return _splice(data, at, at, prefix + value)


def _remove(data: bytes, layout: _Layout, index: int, empty: bytes) -> bytes:
    items = layout.items
    item = items[index]
    if layout.flow_end is not None:
        if len(items) == 1:
            return _splice(data, item.start, layout.flow_end)
        if index + 1 < len(items):
            return _splice(data, item.start, items[index + 1].start)
        return _splice(data, items[index - 1].end, item.end)
    if len(items) == 1:
        return _splice(data, item.start, item.end, (layout.compact_prefix or layout.indent) + empty)
    if index == 0 and layout.compact_prefix:
        return _splice(data, item.start, item.end, layout.compact_prefix.rstrip(b" "))
    end = item.end + (len(layout.newline) if data.startswith(layout.newline, item.end) else 0)
    return _splice(data, item.start, end)


def _verify(
    content: str, data: bytes, candidate: bytes, offset: int, size: int, edit
) -> OutlineEdit:
    applied = False

    def apply(values):
        nonlocal applied
        if applied or len(values) != size:
            raise ValueError(
                "This collection shares values or requires editing in the YAML source."
            )
        applied = True
        edit(values)

    expected = _project(content, apply, len(data[:offset].decode("utf-8")))
    edited = candidate.decode("utf-8")
    if not applied or _project(edited) != expected:
        raise ValueError("This operation would change other YAML values. Use the source editor.")
    return OutlineEdit(content=edited)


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
    if action == "add":
        if not request.value.strip() or "\n" in request.value or "\r" in request.value:
            raise ValueError("Enter one YAML value on a single line.")
        value = _project(request.value)
        if not value:
            raise ValueError("Enter one YAML value on a single line.")
        candidate = _insert(data, layout, offset, index, request.value.encode("utf-8"), b"- ")
    elif action == "remove":
        candidate = _remove(data, layout, index, b"[]")
    else:
        neighbor = index + (-1 if action == "move_up" else 1)
        if not 0 <= neighbor < len(items):
            raise ValueError("This item is already at the end of the list in that direction.")
        first, second = (items[n] for n in sorted((index, neighbor)))
        candidate = _splice(
            data,
            first.start,
            second.end,
            data[second.start : second.end]
            + data[first.end : second.start]
            + data[first.start : first.end],
        )

    def apply(values):
        if action == "add":
            values.insert(index + 1, value)
        elif action == "remove":
            values.pop(index)
        else:
            values[index], values[neighbor] = values[neighbor], values[index]

    return _verify(request.content, data, candidate, offset, len(items), apply)


def edit_outline_mapping(request: MappingEditRequest) -> OutlineEdit:
    outline = document_outline(request.content)
    if outline.error:
        return OutlineEdit(error=outline.error)
    try:
        return _edit_mapping(request, outline.nodes)
    except (ValueError, yaml.YAMLError, RecursionError) as exc:
        return OutlineEdit(error=ConfigurationProblem(code="mapping_edit_failed", message=str(exc)))


def _edit_mapping(request: MappingEditRequest, nodes) -> OutlineEdit:
    if not 0 <= request.index < len(nodes):
        raise ValueError("Choose a node in the current draft.")
    selected = nodes[request.index]
    removing = request.operation == "remove"
    if selected.mapping_offset is not None and request.operation == "add":
        offset = selected.mapping_offset
    elif selected.property is not None:
        offset = selected.property.offset
    else:
        raise ValueError("Choose a mapping or one of its keys.")
    data = request.content.encode("utf-8")
    key_lines = {node.line for node in nodes if node.property and node.property.offset == offset}
    layout = (
        _flow_layout(data, offset)
        if data[offset] == ord("{")
        else _block_layout(data, offset, key_lines)
    )
    size = len(layout.items)
    if removing:
        index = selected.property.index
        if index >= size:
            raise ValueError("Open this mapping in the YAML editor.")
        candidate = _remove(data, layout, index, b"{}")
    else:
        literal = request.value.strip()
        message = "Enter a single-line YAML key and value, for example name: example."
        if not literal or "\n" in request.value or "\r" in request.value or literal.startswith("{"):
            raise ValueError(message)
        entry = _project(literal)
        if not entry or entry[0] != "tag:yaml.org,2002:map" or len(entry[1]) != 1:
            raise ValueError(message)
        key, value = entry[1][0]
        if key[0] != "tag:yaml.org,2002:str":
            raise ValueError("Enter a text key. Quote keys such as 'true' or '12'.")
        candidate = _insert(data, layout, offset, size - 1, literal.encode("utf-8"), b"")

    def apply(items):
        if removing:
            items.pop(index)
        else:
            if any(old_key == key for old_key, _ in items):
                raise ValueError("That key already exists in the mapping.")
            items.append((key, value))

    return _verify(request.content, data, candidate, offset, size, apply)


class YamlOverlayDraft:
    def __init__(self, text: str) -> None:
        self.text = text

    def nodes(self):
        outline = document_outline(self.text)
        if outline.error:
            raise ValueError(outline.error.message)
        if outline.truncated:
            raise ValueError("Open this large configuration in the YAML editor.")
        return outline.nodes

    def find(self, path: tuple[str, ...]) -> int | None:
        nodes = self.nodes()
        start, end = 0, len(nodes)
        for depth, label in enumerate(path):
            index = next(
                (
                    i
                    for i in range(start, end)
                    if nodes[i].depth == depth and nodes[i].label == label
                ),
                None,
            )
            if index is None:
                return None
            start = index + 1
            end = next((i for i in range(start, end) if nodes[i].depth <= depth), end)
        return index

    def apply(self, edit: OutlineEdit) -> None:
        if edit.content is None:
            raise ValueError(edit.error.message if edit.error else "Unable to edit the YAML draft.")
        self.text = edit.content

    def put(self, parent: tuple[str, ...], key: str, value) -> None:
        literal = json.dumps(value, ensure_ascii=False)
        if (index := self.find((*parent, key))) is not None:
            self.apply(edit_outline_value(self.text, index, literal))
            return
        if parent:
            index, action = self.find(parent), "add"
        else:
            first = self.nodes()[0]
            index, action = 0, "add" if first.label == "(document)" else "add_sibling"
        if index is None:
            raise ValueError("Open this configuration in the YAML editor to edit its structure.")
        self.apply(
            edit_outline_mapping(
                MappingEditRequest(
                    content=self.text,
                    index=index,
                    operation=action,
                    value=f"{json.dumps(key, ensure_ascii=False)}: {literal}",
                )
            )
        )

    def add_plugin(self, path: tuple[str, ...], entries: list, plugin: dict) -> None:
        index = self.find(path or ((f"[{len(entries) - 1}]" if entries else "(document)"),))
        if index is None:
            raise ValueError("Open this configuration in the YAML editor to edit its plugin list.")
        self.apply(
            edit_outline_list(
                ListEditRequest(
                    content=self.text,
                    index=index,
                    operation="add",
                    value=json.dumps(plugin, ensure_ascii=False),
                )
            )
        )

    def remove(self, path: tuple[str, ...]) -> None:
        index = self.find(path)
        if index is not None:
            self.apply(
                edit_outline_mapping(
                    MappingEditRequest(content=self.text, index=index, operation="remove")
                )
            )
