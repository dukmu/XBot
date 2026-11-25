"""Offline exchange of the conversation workset shared by both runtimes."""

from __future__ import annotations

import json
import os
import re
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Literal

from pydantic import BaseModel, ConfigDict, JsonValue

from XBotv2.agentloop.impl.exchange import _refs, encoded, io
from XBotv2.agentloop.impl.storage_projection import MESSAGE
from XBotv2.core.api.artifacts import ArtifactRef
from XBotv2.core.api.messages import AssistantMessage, HumanInputMessage, RuntimeNoticeMessage, ToolMessage
from XBotv2.core.api.parts import MediaPart, TextPart
from XBotv2.core.api.tools import ToolCall, ToolFailed, ToolSucceeded
from XBotv2.persistence.api.shared_store import blob_path
from XBotv2.session.api.contracts import new_session_id
from XBotv2.session.api.storage import ThreadFacts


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


def _messages(document: WorksetDocument, *, allow_artifacts: bool = False):
    seen = set()
    pending_calls = set()
    messages = []
    for raw in document.messages:
        raw = _workset_media(raw, "media", "artifact")
        if raw.get("kind") == "assistant":
            parts = raw.get("parts")
            if isinstance(parts, list):
                parts = [
                    {"type": part["kind"], **{k: v for k, v in part.items() if k != "kind"}}
                    if isinstance(part, dict) and part.get("kind") == "tool_call" else part
                    for part in parts
                ]
            raw = {**raw, "parts": parts}
        message = MESSAGE.validate_python(raw)
        if message.id in seen:
            raise ValueError(f"Duplicate workset message: {message.id}")
        seen.add(message.id)
        if not allow_artifacts and _refs(message):
            raise ValueError("Workset exchange requires text history without stored artifacts")
        if isinstance(message, AssistantMessage):
            pending_calls.update(part.id for part in message.parts if isinstance(part, ToolCall))
        if isinstance(message, ToolMessage):
            if message.call.id not in pending_calls:
                raise ValueError(f"Workset has a tool result without a matching call: {message.call.id}")
            pending_calls.remove(message.call.id)
        messages.append(message)
    if pending_calls:
        raise ValueError("Finish or recover outstanding tool calls before exporting the workset")
    return messages


def _serialize(message):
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
        return {**container, "parts": [
            {**{key: value for key, value in part.items() if key != source}, target: part[source]}
            if isinstance(part, dict) and part.get("kind") == "media" and source in part and target not in part else part
            for part in parts
        ]}

    if message.get("kind") != "tool":
        return replace_parts(message)
    outcome = message.get("outcome")
    if isinstance(outcome, dict) and isinstance(outcome.get("output"), dict):
        return {**message, "outcome": {**outcome, "output": replace_parts(outcome["output"])}}
    return message


def _shared_ref(ref: ArtifactRef) -> ArtifactRef:
    prefix = f"{ref.kind.value}/{ref.sha256}.xbot-"
    if ref.id.startswith(prefix) and re.fullmatch(r"[a-f0-9]{64}", ref.id[len(prefix):]):
        return ref
    identity = sha256("\0".join((ref.id, ref.media_type, ref.name)).encode()).hexdigest()
    return ref.model_copy(update={
        "id": prefix + identity,
        "media_type": ref.media_type.partition(";")[0].strip(),
        "name": ref.name or "artifact",
    })


def _replace_refs(message, replacements: dict[ArtifactRef, ArtifactRef]):
    message_refs = _refs(message)

    def part_with_shared_reference(part):
        if isinstance(part, MediaPart):
            return part.model_copy(update={"artifact": replacements[part.artifact]})
        if isinstance(part, TextPart):
            text = part.text
            for ref in message_refs:
                if ref.id != replacements[ref].id:
                    text = text.replace(ref.id, replacements[ref].id)
            return part.model_copy(update={"text": text}) if text != part.text else part
        return part

    def update(value):
        return value.model_copy(update={
            "artifacts": tuple(replacements[ref] for ref in value.artifacts),
            "parts": tuple(part_with_shared_reference(part) for part in value.parts),
        })

    if isinstance(message, (HumanInputMessage, RuntimeNoticeMessage)):
        return update(message)
    if isinstance(message, ToolMessage) and isinstance(message.outcome, (ToolSucceeded, ToolFailed)):
        return message.model_copy(update={"outcome": message.outcome.model_copy(update={
            "output": update(message.outcome.output),
        })})
    return message


