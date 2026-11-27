"""Usage accounting capability and cold lookup."""

from typing import Protocol
from xcore.api.services import ServiceKey
from XBotv2.core.api.domain import RequestObservation, UsageDelta, UsageSnapshot

class UsagePort(Protocol):
    def snapshot(self) -> UsageSnapshot: ...
    async def record(
        self, observation: RequestObservation, usage: UsageDelta
    ) -> UsageSnapshot: ...


USAGE = ServiceKey[UsagePort]("usage")


class UsageArchivePort(Protocol):
    async def read(self, session_id: str, thread_id: str) -> UsageSnapshot: ...


USAGE_ARCHIVE: ServiceKey[UsageArchivePort] = ServiceKey("usage_archive")
