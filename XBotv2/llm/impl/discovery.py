"""Translate XBot's stable catalog and real tool calls at the provider boundary."""

import json

from XBotv2.core.api.provider import ToolSchema
from XBotv2.core.api.stream import ModelCompleted
from XBotv2.core.api.tools import ToolCall
from XBotv2.llm.api.discovery import DISPATCH


def wire_call(call: ToolCall, portable: frozenset[str]):
    """Project a single call while serializing the request. History keeps the actual name."""
    if call.name in portable:
        return DISPATCH.name, {"name": call.name, "arguments": call.args}
    return call.name, call.args


def canonical_completion(event: ModelCompleted, deferred: frozenset[str]) -> ModelCompleted:
    parts = None
    for index, call in enumerate(event.response.parts):
        if not isinstance(call, ToolCall) or call.name != DISPATCH.name:
            continue
        name, args = call.args.get("name"), call.args.get("arguments")
        # An invalid envelope stays unresolved. No fallback dispatch or invented arguments.
        if (
            isinstance(name, str)
            and name in deferred
            and isinstance(args, dict)
            and len(call.args) == 2
        ):
            if parts is None:
                parts = list(event.response.parts)
            parts[index] = ToolCall(id=call.id, name=name, args=args)
    if parts is None:
        return event
    response = event.response.model_copy(update={"parts": tuple(parts)})
    return event.model_copy(update={"response": response})


def discovered(text: str, catalog: dict[str, ToolSchema]) -> list[ToolSchema]:
    """Only issue references for tools still exposed by this role."""
    try:
        result = json.loads(text)
    except ValueError:
        return []
    entries = result.get("tools") if isinstance(result, dict) else None
    if not isinstance(entries, list):
        return []
    return [
        catalog[name]
        for entry in entries
        if isinstance(entry, dict)
        and isinstance(name := entry.get("name"), str)
        and name in catalog
    ]
