"""Filesystem execution selection for optional tool providers."""

from dataclasses import dataclass, field
from typing import Protocol

from pydantic import JsonValue
from xcore.api.context import Context
from xcore.api.events import EventKey


class FilesystemExecutor(Protocol):
    async def filesystem(self, operation: str, args: dict[str, JsonValue]) -> str | dict[str, JsonValue]: ...
    def resolve_filesystem_args(
        self, operation: str, args: dict[str, JsonValue]
    ) -> dict[str, JsonValue]: ...
    def check_filesystem_access(
        self, operation: str, args: dict[str, JsonValue]
    ) -> list[dict[str, JsonValue]]: ...


@dataclass(frozen=True, slots=True)
class SelectFilesystemExecutor:
    """Request an optional executor for one tool call."""


SELECT_FILESYSTEM_EXECUTOR: EventKey[SelectFilesystemExecutor] = EventKey(
    "coretools/filesystem-executor"
)


@dataclass(slots=True)
class NetworkAccess:
    """Check a direct HTTP URL or the thread's use of a managed network client.

    An empty URL field denotes a thread-level check for Chromium and search.
    """

    url: str | None
    _allowed: bool = field(default=False, init=False)
    _denial: str | None = field(default=None, init=False)

    def allow(self) -> None:
        self._allowed = True

    def deny(self, reason: str) -> None:
        if self._denial is None:
            self._denial = reason or "Network access was denied"

    @property
    def denial(self) -> str | None:
        if self._denial is not None:
            return self._denial
        return None if self._allowed else "Network access is disabled for this thread"


CHECK_NETWORK_ACCESS: EventKey[NetworkAccess] = EventKey("coretools/check-network-access")


async def check_network_access(ctx: Context, url: str | None) -> str | None:
    access = NetworkAccess(url)
    await ctx.emit(CHECK_NETWORK_ACCESS, access)
    return access.denial


@dataclass(frozen=True, slots=True)
class SelectShellExecutor:
    """Request the executor configured for this thread."""


SELECT_SHELL_EXECUTOR: EventKey[SelectShellExecutor] = EventKey("coretools/shell-executor")
