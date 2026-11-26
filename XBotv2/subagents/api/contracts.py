"""Public declarations owned by the subagent capability."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from xcore.api.services import ServiceKey

from XBotv2.protocol.api.models import OperationThreadScope, WireModel


class SubagentsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    timeout_seconds: float = Field(default=600.0, ge=0, allow_inf_nan=False)
    max_live_threads: int | None = Field(default=None, ge=0)


class SubagentAgentError(RuntimeError):
    def __init__(self, message: str, code: str = "agent_not_found", thread_id: str = ""):
        super().__init__(message)
        self.code = code
        self.thread_id = thread_id


SUBAGENTS = ServiceKey("subagents")
SUBAGENT_CONTROL = ServiceKey("subagents.control")


class ChildSpawn(WireModel):
    prompt: str = ""
    agent: str = ""
    thread_id: str = ""
    session_id: str = ""
    parent_thread_id: str = ""
    background: bool = True
    timeout_seconds: float | None = None


class ChildList(WireModel):
    session_id: str | None = None
    parent_thread_id: str | None = None


class ChildInteraction(WireModel):
    sender: OperationThreadScope
    action: Literal["send", "wait", "interrupt", "close", "resume"] = "wait"
    thread_id: str = ""
    message: str = ""
    delivery: Literal["steer", "queue"] = "steer"
    timeout_seconds: float = 0
    thread_ids: tuple[str, ...] = ()
    mode: Literal["any", "all"] = "any"


class ChildState(WireModel):
    thread_id: str
    agent: str
    state: Literal["idle", "running", "error", "closed"]
    session_id: str
    parent_thread_id: str


class ChildError(WireModel):
    code: str
    message: str
    thread_id: str = ""


class ChildWait(WireModel):
    reason: Literal["ready", "steered", "timeout", "empty"]
    threads: tuple[ChildState, ...]
