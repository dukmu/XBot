"""Portable conversation packages with streamed records and immutable objects."""

from __future__ import annotations

import hashlib
import os
import shutil
from pathlib import Path
from tempfile import mkstemp
from typing import Literal
from zipfile import ZIP_DEFLATED, ZipFile

from pydantic import BaseModel, ConfigDict, Field

from XBotv2.agentloop.api.rollout import ForkProjected
from XBotv2.agentloop.impl.artifacts import ArtifactRecord, ArtifactStore, CHUNK_BYTES
from XBotv2.core.api.artifacts import ArtifactRef
from XBotv2.core.api.errors import OperationError
from XBotv2.core.api.file_io import publish_new_file, run_file_io, sync_directory
from XBotv2.persistence.api.contracts import PageRequest
from XBotv2.session.api.storage import ThreadFacts

_MANIFEST = "manifest.json"
_MANIFEST_BYTES = 32 * 1024 * 1024
_ROLLOUT = "rollout.jsonl"


class Manifest(BaseModel):
    format: Literal["xbot-python-rollout-v2"] = "xbot-python-rollout-v2"
    thread: ThreadFacts
    through: int = Field(ge=0)
    sequence: int = Field(ge=0)
    artifacts: tuple[ArtifactRef, ...]
    model_config = ConfigDict(extra="forbid")


def _publish(source: Path, destination: Path) -> None:
    with source.open("rb") as stream:
        os.fsync(stream.fileno())
    publish_new_file(source, destination)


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
    archive, session_id: str, thread_id: str, destination: Path
) -> Path:
    thread = archive.sessions.thread_repository(session_id, thread_id)
    facts = await thread.load()
    if facts is None or not await thread.persisted():
        raise FileNotFoundError(f"Unknown thread {session_id}/{thread_id}")
    store = await archive._read_store(session_id, thread_id)
    artifacts = archive._artifacts(session_id, thread_id)
    through, sequence, refs = await run_file_io(store.data.read, _snapshot)
    manifest = Manifest(thread=facts, through=through, sequence=sequence, artifacts=refs)
    manifest_bytes = manifest.model_dump_json().encode()
    if len(manifest_bytes) > _MANIFEST_BYTES:
        raise ValueError("The conversation package manifest is too large")

    destination = Path(destination).expanduser().absolute()
    descriptor, temporary_name = mkstemp(prefix=f".{destination.name}.", dir=destination.parent)
    os.close(descriptor)
    temporary = Path(temporary_name)
    try:
        with ZipFile(temporary, "w", compression=ZIP_DEFLATED, compresslevel=1) as package:
            with package.open(_ROLLOUT, "w", force_zip64=True) as output:
                await run_file_io(store.journal.log.copy_prefix, output, through)
            package.writestr(_MANIFEST, manifest_bytes)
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
    imported_sizes: dict[str, int] = {}
    aliases = []
    for ref in refs:
        suffix = _object_suffix(ref)
        if ref.sha256 in imported_sizes:
            if ref.size != imported_sizes[ref.sha256]:
                raise ValueError(f"Artifact size does not match {ref.id}")
            aliases.append(ref)
            continue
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
        imported_sizes[ref.sha256] = ref.size
    await artifacts.restore_references(aliases)


def _snapshot(tx):
    from XBotv2.agentloop.impl.journal import ThreadJournal

    through, sequence = ThreadJournal.checkpoint(tx)
    return through, sequence, tuple(_refs(tx))


def _refs(tx):
    cursor = None
    while True:
        page = tx.page_records(ArtifactRecord, PageRequest(128, 1024 * 1024, cursor))
        for row in page.rows:
            yield ArtifactRef.model_validate(row)
        if page.next is None:
            return
        cursor = page.next


def _restore_prefix(package, manifest, destination):
    if package.getinfo(_ROLLOUT).file_size != manifest.through:
        raise ValueError("The log length does not match the export manifest")
    if not manifest.through:
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    with package.open(_ROLLOUT) as source, destination.open("x+b") as output:
        shutil.copyfileobj(source, output, length=CHUNK_BYTES)
        output.seek(-1, os.SEEK_END)
        if output.read(1) != b"\n":
            raise ValueError("The imported log ends in an incomplete batch")
        os.fsync(output.fileno())
    for directory in (destination.parent, destination.parent.parent, destination.parent.parent.parent):
        sync_directory(directory)


async def import_package(
    archive, source: Path, workspace: Path | None, provider: str | None
) -> str:
    with ZipFile(source, "r") as package:
        paths = package.namelist()
        if len(paths) != len(set(paths)):
            raise ValueError("The conversation package contains duplicate paths")
        if package.getinfo(_MANIFEST).file_size > _MANIFEST_BYTES:
            raise ValueError("The conversation package manifest is too large")
        manifest = Manifest.model_validate_json(await run_file_io(package.read, _MANIFEST))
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
            await run_file_io(_restore_prefix, package, manifest, store_paths.rollout_file)
            try:
                await store.journal.recover()
            except OperationError as error:
                if error.code not in {"rollout_conflict", "rollout_corrupt", "rollout_missing"}:
                    raise
                raise ValueError(error.message) from error
            if await store.journal.committed_position() != (manifest.through, manifest.sequence):
                raise ValueError("The log sequence does not match the export manifest")
            declared = {ref.id: (ref.sha256, ref.size) for ref in manifest.artifacts}

            def check_refs(tx):
                for ref in _refs(tx):
                    if declared.get(ref.id) != (ref.sha256, ref.size):
                        raise ValueError(f"Record refers to an unavailable artifact: {ref.id}")

            await run_file_io(store.data.read, check_refs)
            if manifest.through:
                await store.executions.interrupt_abandoned()
                await store.journal.commit(ForkProjected())
        return stage.session_id
