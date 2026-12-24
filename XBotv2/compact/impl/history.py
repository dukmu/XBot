"""History boundaries for conversation compaction."""

from __future__ import annotations

from typing import Sequence
from XBotv2.core.api.tokens import estimate_message_tokens, estimate_text_tokens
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
            total += len(message.summary) + sum(map(len, message.user_excerpts))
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


def recent_user_inputs(messages: Sequence[ConversationMessage], budget: int) -> tuple[str, ...]:
    """Carry intact quotes forward, newest first for selection, oldest first for reading."""
    kept = []
    for message in reversed(messages):
        if isinstance(message, HumanInputMessage):
            inputs = ("".join(p.text for p in message.parts if isinstance(p, TextPart)),)
        elif isinstance(message, CompactionSummaryMessage):
            inputs = reversed(message.user_excerpts)
        else:
            continue
        for text in inputs:
            if not text.strip():
                continue
            cost = estimate_text_tokens(text)
            if cost > budget:
                return tuple(reversed(kept))
            kept.append(text)
            budget -= cost
    return tuple(reversed(kept))


def compaction_cuts(
    messages: Sequence[ConversationMessage], turn_starts: Sequence[str], keep_recent_turns: int,
    *, history_budget: int, measured_history: int | None,
) -> frozenset[int]:
    """Fit the retained suffix, using only the current request as calibration."""
    boundaries = tool_pairing_boundaries(messages)
    starts = set(turn_starts)
    turns = []
    groups = []
    for i, message in enumerate(messages):
        if message.id in starts and i and boundaries[i]:
            if i > 1 or not isinstance(messages[0], CompactionSummaryMessage):
                turns.append(i)
        if isinstance(message, ToolMessage) and boundaries[i + 1]:
            groups.append(i + 1)
    # Never split the newest parallel tool group. Earlier complete turns take
    # precedence over cutting into the current turn.
    groups = groups[:-1]
    if not turns and not groups:
        return frozenset()

    costs = [estimate_message_tokens(message) for message in messages]
    # The last response measured its input, excluding itself and subsequent
    # tool output. Keep new content outside the calibration.
    last = next((i for i in range(len(messages) - 1, -1, -1)
                 if isinstance(messages[i], AssistantMessage)), 0)
    if measured_history is not None and last:
        total = sum(costs[:last])
        if total:
            for i in range(last):
                costs[i] = costs[i] * measured_history / total
    remaining = history_budget
    earliest = len(messages)
    while earliest and costs[earliest - 1] <= remaining:
        earliest -= 1
        remaining -= costs[earliest]

    if turns:
        preferred = turns[-keep_recent_turns] if len(turns) >= keep_recent_turns else turns[0]
        split = next((i for i in turns if i >= max(earliest, preferred)), None)
        if split is not None:
            return frozenset({split})
        groups = [end for end in groups if end > turns[-1]]
        if not groups:
            return frozenset({turns[-1]})
    return frozenset({next((end for end in groups if end >= earliest), groups[-1])})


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
