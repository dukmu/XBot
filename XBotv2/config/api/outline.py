"""Source positions for browsing a YAML or JSON draft."""

from pydantic import BaseModel
import yaml
from yaml.nodes import MappingNode, ScalarNode, SequenceNode

from XBotv2.config.api.protocol import ConfigurationProblem


class SourceSpan(BaseModel):
    start: int
    end: int


class OutlineNode(BaseModel):
    label: str
    depth: int
    line: int
    column: int
    scalar: SourceSpan | None = None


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
        if offsets:
            return SourceSpan(start=offsets[start.index], end=offsets[end.index])
        return SourceSpan(start=start.index, end=end.index)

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
        for label, position, value in children:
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
                )
            )
            visit(value, depth + 1)

    visit(root, 0)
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
