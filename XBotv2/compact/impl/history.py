"""History boundaries for conversation compaction."""

from __future__ import annotations

from typing import Sequence
from XBotv2.core.api.messages import (
    AssistantMessage,
    CompactionSummaryMessage,
    ConversationMessage,
    HumanInputMessage,
    RuntimeNoticeMessage,
    ToolMessage,
)
from XBotv2.core.api.parts import TextPart
from XBotv2.core.api.tools import ToolCall, tool_outcome_parts


def history_chars(messages: Sequence[ConversationMessage]) -> int:
    total = 0
    for message in messages:
        if isinstance(message, (HumanInputMessage, RuntimeNoticeMessage, AssistantMessage)):
            total += sum(len(part.text) for part in message.parts if isinstance(part, TextPart))
        elif isinstance(message, ToolMessage):
            total += sum(
                len(part.text)
                for part in tool_outcome_parts(message.outcome)
                if isinstance(part, TextPart)
            )
        elif isinstance(message, CompactionSummaryMessage):
            total += len(message.summary)
    return total


def compact_prefix_ends(
    messages: Sequence[ConversationMessage], turn_starts: Sequence[str], keep_recent_turns: int,
) -> frozenset[int]:
    if keep_recent_turns < 1:
        raise ValueError("keep_recent_turns must be >= 1")
    if len(turn_starts) <= keep_recent_turns:
        return frozenset()
    eligible = set(turn_starts[1 : len(turn_starts) - keep_recent_turns + 1])
    boundaries = tool_pairing_boundaries(messages)
    return frozenset(i for i, message in enumerate(messages) if message.id in eligible and boundaries[i])


def tool_pairing_boundaries(messages: Sequence[ConversationMessage]) -> list[bool]:
    pending: set[str] = set()
    boundaries = [True]
    for message in messages:
        if isinstance(message, AssistantMessage):
            calls = {str(part.id) for part in message.parts if isinstance(part, ToolCall)}
            if calls & pending:
                raise ValueError("duplicate tool call id in conversation history")
            pending.update(calls)
        elif isinstance(message, ToolMessage):
            call_id = str(message.call.id)
            if call_id not in pending:
                raise ValueError("tool result has no matching assistant tool call in history")
            pending.remove(call_id)
        boundaries.append(not pending)
    return boundaries


__all__ = ["compact_prefix_end", "history_chars", "tool_pairing_boundaries"]
