"""Requests and results for the session-owned teams capability."""

from typing import Literal

from pydantic import Field

from XBotv2.core.api.domain import OperationThreadScope, StrictModel

CAPABILITY = "teams"
VERSION = 1


class Error(StrictModel):
    status: int = 400
    code: str
    message: str


class Team(StrictModel):
    team_id: str
    session_id: str
    name: str
    manager: str
    members: tuple[str, ...]
    revision: int


class ManageRequest(StrictModel):
    actor: OperationThreadScope
    action: Literal["create", "update", "dissolve"] = "create"
    team_id: str = ""
    name: str | None = None
    members: tuple[str, ...] | None = None
    expected_revision: int | None = Field(default=None, ge=0)
    operation_id: str | None = None


class Dissolved(StrictModel):
    dissolved: str


class Listing(StrictModel):
    teams: tuple[Team, ...] = ()


class Message(StrictModel):
    message_id: str
    team_id: str
    author: str
    text: str
    published_at_ms: int
    mentions: tuple[str, ...] = ()


class PublishRequest(StrictModel):
    actor: OperationThreadScope
    team_id: str = ""
    text: str = ""
    mentions: tuple[str, ...] = ()
    notify: Literal["none", "mentions", "all"] = "mentions"
    delivery: Literal["queue", "steer"] = "steer"
    operation_id: str | None = None


class DeliveryResult(StrictModel):
    thread_id: str
    accepted: bool = False
    error: str | None = None


class Published(StrictModel):
    message: Message
    deliveries: tuple[DeliveryResult, ...] = ()


class Count(StrictModel):
    total: Literal[True]


class Latest(StrictModel):
    latest: int = Field(ge=0)


class ByIds(StrictModel):
    ids: tuple[str, ...]


class After(StrictModel):
    after: str
    count: int | None = Field(default=None, ge=0)


Selection = Count | Latest | ByIds | After


class ReadRequest(StrictModel):
    actor: OperationThreadScope
    team_id: str = ""
    selection: Selection = Latest(latest=10)


class Page(StrictModel):
    total: int
    messages: tuple[Message, ...] = ()
    missing_ids: tuple[str, ...] = ()
    cursor: str | None = None
