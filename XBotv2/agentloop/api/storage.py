"""Canonical conversation archive, independently of an active loop."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol
from pydantic import BaseModel, ConfigDict, JsonValue

from xcore.api.services import ServiceKey

from XBotv2.agentloop.api.contracts import InboxItem
from XBotv2.core.api.domain import Cursor, HistoryRevision, InboxTarget
from XBotv2.core.api.history import HistoryPage, TrajectoryRead
from XBotv2.core.api.messages import ConversationMessage
from XBotv2.core.api.timing import SessionStats
from XBotv2.core.api.tools import ToolOutcome
from XBotv2.core.api.artifacts import ArtifactRef, ArtifactStorePort
from XBotv2.persistence.api.models import ArtifactPayload
from XBotv2.persistence.api.shared_index import ChildMessages
from XBotv2.persistence.api.shared_store import SharedInputReceipt


ToolOutcomeRecorder = Callable[[ToolOutcome], Awaitable[None]]
ToolDispatchObserver = Callable[[str, str], ToolOutcomeRecorder | None]
TOOL_DISPATCH_JOURNAL: ServiceKey[
    Callable[[str, str, ArtifactStorePort, str, str], ToolOutcomeRecorder | None]
] = ServiceKey("tool.dispatch.journal")
FILE_CHANGE_SCOPE: ServiceKey[Callable[[str, str], bool]] = ServiceKey("tool.file_change.scope")


@dataclass(frozen=True, slots=True)
class ToolRecoveryReply:
    message: str
    ok: bool = True


@dataclass(frozen=True, slots=True)
class ToolRecoverySource:
    accepts: Callable[[str, str], bool]
    review: Callable[[str, str, int], Awaitable[ToolRecoveryReply]]


TOOL_RECOVERY: ServiceKey[ToolRecoverySource] = ServiceKey("tool.recovery")


class ExecutionRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    turn_id: str
    input_ids: tuple[str, ...]
    status: Literal["running", "completed", "failed", "cancelled"]
    final_message_id: str | None = None


class InputRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    input_id: str
    status: Literal["pending", "removed", "discarded", "consumed"]
    source: str | None
    event: str | None
    target: InboxTarget


@dataclass(frozen=True, slots=True)
class ArchivedWorkset:
    revision: HistoryRevision
    messages: ChildMessages
    objects: Path


class DeferredHistory(Protocol):
    async def prepare(self, session_id: str, thread_id: str) -> None: ...
    async def summary(self, session_id: str, thread_id: str) -> tuple[int, SessionStats] | None: ...
    def workset(self, session_id: str, thread_id: str) -> ArchivedWorkset | None: ...


class ConversationArchive(Protocol):
    def bind_deferred_history(self, history: DeferredHistory) -> None: ...
    async def prepare_history(self, session_id: str, thread_id: str) -> None: ...
    async def register_child_worksets(self, session_id, workspace, children): ...
    async def install_child_worksets(self, session_id, workspace, children, objects): ...
    async def read_workset(
        self,
        session_id: str,
        thread_id: str,
        objects: Path | None = None,
        *,
        allow_empty: bool = False,
    ) -> dict[str, JsonValue]: ...
    async def install_workset(
        self,
        document: dict[str, JsonValue],
        workspace: Path,
        provider: str | None,
        target_id: str,
        objects: Path | None = None,
        *,
        allow_empty: bool = False,
        effort: str | None = None,
    ) -> str: ...
    async def export_workset(self, session_id: str, thread_id: str, destination: Path) -> None: ...
    async def import_workset(self, source: Path, workspace: Path,
                             provider: str | None = None) -> str: ...
    async def execution_for_turn(self, session_id: str, thread_id: str, turn_id: str) -> ExecutionRecord | None: ...
    async def execution_for_input(self, session_id: str, thread_id: str, input_id: str) -> ExecutionRecord | None: ...
    async def input_for_id(
        self, session_id: str, thread_id: str, input_id: str
    ) -> tuple[InboxItem, InputRecord] | None: ...
    async def latest_input(self, session_id: str, thread_id: str, *, source: str | None = None, event: str | None = None) -> InputRecord | None: ...
    async def latest_execution(self, session_id: str, thread_id: str) -> ExecutionRecord | None: ...
    async def message(self, session_id: str, thread_id: str, message_id: str) -> ConversationMessage: ...
    async def flush(self, session_id: str, thread_id: str) -> tuple[int, int, int]: ...
    async def surface(
        self, session_id: str, thread_id: str
    ) -> tuple[ConversationMessage, ...]: ...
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
    ) -> HistoryPage[ConversationMessage]: ...
    async def display_page(self, session_id: str, thread_id: str, *, cursor: Cursor | None = None, limit: int = 160, before_id: str | None = None, after_id: str | None = None): ...
    async def display_body(self, session_id: str, thread_id: str, message_id: str, *, field: str, offset: int = 0, limit: int = 4096): ...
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
        self, session_id: str, thread_id: str, *, after_seq: int = 0,
        through_seq: int | None = None, record_ids: list[str] | None = None,
    ) -> ArtifactRef: ...
    async def artifact(
        self, session_id: str, thread_id: str, artifact_id: str, *, offset: int = 0, limit: int | None = None
    ) -> ArtifactPayload: ...
    async def export_rollout(
        self, session_id: str, thread_id: str, destination: Path
    ) -> Path: ...
    async def import_rollout(
        self,
        source: Path,
        *,
        workspace_root: Path | None = None,
        artifact_source: Path | None = None,
    ) -> str: ...


ARCHIVE: ServiceKey[ConversationArchive] = ServiceKey("conversation_archive")
SHARED_INPUT_RECEIPTS: ServiceKey[Callable[[str, str, str], SharedInputReceipt | None]] = (
    ServiceKey("shared_input_receipts")
)
