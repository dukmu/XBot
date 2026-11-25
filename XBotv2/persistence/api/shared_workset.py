"""Wire representation of a workset in an archive or shared journal."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, JsonValue, TypeAdapter

from XBotv2.core.api.messages import AssistantMessage, ConversationMessage


_MESSAGE = TypeAdapter(ConversationMessage)


class WorksetDocument(BaseModel):
    model_config = ConfigDict(extra="forbid")
    format: Literal["xbot.session-workset"]
    version: Literal[1]
    source_session: str
    source_thread: str
    title: str
    provider: str
    model: str
    messages: list[dict[str, JsonValue]]


def decode_workset_message(raw: dict) -> ConversationMessage:
    raw = _workset_media(raw, "media", "artifact")
    if raw.get("kind") == "assistant":
        parts = raw.get("parts")
        if isinstance(parts, list):
            parts = [
                {"type": part["kind"], **{k: v for k, v in part.items() if k != "kind"}}
                if isinstance(part, dict) and part.get("kind") == "tool_call"
                else part
                for part in parts
            ]
        raw = {**raw, "parts": parts}
    elif raw.get("kind") == "tool":
        outcome = raw.get("outcome")
        if isinstance(outcome, dict) and isinstance(error := outcome.get("error"), dict):
            if "details" in error and error["details"] is None:
                # Native C++ leaves unprovided error details null in version 1 worksets.
                raw = {**raw, "outcome": {**outcome, "error": {**error, "details": {}}}}
    return _MESSAGE.validate_python(raw)


def encode_workset_message(message: ConversationMessage) -> dict:
    raw = message.model_dump(mode="json", exclude_none=True)
    if isinstance(message, AssistantMessage):
        for part in raw["parts"]:
            if part.get("type") == "tool_call":
                part["kind"] = part.pop("type")
    return _workset_media(raw, "artifact", "media")


def _workset_media(message: dict, source: str, target: str) -> dict:
    def replace_parts(container):
        parts = container.get("parts")
        if not isinstance(parts, list):
            return container
        return {
            **container,
            "parts": [
                {
                    **{key: value for key, value in part.items() if key != source},
                    target: part[source],
                }
                if isinstance(part, dict)
                and part.get("kind") == "media"
                and source in part
                and target not in part
                else part
                for part in parts
            ],
        }

    if message.get("kind") != "tool":
        return replace_parts(message)
    outcome = message.get("outcome")
    if isinstance(outcome, dict) and isinstance(outcome.get("output"), dict):
        return {**message, "outcome": {**outcome, "output": replace_parts(outcome["output"])}}
    return message
