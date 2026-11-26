"""Foreground terminal client capability."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from XBotv2.agentloop.api.models import MediaInput
from XBotv2.core.api.history import HistoryPage
from XBotv2.session.api.contracts import SessionSummary
from XBotv2.session.api.records import DisplayRecord
from xcore.api.services import ServiceKey
from XBotv2.loader.api.tree import OverlayYamlError


class TerminalClient(Protocol):
    """Async foreground client provided by the selected client plugin."""

    async def run(self) -> None: ...

    def request_stop(self, reason: str) -> None: ...


TERMINAL_CLIENT = ServiceKey[TerminalClient]("terminal_client")


@dataclass(frozen=True, slots=True)
class TerminalDraft:
    text: str
    literal: bool
    attachments: tuple[MediaInput, ...]


@dataclass(frozen=True, slots=True)
class LocalSessionStartup:
    history: HistoryPage[DisplayRecord]
    wait_ready: Callable[[], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class LocalSessionNavigation:
    catalog: Callable[[], tuple[SessionSummary, ...]] | None = None
    request: Callable[[str | None, TerminalDraft, str | None], None] | None = None
    draft: TerminalDraft | None = None
    notice: str = ""
    reload: Callable[[str, str, str, TerminalDraft, bool], None] | None = None
    preserve_unactivated: bool = False
    open_unactivated: bool = False
    startup: LocalSessionStartup | None = None


LOCAL_SESSION_NAVIGATION = ServiceKey[LocalSessionNavigation]("local_session_navigation")


def resolve_local_workspace(current: Path, name: str | None) -> Path:
    candidate = Path(name) if name is not None else Path(".")
    if name == "~" or (name is not None and name.startswith("~/")):
        candidate = candidate.expanduser()
    workspace = (current / candidate).resolve()
    if not workspace.is_dir():
        raise ValueError(f"Workspace does not exist: {workspace}")
    return workspace


async def repair_overlay(error: OverlayYamlError) -> bool:
    from XBotv2.tui.impl.terminal import repair_overlay_file

    return await repair_overlay_file(error)
