"""Agent loop transport values shared by server and client."""

from pydantic import Field, JsonValue
from XBotv2.protocol.api.models import OperationThreadScope, WireModel


class ToolInfo(WireModel):
    name: str = Field(min_length=1)
    registered_name: str = Field(min_length=1)
    namespace: str = Field(min_length=1)
    description: str
    parameters: dict[str, JsonValue]
    timeout_seconds: float | None = Field(default=None, gt=0)


class ToolListResponse(WireModel):
    tools: list[ToolInfo] = Field(default_factory=list)


class RecoveryDraftSummary(WireModel):
    message_id: str
    preview: str


class RecoveryDraftList(WireModel):
    items: tuple[RecoveryDraftSummary, ...] = ()


class ImportedConversation(WireModel):
    session_id: str


class ReadRecoveryDraft(WireModel):
    scope: OperationThreadScope
    message_id: str


class RecoveryDraft(WireModel):
    message_id: str
    content: str | None = None
