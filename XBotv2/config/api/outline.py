"""Source positions for browsing a YAML or JSON draft."""

from pydantic import BaseModel
import yaml
from yaml.nodes import MappingNode, ScalarNode, SequenceNode

from XBotv2.config.api.protocol import ConfigurationProblem


class OutlineNode(BaseModel):
    label: str
    depth: int
    line: int
    column: int


class DocumentOutline(BaseModel):
    nodes: tuple[OutlineNode, ...] = ()
    truncated: bool = False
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
                )
            )
            visit(value, depth + 1)

    visit(root, 0)
    return DocumentOutline(nodes=tuple(nodes), truncated=truncated)
