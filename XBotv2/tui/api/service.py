"""Foreground terminal client capability."""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from xcore.api.services import ServiceKey

from XBotv2.agentloop.api.models import MediaInput


class TerminalClient(Protocol):
    """Async foreground client provided by the selected client plugin."""

    async def run(self) -> None: ...

    def request_stop(self, reason: str) -> None: ...


TERMINAL_CLIENT = ServiceKey[TerminalClient]("terminal_client")


@dataclass(frozen=True, slots=True)
class TerminalLaunch:
    workspace: str | None = None
    agent: str | None = None


TERMINAL_LAUNCH = ServiceKey[TerminalLaunch]("terminal_launch")


@dataclass(frozen=True, slots=True)
class TerminalDraft:
    text: str
    literal: bool
    attachments: tuple[MediaInput, ...]


@dataclass(frozen=True, slots=True)
class LocalSessionNavigation:
    draft: TerminalDraft | None = None
    reload: Callable[[str, str, str, TerminalDraft, bool], None] | None = None
    preserve_unactivated: bool = False
    open_unactivated: bool = False
    launch_workspace: Path | None = None


LOCAL_SESSION_NAVIGATION = ServiceKey[LocalSessionNavigation]("local_session_navigation")


def resolve_local_workspace(current: Path, name: str | None) -> Path:
    candidate = Path(name) if name is not None else Path(".")
    if name == "~" or (name is not None and name.startswith("~/")):
        candidate = candidate.expanduser()
    workspace = (current / candidate).resolve()
    if not workspace.is_dir():
        raise ValueError(f"Workspace does not exist: {workspace}")
    return workspace
