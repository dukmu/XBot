"""Canonical conversation archive, independently of an active loop."""

from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol
from pydantic import BaseModel, ConfigDict

from xcore.api.services import ServiceKey

from XBotv2.agentloop.api.contracts import InboxItem
from XBotv2.core.api.domain import Cursor, InboxTarget
from XBotv2.core.api.history import HistoryPage, TrajectoryRead
from XBotv2.core.api.messages import ConversationMessage
from XBotv2.core.api.timing import SessionStats
from XBotv2.core.api.artifacts import ArtifactPayload, ArtifactRef
from XBotv2.session.api.records import DisplayHistoryPage


ExecutionStatus = Literal["running", "completed", "failed", "cancelled", "interrupted"]
InputStatus = Literal["pending", "removed", "discarded", "consumed"]


class ExecutionRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    turn_id: str
    input_ids: tuple[str, ...]
    status: ExecutionStatus
    final_message_id: str | None = None


class InputRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    input_id: str
    status: InputStatus
    source: str | None
    event: str | None
    target: InboxTarget


@dataclass(frozen=True, slots=True)
class InputProgress:
    status: InputStatus
    target: InboxTarget
    execution_status: ExecutionStatus | None
    turn_message_id: str | None
    final_message_id: str | None


class ConversationArchive(Protocol):
    async def session_has_messages(self, session_id: str, *, recover: bool = False) -> bool: ...
    async def sessions_with_messages(self, session_ids: tuple[str, ...]) -> set[str]: ...
    async def execution_for_turn(
        self, session_id: str, thread_id: str, turn_id: str
    ) -> ExecutionRecord | None: ...
    async def execution_for_input(
        self, session_id: str, thread_id: str, input_id: str
    ) -> ExecutionRecord | None: ...
    async def input_for_id(
        self, session_id: str, thread_id: str, input_id: str
    ) -> tuple[InboxItem, InputRecord] | None: ...
    async def input_progress(
        self, session_id: str, thread_id: str, input_id: str,
    ) -> InputProgress | None: ...
    async def execution_output(
        self, session_id: str, thread_id: str, message_id: str | None,
    ) -> tuple[ConversationMessage | None, int, int]: ...
    async def latest_input(
        self,
        session_id: str,
        thread_id: str,
        *,
        source: str | None = None,
        event: str | None = None,
    ) -> InputRecord | None: ...
    async def latest_execution(self, session_id: str, thread_id: str) -> ExecutionRecord | None: ...
    async def pending_wake_ids(self, session_id: str, thread_id: str) -> tuple[str, ...]: ...
    async def recovery_previews(
        self, session_id: str, thread_id: str
    ) -> tuple[tuple[str, str], ...]: ...
    async def recovery_text(self, session_id: str, thread_id: str, input_id: str) -> str | None: ...
    async def message(
        self, session_id: str, thread_id: str, message_id: str
    ) -> ConversationMessage: ...
    async def surface(self, session_id: str, thread_id: str) -> tuple[ConversationMessage, ...]: ...
    async def turn_count(self, session_id: str, thread_id: str) -> int: ...
    async def surface_stats(self, session_id: str, thread_id: str) -> tuple[int, SessionStats]: ...
    async def message_count(self, session_id: str, thread_id: str) -> int: ...
    async def message_page(
        self,
        session_id: str,
        thread_id: str,
        *,
        cursor: Cursor | None = None,
        limit: int = 160,
        before_id: str | None = None,
        after_id: str | None = None,
        oldest: bool = False,
    ) -> HistoryPage[ConversationMessage]: ...
    async def display_page(
        self,
        session_id: str,
        thread_id: str,
        *,
        cursor: Cursor | None = None,
        limit: int = 160,
        before_id: str | None = None,
        after_id: str | None = None,
    ) -> DisplayHistoryPage: ...
    async def display_body(
        self,
        session_id: str,
        thread_id: str,
        message_id: str,
        *,
        field: str,
        offset: int = 0,
        limit: int = 4096,
    ): ...
    async def trajectory_page(
        self,
        session_id: str,
        thread_id: str,
        *,
        cursor: Cursor | None = None,
        limit: int = 160,
        before: int | None = None,
    ) -> TrajectoryRead: ...
    async def record_selection(
        self,
        session_id: str,
        thread_id: str,
        *,
        after_seq: int = 0,
        through_seq: int | None = None,
        record_ids: list[str] | None = None,
    ) -> ArtifactRef: ...
    async def artifact(
        self,
        session_id: str,
        thread_id: str,
        artifact_id: str,
        *,
        offset: int = 0,
        limit: int | None = None,
    ) -> ArtifactPayload: ...
    async def export_rollout(self, session_id: str, thread_id: str, destination: Path) -> Path: ...
    async def import_rollout(
        self,
        source: Path,
        *,
        workspace_root: Path | None = None,
        provider: str | None = None,
    ) -> str: ...


ARCHIVE: ServiceKey[ConversationArchive] = ServiceKey("conversation_archive")
