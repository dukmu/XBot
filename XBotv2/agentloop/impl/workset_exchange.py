"""Offline exchange of the conversation workset shared by both runtimes."""

from __future__ import annotations

import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Literal

from pydantic import BaseModel, ConfigDict, JsonValue

from XBotv2.agentloop.impl.exchange import _refs, encoded, io
from XBotv2.agentloop.impl.storage_projection import MESSAGE
from XBotv2.core.api.messages import AssistantMessage, HumanInputMessage, ToolMessage
from XBotv2.core.api.tools import ToolCall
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


def _messages(document: WorksetDocument):
    seen = set()
    pending_calls = set()
    messages = []
    for raw in document.messages:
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
        if _refs(message):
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
    return raw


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


async def read_workset(archive, session_id: str, thread_id: str) -> WorksetDocument:
    store = archive._store(session_id, thread_id)
    facts = await store.thread_repository.load()
    if facts is None:
        raise ValueError("Unknown session thread")
    messages = await store.history.load_surface()
    if not messages:
        raise ValueError("The selected thread has no conversation to export")
    route = next((message.exchange.observation.selection.route for message in reversed(messages)
                  if isinstance(message, AssistantMessage) and message.exchange.observation.selection), None)
    document = WorksetDocument(
        format="xbot.session-workset", version=1, source_session=session_id, source_thread=thread_id,
        title=facts.title, provider=facts.provider_override or (route.provider if route else ""),
        model=facts.model_override or (route.model if route else ""),
        messages=[_serialize(message) for message in messages],
    )
    _messages(document)
    return document


async def export_workset(archive, session_id: str, thread_id: str, destination: Path) -> None:
    document = await read_workset(archive, session_id, thread_id)
    await io(_write_workset, destination.expanduser().resolve(), document)


async def import_workset(archive, source: Path, workspace: Path, provider: str | None) -> str:
    document = WorksetDocument.model_validate(json.loads(await io(source.read_bytes)))
    return await install_workset(archive, document, workspace, provider)


async def install_workset(archive, document: WorksetDocument, workspace: Path,
                          provider: str | None, target_id: str | None = None) -> str:
    messages = _messages(document)
    if not messages:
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
        for message in messages:
            await store.history.append((message,))
            if isinstance(message, HumanInputMessage) and not message.steering:
                await store.history.begin_turn(message.id)
        await prepared.publish()
    return target_id
