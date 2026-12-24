"""Public configuration and protocol contracts for conversation compaction."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field
from XBotv2.compact.api.protocol import CompactionMetrics, CompactionReason
from XBotv2.core.api.domain import HistoryRevision, MessageId, ModelRoute
from XBotv2.core.api.messages import CompactionSummaryMessage


COMPACTION_OPERATION_PREFIX = "compact:"


class CompactConfig(BaseModel):
    """The persisted and resolved configuration for ``compact``."""

    model_config = ConfigDict(extra="forbid")

    automatic: bool = Field(default=True, description="Compact automatically as the model context fills.")
    model_route: ModelRoute | None = Field(default=None, description="Null follows the active conversation route.")
    output_reservation: int | None = Field(
        default=None, ge=0, description="Optional output headroom for the automatic trigger. Null uses the configured trigger ratio.",
    )
    trigger_ratio: float = Field(
        default=0.8, gt=0.0, le=1.0, description="Fraction of the context window that triggers compaction. 0.8 means 80%.",
    )
    target_ratio: float = Field(
        default=0.4, gt=0.0, lt=1.0, description="Desired fraction of the window after compaction.",
    )
    user_input_tokens: int = Field(
        default=8192, ge=0, description="Budget for recent historical user quotes. Zero disables quotes.",
    )
    keep_recent_turns: int = Field(default=4, ge=1, description="Preferred number of recent turns to keep when older turns are available.")
    summary_max_chars: int = Field(default=8_000, ge=1, description="Target summary length in characters.")


class CompactionSelection(BaseModel):
    expected_revision: HistoryRevision
    source_ids: tuple[MessageId, ...] = Field(min_length=1)
    model_config = ConfigDict(extra="forbid", frozen=True)


class CompactionPlan(BaseModel):
    id: str = Field(min_length=1)
    reason: CompactionReason
    selection: CompactionSelection
    summary: CompactionSummaryMessage
    metrics: CompactionMetrics
    model_config = ConfigDict(extra="forbid", frozen=True)


__all__ = [
    "COMPACTION_OPERATION_PREFIX",
    "CompactConfig",
    "CompactionMetrics",
    "CompactionPlan",
    "CompactionSelection",
    "CompactionReason",
]
