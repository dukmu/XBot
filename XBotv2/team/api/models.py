"""Requests and results for the session-owned teams capability."""

from typing import Literal

from pydantic import Field

from XBotv2.protocol.api.models import OperationThreadScope, WireModel

CAPABILITY = "teams"
VERSION = 1


class Error(WireModel):
    status: int = 400
    code: str
    message: str


class Team(WireModel):
    team_id: str
    session_id: str
    name: str
    manager: str
    members: tuple[str, ...]
    revision: int


class ManageRequest(WireModel):
    actor: OperationThreadScope
    action: Literal["create", "update", "dissolve"] = "create"
    team_id: str = ""
    name: str | None = None
    members: tuple[str, ...] | None = None
    expected_revision: int | None = Field(default=None, ge=0)
    operation_id: str | None = None


class Dissolved(WireModel):
    dissolved: str


class Listing(WireModel):
    teams: tuple[Team, ...] = ()


class Message(WireModel):
    message_id: str
    team_id: str
    author: str
    text: str
    published_at_ms: int
    mentions: tuple[str, ...] = ()


class PublishRequest(WireModel):
    actor: OperationThreadScope
    team_id: str = ""
    text: str = ""
    mentions: tuple[str, ...] = ()
    notify: Literal["none", "mentions", "all"] = "mentions"
    delivery: Literal["queue", "steer"] = "steer"
    operation_id: str | None = None


class DeliveryResult(WireModel):
    thread_id: str
    accepted: bool = False
    error: str | None = None


class Published(WireModel):
    message: Message
    deliveries: tuple[DeliveryResult, ...] = ()


class Count(WireModel):
    total: Literal[True]


class Latest(WireModel):
    latest: int = Field(ge=0)


class ByIds(WireModel):
    ids: tuple[str, ...]


class After(WireModel):
    after: str
    count: int | None = Field(default=None, ge=0)


Selection = Count | Latest | ByIds | After


class ReadRequest(WireModel):
    actor: OperationThreadScope
    team_id: str = ""
    selection: Selection = Latest(latest=10)


class Page(WireModel):
    total: int
    messages: tuple[Message, ...] = ()
    missing_ids: tuple[str, ...] = ()
    cursor: str | None = None
