"""Typed session-owned tools for team membership and board messages."""

from typing import Protocol

from xcore.api.services import ServiceKey

from XBotv2.protocol.api.models import OperationThreadScope
from XBotv2.team.api.models import (
    Dissolved,
    Listing,
    ManageRequest,
    Page,
    Published,
    PublishRequest,
    ReadRequest,
    Team,
)


class TeamPort(Protocol):
    async def manage(self, request: ManageRequest) -> Team | Dissolved: ...
    async def list(self, actor: OperationThreadScope) -> Listing: ...
    async def publish(self, request: PublishRequest) -> Published: ...
    async def read(self, request: ReadRequest) -> Page: ...


TEAM: ServiceKey[TeamPort] = ServiceKey("teams")
