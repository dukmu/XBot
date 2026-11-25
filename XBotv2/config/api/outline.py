"""Source positions for browsing a YAML or JSON draft."""

from pydantic import BaseModel
import yaml
from yaml.nodes import MappingNode, ScalarNode, SequenceNode

from XBotv2.config.api.protocol import ConfigurationProblem


class SourceSpan(BaseModel):
    start: int
    end: int


class ListMember(BaseModel):
    offset: int
    index: int


class OutlineNode(BaseModel):
    label: str
    depth: int
    line: int
    column: int
    scalar: SourceSpan | None = None
    list_offset: int | None = None
    member: ListMember | None = None
    mapping_offset: int | None = None
    property: ListMember | None = None


class DocumentOutline(BaseModel):
    nodes: tuple[OutlineNode, ...] = ()
    truncated: bool = False
    error: ConfigurationProblem | None = None


class OutlineEdit(BaseModel):
    content: str | None = None
    error: ConfigurationProblem | None = None


def document_outline(content: str) -> DocumentOutline:
    if len(content.encode("utf-8")) > 512 * 1024:
        return DocumentOutline(
            error=ConfigurationProblem(
                code="outline_too_large",
                message="This document is too large to browse by node.",
            )
        )
    try:
        root = yaml.compose(content, Loader=yaml.SafeLoader)
    except (yaml.YAMLError, RecursionError) as exc:
        return DocumentOutline(
            error=ConfigurationProblem(code="invalid_document", message=str(exc))
        )

    nodes: list[OutlineNode] = []
    visited: set[int] = set()
    truncated = False
    offsets: list[int] = []
    if not content.isascii():
        offsets.append(0)
        for char in content:
            offsets.append(offsets[-1] + len(char.encode("utf-8")))

    def byte_offset(index: int) -> int:
        return offsets[index] if offsets else index

    def list_offset(value) -> int | None:
        if isinstance(value, SequenceNode) and content[
            value.start_mark.index : value.start_mark.index + 1
        ] in {"-", "["}:
            return byte_offset(value.start_mark.index)
        return None

    def mapping_offset(value) -> int | None:
        if isinstance(value, MappingNode):
            start = value.start_mark.index
            if content[start : start + 1] not in {"&", "!", "*", "?"}:
                return byte_offset(start)
        return None

    def scalar_span(position, value) -> SourceSpan | None:
        if not isinstance(value, ScalarNode):
            return None
        start, end = value.start_mark, value.end_mark
        if (
            start.line != end.line
            or start.index == end.index
            or start.index < position.start_mark.index
        ):
            return None
        literal = content[start.index : end.index]
        if not literal or literal[0] in "&*!|>":
            return None
        return SourceSpan(start=byte_offset(start.index), end=byte_offset(end.index))

    def visit(container, depth: int) -> None:
        nonlocal truncated
        if id(container) in visited:
            return
        visited.add(id(container))
        if isinstance(container, MappingNode):
            children = (
                (key.value if isinstance(key, ScalarNode) else "[complex key]", key, value)
                for key, value in container.value
            )
        elif isinstance(container, SequenceNode):
            children = ((f"[{index}]", value, value) for index, value in enumerate(container.value))
        else:
            return
        parent_list = list_offset(container)
        parent_mapping = mapping_offset(container)
        for index, (label, position, value) in enumerate(children):
            if depth == 32 or len(nodes) == 2048:
                truncated = True
                break
            mark = position.start_mark
            shown = "".join(char for char in label if char.isprintable())[:100]
            nodes.append(
                OutlineNode(
                    label=shown or "(empty key)",
                    depth=depth,
                    line=mark.line,
                    column=mark.column,
                    scalar=scalar_span(position, value),
                    list_offset=list_offset(value),
                    member=ListMember(offset=parent_list, index=index)
                    if parent_list is not None
                    else None,
                    mapping_offset=mapping_offset(value),
                    property=ListMember(offset=parent_mapping, index=index)
                    if parent_mapping is not None
                    else None,
                )
            )
            visit(value, depth + 1)

    visit(root, 0)
    if not nodes and (list_offset(root) is not None or mapping_offset(root) is not None):
        nodes.append(
            OutlineNode(
                label="(document)",
                depth=0,
                line=root.start_mark.line,
                column=root.start_mark.column,
                list_offset=list_offset(root),
                mapping_offset=mapping_offset(root),
            )
        )
    return DocumentOutline(nodes=tuple(nodes), truncated=truncated)


def edit_outline_value(content: str, index: int, value: str) -> OutlineEdit:
    original = document_outline(content)
    if original.error is not None:
        return OutlineEdit(error=original.error)
    if not 0 <= index < len(original.nodes) or (span := original.nodes[index].scalar) is None:
        return OutlineEdit(
            error=ConfigurationProblem(
                code="not_editable_scalar",
                message="This node can be edited in the YAML source.",
            )
        )
    if not value or "\n" in value or "\r" in value:
        return OutlineEdit(
            error=ConfigurationProblem(
                code="invalid_scalar",
                message="Enter one single-line YAML value, including any quotes.",
            )
        )
    data = content.encode("utf-8")
    encoded = value.encode("utf-8")
    edited = (data[: span.start] + encoded + data[span.end :]).decode("utf-8")
    updated = document_outline(edited)
    if (
        updated.error is None
        and len(updated.nodes) == len(original.nodes)
        and (
            updated.nodes[index].scalar
            == SourceSpan(start=span.start, end=span.start + len(encoded))
            and all(
                (before.label, before.depth) == (after.label, after.depth)
                for before, after in zip(original.nodes, updated.nodes)
            )
        )
    ):
        return OutlineEdit(content=edited)
    return OutlineEdit(
        error=ConfigurationProblem(
            code="invalid_scalar",
            message="Enter one single-line YAML value, including any quotes.",
        )
    )
