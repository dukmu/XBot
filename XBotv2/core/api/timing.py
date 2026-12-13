"""Timing projections derived from canonical conversation messages."""

from __future__ import annotations

from collections.abc import Iterable
from pydantic import BaseModel, ConfigDict, Field, field_serializer
from XBotv2.core.api.domain import ModelTiming
from XBotv2.core.api.messages import (
    AssistantMessage,
    ConversationMessage,
    HumanInputMessage,
    ToolMessage,
)


class SessionStats(BaseModel):
    turns: int = Field(default=0, ge=0)
    steps: int = Field(default=0, ge=0)
    llm_ms: float = Field(default=0.0, ge=0)
    tool_ms: float = Field(default=0.0, ge=0)
    ttft_ms: float = Field(default=0.0, ge=0)
    ttft_steps: int = Field(default=0, ge=0)
    decode_ms: float = Field(default=0.0, ge=0)
    decode_tokens: int = Field(default=0, ge=0)
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    def add(self, other: "SessionStats") -> "SessionStats":
        return SessionStats(
            turns=self.turns + other.turns,
            steps=self.steps + other.steps,
            llm_ms=self.llm_ms + other.llm_ms,
            tool_ms=self.tool_ms + other.tool_ms,
            ttft_ms=self.ttft_ms + other.ttft_ms,
            ttft_steps=self.ttft_steps + other.ttft_steps,
            decode_ms=self.decode_ms + other.decode_ms,
            decode_tokens=self.decode_tokens + other.decode_tokens,
        )

    @field_serializer("llm_ms", "tool_ms", "ttft_ms", "decode_ms")
    def _round_milliseconds(self, value: float) -> float:
        return round(value, 3)


def message_stats(message: ConversationMessage) -> SessionStats | None:
    if isinstance(message, HumanInputMessage):
        return SessionStats(turns=1)
    if isinstance(message, AssistantMessage):
        return model_step_stats(message.exchange.timing, message.exchange.usage.counters.output)
    if isinstance(message, ToolMessage):
        return SessionStats(tool_ms=message.timing.duration_ms)
    return None


def model_step_stats(timing: ModelTiming, output_tokens: int) -> SessionStats:
    decode_ms = timing.decode_ms
    return SessionStats(
        steps=1,
        llm_ms=timing.total_ms,
        ttft_ms=timing.first_delta_ms or 0.0,
        ttft_steps=1 if timing.first_delta_ms is not None else 0,
        decode_ms=decode_ms or 0.0,
        decode_tokens=output_tokens if decode_ms is not None else 0,
    )


def conversation_stats(messages: Iterable[ConversationMessage]) -> SessionStats:
    stats = SessionStats()
    for message in messages:
        if (value := message_stats(message)) is not None:
            stats = stats.add(value)
    return stats
