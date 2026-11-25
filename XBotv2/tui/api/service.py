"""Foreground terminal client capability."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol
from XBotv2.agentloop.api.models import MediaInput
from XBotv2.session.api.contracts import SessionSummary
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
class LocalSessionNavigation:
    catalog: Callable[[], tuple[SessionSummary, ...]] | None = None
    request: Callable[[str | None, TerminalDraft, str | None], None] | None = None
    draft: TerminalDraft | None = None
    notice: str = ""
    reload: Callable[[str, str, str, TerminalDraft], None] | None = None


LOCAL_SESSION_NAVIGATION = ServiceKey[LocalSessionNavigation]("local_session_navigation")


async def repair_overlay(error: OverlayYamlError) -> bool:
    from XBotv2.tui.impl.terminal import repair_overlay_file

    return await repair_overlay_file(error)
