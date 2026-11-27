"""Portable conversation packages with streamed records and immutable objects."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from tempfile import mkstemp
from typing import Literal
from zipfile import ZIP_DEFLATED, ZipFile

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from XBotv2.agentloop.impl.artifacts import ArtifactStore, CHUNK_BYTES
from XBotv2.core.api.artifacts import ArtifactRef
from XBotv2.core.api.history import MessageAppended, SurfaceReplaced, DurableEventRecorded
from XBotv2.core.api.messages import ConversationMessage, message_artifacts
from XBotv2.core.api.file_io import run_file_io
from XBotv2.session.api.storage import ThreadFacts

_MANIFEST = "manifest.json"
_RECORDS = "records.jsonl"
_MAX_RECORD_BYTES = 32 * 1024 * 1024
_MESSAGE = TypeAdapter(ConversationMessage)
_TRAJECTORY = TypeAdapter(MessageAppended | SurfaceReplaced | DurableEventRecorded)


class Manifest(BaseModel):
    format: Literal["xbot-python-conversation-v1"] = "xbot-python-conversation-v1"
    kind: Literal["workset", "trajectory"]
    thread: ThreadFacts
    turns: int = Field(ge=0)
    artifacts: tuple[ArtifactRef, ...]
    model_config = ConfigDict(extra="forbid")


def _publish(source: Path, destination: Path) -> None:
    with source.open("rb") as stream:
        os.fsync(stream.fileno())
    os.link(source, destination)
    fd = os.open(destination.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _object_key(ref: ArtifactRef) -> str:
    return f"objects/{ref.sha256}"


def _object_suffix(ref: ArtifactRef) -> str:
    prefix = f"{ref.kind.value}/{ref.sha256}"
    if (
        len(ref.sha256) != 64
        or any(ch not in "0123456789abcdef" for ch in ref.sha256)
        or not ref.id.startswith(prefix)
    ):
        raise ValueError(f"Invalid artifact reference: {ref.id}")
    suffix = ref.id[len(prefix) :]
    if suffix and (
        not suffix.startswith(".")
        or any(
            ch not in ".-_abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
            for ch in suffix
        )
    ):
        raise ValueError(f"Invalid artifact extension: {ref.id}")
    return suffix


async def export_package(
    archive, session_id: str, thread_id: str, destination: Path, *, trajectory: bool
) -> Path:
    facts = await archive.sessions.thread_repository(session_id, thread_id).load()
    if (
        facts is None
        or not await archive.sessions.thread_repository(session_id, thread_id).persisted()
    ):
        raise FileNotFoundError(f"Unknown thread {session_id}/{thread_id}")
    history = archive._store(session_id, thread_id).history
    artifacts = archive._artifacts(session_id, thread_id)
    destination = Path(destination).expanduser().absolute()
    descriptor, temporary_name = mkstemp(prefix=f".{destination.name}.", dir=destination.parent)
    os.close(descriptor)
    temporary = Path(temporary_name)
    try:
        with ZipFile(temporary, "w", compression=ZIP_DEFLATED, compresslevel=1) as package:
            with package.open(_RECORDS, "w", force_zip64=True) as records:
                turns, refs = await history.export_snapshot(records, trajectory=trajectory)
            manifest = Manifest(
                kind="trajectory" if trajectory else "workset",
                thread=facts,
                turns=turns,
                artifacts=refs,
            )
            package.writestr(_MANIFEST, manifest.model_dump_json())
            sent = set()
            for ref in refs:
                _object_suffix(ref)
                if ref.sha256 in sent:
                    continue
                digest, length = hashlib.sha256(), 0
                with package.open(_object_key(ref), "w", force_zip64=True) as output:
                    async for chunk in artifacts.read_chunks(ref):
                        digest.update(chunk)
                        length += len(chunk)
                        await run_file_io(output.write, chunk)
                if digest.hexdigest() != ref.sha256 or length != ref.size:
                    raise ValueError(f"Artifact content does not match {ref.id}")
                sent.add(ref.sha256)
        await run_file_io(_publish, temporary, destination)
        return destination
    finally:
        await run_file_io(temporary.unlink, True)


async def _import_objects(
    package: ZipFile, refs: tuple[ArtifactRef, ...], artifacts: ArtifactStore
):
    for ref in refs:
        suffix = _object_suffix(ref)
        location = _object_key(ref)
        if package.getinfo(location).file_size != ref.size:
            raise ValueError(f"Artifact size does not match {ref.id}")

        async def chunks():
            with package.open(location, "r") as stream:
                while chunk := await run_file_io(stream.read, CHUNK_BYTES):
                    yield chunk

        async with artifacts.prepare_stream(
            ref.kind, chunks(), media_type=ref.media_type, name=ref.name, suffix=suffix
        ) as imported:
            if (imported.id, imported.size, imported.sha256) != (ref.id, ref.size, ref.sha256):
                raise ValueError(f"Artifact content does not match {ref.id}")


async def _import_records(package: ZipFile, manifest: Manifest, history) -> None:
    refs = {ref.id: (ref.sha256, ref.size) for ref in manifest.artifacts}
    records = []
    pending_bytes = 0
    trajectory = manifest.kind == "trajectory"

    def checked(message):
        for ref in message_artifacts(message):
            if refs.get(ref.id) != (ref.sha256, ref.size):
                raise ValueError(f"Record refers to an unavailable artifact: {ref.id}")
        return message

    async def flush():
        nonlocal pending_bytes
        if records:
            await history.append(tuple(records))
            records.clear()
            pending_bytes = 0

    with package.open(_RECORDS, "r") as stream:
        position = 0
        while line := await run_file_io(stream.readline, _MAX_RECORD_BYTES + 1):
            position += 1
            if len(line) > _MAX_RECORD_BYTES or not line.endswith(b"\n"):
                raise ValueError(f"Invalid conversation record at line {position}")
            if pending_bytes + len(line) > _MAX_RECORD_BYTES:
                await flush()
            if not trajectory:
                records.append(checked(_MESSAGE.validate_json(line)))
                pending_bytes += len(line)
            else:
                entry = _TRAJECTORY.validate_json(line)
                if entry.position != position:
                    raise ValueError(f"Invalid trajectory position at line {position}")
                if isinstance(entry, MessageAppended):
                    records.append(checked(entry.message))
                    pending_bytes += len(line)
                else:
                    await flush()
                    if isinstance(entry, SurfaceReplaced):
                        await history.replace_surface(
                            entry.source_ids,
                            tuple(checked(message) for message in entry.replacements),
                            operation=entry.operation,
                            preserve_transcript=entry.transcript_policy == "preserve",
                        )
                    else:
                        await history.record(entry.event, timestamp=entry.timestamp)
            if len(records) == 64:
                await flush()
        await flush()
    await history.restore_turns(manifest.turns)


async def import_package(
    archive, source: Path, workspace: Path | None, provider: str | None, *, trajectory: bool
) -> str:
    with ZipFile(source, "r") as package:
        paths = package.namelist()
        if len(paths) != len(set(paths)):
            raise ValueError("The conversation package contains duplicate paths")
        if package.getinfo(_MANIFEST).file_size > _MAX_RECORD_BYTES:
            raise ValueError("The conversation package manifest is too large")
        manifest = Manifest.model_validate_json(await run_file_io(package.read, _MANIFEST))
        expected = "trajectory" if trajectory else "workset"
        if manifest.kind != expected:
            raise ValueError(f"Expected a {expected} package")
        if len({ref.id for ref in manifest.artifacts}) != len(manifest.artifacts):
            raise ValueError("The package has duplicate artifact references")
        updates = {"parent_thread_id": ""}
        if workspace is not None:
            updates["workspace_root"] = str(workspace)
        if provider is not None:
            updates.update(provider_override=provider, model_override=None, effort_override=None)
        facts = manifest.thread.model_copy(update=updates)
        async with archive.sessions.stage_import(facts) as stage:
            thread = archive.sessions.thread_repository(stage.session_id, stage.thread_id)
            store = archive._store(stage.session_id, stage.thread_id, lease=stage.lease)
            store_paths = archive.paths.session(stage.session_id).thread(stage.thread_id)
            artifacts = ArtifactStore(store_paths, store.data, thread)
            await _import_objects(package, manifest.artifacts, artifacts)
            await _import_records(package, manifest, store.history)
        return stage.session_id
