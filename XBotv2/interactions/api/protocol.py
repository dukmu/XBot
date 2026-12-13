"""HTTP request and response models for live client interactions."""

from typing import Literal

from pydantic import Field, JsonValue

from XBotv2.protocol.api.models import WireModel


class UserInputResponseRequest(WireModel):
    request_id: str = Field(min_length=1)
    answer: JsonValue = None
    skip: bool = False


class InteractionResponse(WireModel):
    request_id: str = Field(min_length=1)
    recorded: Literal[True] = True
    pending_interactions: list[str] = Field(default_factory=list)


class PendingThreadInteraction(WireModel):
    thread_id: str
    request: dict[str, JsonValue]


class PendingSessionInteractions(WireModel):
    items: tuple[PendingThreadInteraction, ...] = ()


__all__ = [
    "InteractionResponse",
    "PendingSessionInteractions",
    "PendingThreadInteraction",
    "UserInputResponseRequest",
]
