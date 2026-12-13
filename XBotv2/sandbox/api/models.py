"""Public sandbox capability and configuration contracts."""

from __future__ import annotations

from pathlib import Path
from typing import Protocol

from pydantic import BaseModel, ConfigDict, JsonValue
from xcore.api.services import ServiceKey


class SandboxConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    network: bool = True


class SandboxPort(Protocol):
    enabled: bool
    network: bool

    async def run_shell_to_file(
        self,
        command: str,
        output: Path,
        *,
        shell: str | None = None,
        cwd: str | None = None,
    ) -> int: ...

    async def run_shell(
        self,
        command: str,
        *,
        shell: str | None = None,
        cwd: str | None = None,
    ) -> str: ...

    async def filesystem(
        self,
        operation: str,
        args: dict[str, JsonValue],
    ) -> str | dict[str, JsonValue]: ...

    def resolve_filesystem_args(
        self,
        operation: str,
        args: dict[str, JsonValue],
    ) -> dict[str, JsonValue]: ...

    def check_filesystem_access(
        self,
        operation: str,
        args: dict[str, JsonValue],
    ) -> list[dict[str, JsonValue]]: ...


SANDBOX = ServiceKey[SandboxPort]("sandbox")