async def _publish_blobs(archive, session_id, thread_id, messages, objects):
    artifacts = archive.backend.artifacts(session_id, thread_id)
    replacements = {}
    for message in messages:
        for ref in _refs(message):
            if ref in replacements:
                continue
            target = blob_path(objects, ref.sha256)
            if target.is_symlink():
                raise ValueError("Shared artifact paths must be regular files")
            if not target.is_file() or target.stat().st_size != ref.size:
                await artifacts.export_file(ref, target)
            replacements[ref] = _shared_ref(ref)
    return [_replace_refs(message, replacements) if _refs(message) else message for message in messages]


def _write_workset(destination: Path, document: WorksetDocument) -> None:
    staged = None
    try:
        with NamedTemporaryFile(dir=destination.parent, prefix=f".{destination.name}.", delete=False) as output:
            staged = Path(output.name)
            output.write(encoded(document.model_dump(mode="json")))
            output.flush()
            os.fsync(output.fileno())
        os.link(staged, destination)
        descriptor = os.open(destination.parent, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)


async def read_workset(
    archive,
    session_id: str,
    thread_id: str,
    objects: Path | None = None,
    *,
    allow_empty: bool = False,
) -> WorksetDocument:
    store = archive._store(session_id, thread_id)
    facts = await store.thread_repository.load()
    if facts is None:
        raise ValueError("Unknown session thread")
    messages = await store.history.load_surface()
    if not messages and not allow_empty:
        raise ValueError("The selected thread has no conversation to export")
    if objects is not None:
        messages = await _publish_blobs(archive, session_id, thread_id, messages, objects)
    route = next((message.exchange.observation.selection.route for message in reversed(messages)
                  if isinstance(message, AssistantMessage) and message.exchange.observation.selection), None)
    provider = facts.provider_override or (route.provider if route else "")
    model = facts.model_override or (route.model if route and route.provider == provider else "")
    document = WorksetDocument(
        format="xbot.session-workset",
        version=1,
        source_session=session_id,
        source_thread=thread_id,
        title=facts.title,
        provider=provider,
        model=model,
        messages=[_serialize(message) for message in messages],
    )
    _messages(document, allow_artifacts=objects is not None)
    return document


async def export_workset(archive, session_id: str, thread_id: str, destination: Path) -> None:
    document = await read_workset(archive, session_id, thread_id)
    await io(_write_workset, destination.expanduser().resolve(), document)


async def import_workset(archive, source: Path, workspace: Path, provider: str | None) -> str:
    document = WorksetDocument.model_validate(json.loads(await io(source.read_bytes)))
    return await install_workset(archive, document, workspace, provider)


async def read_transfer_workset(source: Path) -> WorksetDocument:
    document = WorksetDocument.model_validate(json.loads(await io(source.read_bytes)))
    if not _messages(document):
        raise ValueError("The workset has no conversation to import")
    return document


async def install_workset(
    archive,
    document: WorksetDocument,
    workspace: Path,
    provider: str | None,
    target_id: str | None = None,
    objects: Path | None = None,
    *,
    allow_empty: bool = False,
) -> str:
    messages = _messages(document, allow_artifacts=objects is not None)
    if not messages and not allow_empty:
        raise ValueError("The workset has no conversation to import")
    workspace = workspace.expanduser().resolve()
    if not workspace.is_dir():
        raise ValueError("Import requires an existing workspace")
    target_id = target_id or new_session_id()
    thread_id = "main"
    async with archive.backend.prepare_session(target_id) as prepared:
        store = archive._store(target_id, thread_id)
        await store.thread_repository.remember(ThreadFacts(
            workspace_root=str(workspace), title=document.title,
            provider_override=provider or document.provider or None,
            model_override=(document.model or None) if not provider or provider == document.provider else None,
        ))
        await store.thread_repository.ensure()
        if objects is not None:
            artifacts = archive.backend.artifacts(target_id, thread_id)
            references = {ref for message in messages for ref in _refs(message)}
            for ref in references:
                await artifacts.import_file(blob_path(objects, ref.sha256), ref)
        for message in messages:
            await store.history.append((message,))
            if isinstance(message, HumanInputMessage) and not message.steering:
                await store.history.begin_turn(message.id)
        await prepared.publish()
    return target_id
