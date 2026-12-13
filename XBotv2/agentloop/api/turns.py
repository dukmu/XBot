"""Public facts about the end of a turn."""

from typing import Annotated, Literal, TypeAlias
from pydantic import BaseModel, ConfigDict, Field
from XBotv2.core.api.domain import UsageDelta


class TurnFinished(BaseModel):
    kind: Literal["finished"] = "finished"
    stop_reason: str = Field(min_length=1)
    model_config = ConfigDict(extra="forbid", frozen=True)

    @property
    def completed(self) -> bool:
        return self.stop_reason in {"completed", "max_iterations", "max_tool_calls"}


class TurnCancelled(BaseModel):
    kind: Literal["cancelled"] = "cancelled"
    reason: str = Field(min_length=1)
    model_config = ConfigDict(extra="forbid", frozen=True)


TurnOutcome: TypeAlias = Annotated[
    TurnFinished | TurnCancelled,
    Field(discriminator="kind"),
]


class LoopTurnEnded(BaseModel):
    kind: Literal["turn_ended"] = "turn_ended"
    turn: int = Field(ge=1)
    outcome: TurnOutcome
    duration_ms: float | None = Field(default=None, ge=0)
    usage: UsageDelta | None = None
    model_requests: int = Field(default=0, ge=0)
    model_config = ConfigDict(extra="forbid", frozen=True)
