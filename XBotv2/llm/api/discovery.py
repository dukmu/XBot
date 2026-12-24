"""Select the model-visible tools before token accounting and request recording."""

from XBotv2.core.api.provider import ToolSchema
from XBotv2.core.api.providers import ToolDiscovery
from XBotv2.core.api.tools import DISPATCH_TOOL

DISPATCH = ToolSchema(
    name=DISPATCH_TOOL,
    description="Invoke a tool returned by discover_tools. Use its exact name and pass its parameters as arguments.",
    parameters={
        "type": "object",
        "properties": {"name": {"type": "string"}, "arguments": {"type": "object"}},
        "required": ["name", "arguments"],
        "additionalProperties": False,
    },
)


def bind_tools(
    base: tuple[ToolSchema, ...],
    deferred: tuple[ToolSchema, ...],
    mode: ToolDiscovery,
) -> tuple[tuple[ToolSchema, ...], tuple[ToolSchema, ...]]:
    if not deferred:
        return base, ()
    if mode == "static":
        return (*base, *deferred), ()
    if mode == "portable":
        return (*base, DISPATCH), deferred
    return base, deferred
