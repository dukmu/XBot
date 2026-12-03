"""Transport models owned by this plugin."""
from __future__ import annotations
from typing import Literal
from pydantic import BaseModel, Field, JsonValue
from XBotv2.config.api.contracts import PluginConfigScope
from XBotv2.protocol.api.models import OperationThreadScope, WireModel

OVERLAY_RESOURCE = "config:overlay"


class DocumentKey(WireModel):
    thread: OperationThreadScope = Field(default_factory=OperationThreadScope)
    id: str = ""
    scope: str = ""


class DocumentChange(WireModel):
    key: DocumentKey = Field(default_factory=DocumentKey)
    revision: str = ""
    content: str = ""


class OutlineRequest(WireModel):
    content: str = ""


class ProviderSetupRequest(WireModel):
    content: str
    provider: str
    api_key_env: str | None = None


class OutlineEditRequest(WireModel):
    content: str
    index: int
    value: str


class ListEditRequest(WireModel):
    content: str
    index: int
    operation: Literal["add", "remove", "move_up", "move_down"]
    value: str = ""


class MappingEditRequest(WireModel):
    content: str
    index: int
    operation: Literal["add", "add_sibling", "remove"]
    value: str = ""


class OverlayDocument(BaseModel):
    id: str
    scope: PluginConfigScope
    revision: str
    content: str
    editable: bool = True
    applies_immediately: bool = False
    inherited: bool = False
    source: str | None = None


class ConfigurationProblem(BaseModel):
    code: str
    message: str


class DocumentReply(BaseModel):
    document: OverlayDocument | None = None
    error: ConfigurationProblem | None = None


class PluginConfigPatchRequest(WireModel):
    revision: str = Field(min_length=1)
    config: dict[str, JsonValue] = Field(default_factory=dict)


class PluginConfigsPatchRequest(WireModel):
    revision: str = Field(min_length=1)
    configs: dict[str, dict[str, JsonValue]] = Field(min_length=1)
