"""Goal state carried between runtimes under the shared session writer lease."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

GOAL_FIELD_LIMIT = 4_000
MAX_GOAL_INTEGER = (1 << 63) - 1


class GoalCounters(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    rounds_started: int = Field(ge=0, le=MAX_GOAL_INTEGER)
    tool_calls: int = Field(ge=0, le=MAX_GOAL_INTEGER)
    input_tokens: int = Field(ge=0, le=MAX_GOAL_INTEGER)
    output_tokens: int = Field(ge=0, le=MAX_GOAL_INTEGER)


class GoalCheckpoint(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, allow_inf_nan=False)

    phase: Literal["active", "paused", "blocked", "complete"]
    goal_id: str = Field(min_length=1)
    revision: int = Field(ge=1, le=MAX_GOAL_INTEGER)
    objective: str = Field(min_length=1, max_length=GOAL_FIELD_LIMIT)
    started_at: float
    stats: GoalCounters
    round_limit: int | None = Field(default=None, ge=1, le=MAX_GOAL_INTEGER)
    checkpoint: str | None = Field(default=None, min_length=1, max_length=GOAL_FIELD_LIMIT)
    next_action: str | None = Field(default=None, min_length=1, max_length=GOAL_FIELD_LIMIT)
    checkpoint_revision: int | None = Field(default=None, ge=1, le=MAX_GOAL_INTEGER)
    reason: str | None = Field(default=None, min_length=1)
    phase_at: float | None = None

    @model_validator(mode="after")
    def _validate_phase_and_progress(self):
        if (self.phase == "active") != (self.reason is None) or (
            self.phase == "active" and self.phase_at is not None
        ):
            raise ValueError("Goal phase and reason do not match")
        if len(
            {self.checkpoint is None, self.next_action is None, self.checkpoint_revision is None}
        ) != 1 or (
            self.checkpoint_revision is not None and self.checkpoint_revision > self.revision
        ):
            raise ValueError("Goal progress requires a next action and matching revision")
        if self.stats.input_tokens + self.stats.output_tokens > MAX_GOAL_INTEGER:
            raise ValueError("Goal token total is out of range")
        return self
