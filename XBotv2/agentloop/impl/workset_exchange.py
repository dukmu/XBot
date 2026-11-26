"""Offline exchange of the conversation workset shared by both runtimes."""

from __future__ import annotations

import asyncio
import json
import os
import re
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from XBotv2.agentloop.impl.exchange import encoded, io
from XBotv2.core.api.artifacts import ArtifactRef
from XBotv2.core.api.errors import OperationError
from XBotv2.core.api.history import (
    HistoryCursorInvalid,
    HistoryPage,
    decode_history_cursor,
    encode_history_cursor,
)
from XBotv2.core.api.messages import (
    AssistantMessage,
    HumanInputMessage,
    RuntimeNoticeMessage,
    ToolMessage,
    message_artifacts,
)
from XBotv2.core.api.parts import MediaPart, TextPart
from XBotv2.core.api.tools import ToolCall, ToolFailed, ToolSucceeded
from XBotv2.persistence.api.shared_store import blob_path, publish_artifact
from XBotv2.persistence.api.shared_workset import (
    WorksetDocument,
    decode_workset_message,
    encode_workset_message,
)
from XBotv2.session.api.contracts import new_session_id
from XBotv2.session.api.storage import ThreadFacts


def workset_position(workset, message_id):
    for index in range(len(workset.messages) - 1, -1, -1):
        if workset.messages[index].get("id") == message_id:
            return index
    return None


def workset_page(workset, limit, cursor, before_id, after_id):
    if limit < 1 or limit > 500:
        raise ValueError("History page limit must be between 1 and 500")
    if sum(value is not None for value in (cursor, before_id, after_id)) > 1:
        raise HistoryCursorInvalid("Pass only one history cursor or record anchor")
    count = len(workset.messages)
    boundary = count + 1
    # Use one-based exclusive anchors; a negative cursor pages toward the tail.
    if cursor is not None:
        boundary = decode_history_cursor(cursor, workset.revision)
    elif before_id is not None or after_id is not None:
        position = workset_position(workset, before_id if before_id is not None else after_id)
        if position is None:
            raise HistoryCursorInvalid("History anchor is not in the transcript")
        boundary = -(position + 1) if after_id is not None else position + 1
    if not 1 <= abs(boundary) <= count + 1:
        raise HistoryCursorInvalid("Invalid history cursor range")
    if boundary < 0:
        start = -boundary
        end = min(count, start + limit)
    else:
        end = boundary - 1
        start = max(0, end - limit)
    return HistoryPage(
        tuple(range(start, end)),
        encode_history_cursor(workset.revision, start + 1) if 0 < start < end else None,
        encode_history_cursor(workset.revision, -end) if start < end < count else None,
    )


def workset_tool_args(workset, position, call_id):
    for index in range(position - 1, -1, -1):
        raw = workset.messages[index]
        if raw.get("kind") == "assistant":
            for part in raw["parts"]:
                if isinstance(part, dict) and part.get("id") == call_id:
                    if part.get("kind", part.get("type")) == "tool_call":
                        return part.get("args", {})
    raise OperationError("tool_call_not_found", f"No assistant call for {call_id}")


async def workset_artifact(workset, artifact_id):
    for index, raw in enumerate(reversed(workset.messages), start=1):
        if raw.get("kind") in {"human_input", "runtime_notice", "tool"}:
            for ref in message_artifacts(decode_workset_message(raw)):
                if ref.id == artifact_id:
                    return ref
        if index % 256 == 0:
            await asyncio.sleep(0)
    return None


def _iter_messages(document: WorksetDocument, *, allow_artifacts: bool):
    seen = set()
    pending_calls = set()
    for raw in document.messages:
        message = decode_workset_message(raw)
        if message.id in seen:
            raise ValueError(f"Duplicate workset message: {message.id}")
        seen.add(message.id)
        if not allow_artifacts and message_artifacts(message):
            raise ValueError("Workset exchange requires text history without stored artifacts")
        if isinstance(message, AssistantMessage):
            pending_calls.update(part.id for part in message.parts if isinstance(part, ToolCall))
        if isinstance(message, ToolMessage):
            if message.call.id not in pending_calls:
                raise ValueError(f"Workset has a tool result without a matching call: {message.call.id}")
            pending_calls.remove(message.call.id)
        yield message
    if pending_calls:
        raise ValueError("Finish or recover outstanding tool calls before exporting the workset")


def _messages(document: WorksetDocument, *, allow_artifacts: bool = False):
    return list(_iter_messages(document, allow_artifacts=allow_artifacts))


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
    message_refs = message_artifacts(message)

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
        for ref in message_artifacts(message):
            if ref in replacements:
                continue
            await publish_artifact(objects, ref, artifacts)
            replacements[ref] = _shared_ref(ref)
    return [
        _replace_refs(message, replacements) if message_artifacts(message) else message
        for message in messages
    ]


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
        messages=[encode_workset_message(message) for message in messages],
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
    effort: str | None = None,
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
        await _install_thread(
            archive,
            target_id,
            thread_id,
            messages,
            objects,
            ThreadFacts(
                workspace_root=str(workspace),
                title=document.title,
                provider_override=provider or document.provider or None,
                model_override=(document.model or None)
                if not provider or provider == document.provider
                else None,
                effort_override=effort,
            ),
        )
        await prepared.publish()
    return target_id


async def install_child_worksets(archive, session_id, workspace, children, objects):
    async with archive.backend.use(session_id):
        for parent, agent, raw in children:
            document = WorksetDocument.model_validate(raw)
            messages = []
            for message in _iter_messages(document, allow_artifacts=objects is not None):
                messages.append(message)
                if len(messages) % 256 == 0:
                    await asyncio.sleep(0)
            await _install_thread(
                archive,
                session_id,
                document.source_thread,
                messages,
                objects,
                _child_facts(workspace, parent, agent, raw),
            )


def _child_facts(workspace, parent, agent, raw):
    return ThreadFacts(
        parent_thread_id=parent,
        agent_ref=agent,
        workspace_root=str(workspace),
        provider_override=raw["provider"] or None,
        model_override=raw["model"] or None,
        title=raw["title"],
    )


async def register_child_worksets(archive, session_id, workspace, children):
    async with archive.backend.use(session_id):
        for parent, agent, raw in children:
            await _register_thread(
                archive,
                session_id,
                raw["source_thread"],
                _child_facts(workspace, parent, agent, raw),
            )


async def _register_thread(archive, session_id, thread_id, facts):
    store = archive._store(session_id, thread_id, staged=True)
    await store.thread_repository.remember(facts)
    await store.thread_repository.ensure()
    return store


async def _install_thread(archive, session_id, thread_id, messages, objects, facts):
    store = await _register_thread(archive, session_id, thread_id, facts)
    if objects is not None:
        artifacts = archive.backend.artifacts(session_id, thread_id)
        references = {ref for message in messages for ref in message_artifacts(message)}
        for ref in references:
            await artifacts.import_file(blob_path(objects, ref.sha256), ref)
    await store.history.install_workset(messages)
