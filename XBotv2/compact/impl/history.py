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


def compaction_cuts(
    messages: Sequence[ConversationMessage], turn_starts: Sequence[str], keep_recent_turns: int,
) -> frozenset[int]:
    """Prefer whole turns. Under pressure the retention target must allow progress."""
    if len(turn_starts) >= 2:
        keep = keep_recent_turns if len(turn_starts) > keep_recent_turns else 1
        return compact_prefix_ends(messages, turn_starts, keep)

    # An earlier partial compaction can leave a summary and a turn fragment
    # before the next recorded turn. Finish that fragment first.
    boundaries = tool_pairing_boundaries(messages)
    if turn_starts:
        first = next((i for i, m in enumerate(messages) if m.id == turn_starts[0]), 0)
        if first > 1 and boundaries[first] and isinstance(messages[0], CompactionSummaryMessage):
            return frozenset({first})

    # One long-running turn. Keep the newest tool exchange intact, including
    # parallel calls. Never count a steer or an individual result as a turn.
    ends = [
        i for i, m in enumerate(messages, 1)
        if isinstance(m, ToolMessage) and boundaries[i]
    ]
    return frozenset(ends[:-1])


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


__all__ = ["compact_prefix_ends", "compaction_cuts", "history_chars", "tool_pairing_boundaries"]
