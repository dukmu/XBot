"""Token estimation and budget values owned by core."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pydantic import BaseModel, ConfigDict, Field
from XBotv2.core.api.messages import (
    AssistantMessage,
    CompactionSummaryMessage,
    ConversationMessage,
    HumanInputMessage,
    RuntimeNoticeMessage,
    ToolMessage,
)
from XBotv2.core.api.parts import ReasoningPart, TextPart
from XBotv2.core.api.provider import (
    ModelRequest,
    ProviderAssistant,
    ProviderSystem,
    ProviderTool,
    ProviderUser,
    ToolSchema,
)
from XBotv2.core.api.tools import Tool, ToolCall, tool_outcome_parts


class TokenBudget(BaseModel):
    context_window: int = Field(ge=1)
    output_reservation: int = Field(ge=0)
    used: int = Field(ge=0)
    model_config = ConfigDict(extra="forbid", frozen=True)

    @property
    def remaining(self) -> int:
        return self.context_window - self.output_reservation - self.used

    @property
    def over_budget(self) -> bool:
        return self.remaining < 0

    @property
    def excess(self) -> int:
        return max(0, -self.remaining)


def estimate_text_tokens(text: str) -> int:
    if not text:
        return 0
    return max(1, (len(text) + 3) // 4, (len(text.encode("utf-8")) + 2) // 3)


def _parts_tokens(parts: Sequence[object]) -> int:
    total = 0
    for part in parts:
        if isinstance(part, (TextPart, ReasoningPart)):
            total += estimate_text_tokens(part.text)
        elif isinstance(part, ToolCall):
            total += estimate_text_tokens(part.name)
            total += estimate_text_tokens(_stable_json(part.args))
    return total


def estimate_messages_tokens(
    messages: Sequence[ConversationMessage | object],
) -> int:
    return sum(estimate_message_tokens(message) for message in messages)


def estimate_message_tokens(message: ConversationMessage | object) -> int:
    if isinstance(message, (HumanInputMessage, RuntimeNoticeMessage, AssistantMessage)):
        return 4 + _parts_tokens(message.parts)
    if isinstance(message, ToolMessage):
        return 4 + estimate_text_tokens(message.call.name) + _parts_tokens(tool_outcome_parts(message.outcome))
    if isinstance(message, CompactionSummaryMessage):
        return 4 + estimate_text_tokens(message.summary)
    if isinstance(message, (ProviderSystem, ProviderUser, ProviderAssistant)):
        return 4 + _parts_tokens(message.parts)
    if isinstance(message, ProviderTool):
        return 4 + _parts_tokens(message.parts) + estimate_text_tokens(message.call_id)
    raise TypeError(f"Unsupported message for token estimation: {message!r}")


def _estimate_tool_tokens(tool: Tool | ToolSchema) -> int:
    return estimate_text_tokens(_stable_json(
        tool.provider_schema() if isinstance(tool, Tool) else tool.model_dump(mode="json")
    ))


def estimate_tool_schema_tokens(tools: Sequence[Tool | ToolSchema]) -> int:
    return sum(_estimate_tool_tokens(tool) for tool in tools)


def estimate_request_tokens(
    messages: Sequence[ConversationMessage | object],
    tools: Sequence[Tool | ToolSchema] = (),
    *,
    message_costs: list[int] | None = None,
    cost_cache: dict[int, tuple[object, int]] | None = None,
) -> int:
    if cost_cache is not None:
        current = {}

        def cost(value, estimate):
            identity = id(value)
            entry = current.get(identity) or cost_cache.get(identity)
            if entry is None:
                entry = (value, estimate(value))
            current[identity] = entry
            return entry[1]

        costs = message_costs if message_costs is not None else []
        costs.extend(cost(message, estimate_message_tokens) for message in messages)
        total = sum(costs) + sum(cost(tool, _estimate_tool_tokens) for tool in tools)
        cost_cache.clear()
        cost_cache.update(current)
        return total
    if message_costs is None:
        return estimate_messages_tokens(messages) + estimate_tool_schema_tokens(tools)
    message_costs.extend(estimate_message_tokens(message) for message in messages)
    return sum(message_costs) + estimate_tool_schema_tokens(tools)


def estimate_model_request_tokens(request: ModelRequest) -> int:
    return estimate_request_tokens(request.messages, request.tools)


def context_token_limit(
    max_context_tokens: int,
    *,
    trigger_ratio: float,
    output_reservation: int = 0,
) -> int:
    ratio_limit = int(max_context_tokens * trigger_ratio)
    output_limit = max(1, max_context_tokens - output_reservation)
    return max(1, min(ratio_limit, output_limit))


def _stable_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
