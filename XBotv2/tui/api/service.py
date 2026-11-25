"""Foreground terminal client capability."""

from typing import Protocol
from xcore.api.services import ServiceKey
from XBotv2.loader.api.tree import OverlayYamlError


class TerminalClient(Protocol):
    """Async foreground client provided by the selected client plugin."""

    async def run(self) -> None: ...

    def request_stop(self, reason: str) -> None: ...


TERMINAL_CLIENT = ServiceKey[TerminalClient]("terminal_client")


async def repair_overlay(error: OverlayYamlError) -> bool:
    from XBotv2.tui.impl.terminal import repair_overlay_file

    return await repair_overlay_file(error)
