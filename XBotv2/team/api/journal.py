"""Portable team records and the runtime binding to a shared session."""

import json
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from typing import Literal

from xcore.api.services import ServiceKey

from XBotv2.protocol.api.models import WireModel
from XBotv2.team.api.models import (
    Listing,
    ManageRequest,
    Message,
    Page,
    PublishRequest,
    Selection,
    Team,
)


class TeamReceipt(WireModel):
    operation_id: str
    action: Literal["create", "update", "dissolve", "publish"]
    fingerprint: str


class TeamChange(WireModel):
    team_id: str
    expected_revision: int
    team: Team | None = None
    dissolved: Literal[True] | None = None
    message: Message | None = None
    receipt: TeamReceipt | None = None


@dataclass(frozen=True, slots=True)
class SavedOperation:
    team_id: str
    message_id: str | None
    receipt: TeamReceipt


def fingerprint(request: ManageRequest | PublishRequest) -> str:
    body = request.model_dump(mode="json", exclude_none=True)
    return sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()


@dataclass(frozen=True, slots=True)
class SharedTeams:
    session_id: str
    get: Callable[[str], Team | None]
    named: Callable[[str], Team | None]
    list: Callable[[str], Listing]
    read: Callable[[str, Selection], Page]
    receipt: Callable[[str], SavedOperation | None]
    record: Callable[[TeamChange], None]
    accepted_input: Callable[[str, str], bool]


SHARED_TEAMS = ServiceKey[SharedTeams]("teams.shared_journal")
