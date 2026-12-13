"""Public declarations owned by the subagent capability."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from xcore.api.services import ServiceKey

from XBotv2.core.api.domain import InputDelivery, ModelRoute, OperationThreadScope, StrictModel


class SubagentsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    timeout_seconds: float = Field(default=0.0, ge=0, allow_inf_nan=False)
    max_live_threads: int | None = Field(default=None, ge=0)
    allowed_model_routes: tuple[ModelRoute, ...] = Field(
        default=(), description="Routes a caller may explicitly select. Empty allows the parent's route.",
    )


class SubagentAgentError(RuntimeError):
    def __init__(self, message: str, code: str = "agent_not_found", thread_id: str = ""):
        super().__init__(message)
        self.code = code
        self.thread_id = thread_id


SUBAGENTS = ServiceKey("subagents")
SUBAGENT_CONTROL = ServiceKey("subagents.control")


class ChildSpawn(StrictModel):
    prompt: str = ""
    agent: str = ""
    thread_id: str = ""
    session_id: str = ""
    parent_thread_id: str = ""
    background: bool = True
    timeout_seconds: float | None = None
    provider: str = ""
    model: str = ""
    reasoning_effort: str = ""


class ChildList(StrictModel):
    session_id: str | None = None
    parent_thread_id: str | None = None


class ChildInteraction(StrictModel):
    sender: OperationThreadScope
    action: Literal["send", "wait", "read", "interrupt", "close", "resume"] = "wait"
    thread_id: str = ""
    message: str = ""
    delivery: InputDelivery = "steer"
    wake: bool = True
    reopen: bool = False
    timeout_seconds: float = 0
    thread_ids: tuple[str, ...] = ()
    mode: Literal["any", "all"] = "any"
    cursor: int | None = Field(default=None, ge=0)
    max_chars: int = Field(default=8000, ge=1)


class ChildState(StrictModel):
    thread_id: str
    agent: str
    state: Literal["idle", "running", "error", "closed"]
    session_id: str
    parent_thread_id: str
    provider: str = ""
    model: str = ""
    reasoning_effort: str = ""
    task_status: str = ""


class ChildError(StrictModel):
    code: str
    message: str
    thread_id: str = ""


class ChildWait(StrictModel):
    reason: Literal["ready", "steered", "timeout", "empty"]
    threads: tuple[ChildState, ...]


class ChildRead(StrictModel):
    status: str
    content: str = ""
    next_cursor: int | None = None
