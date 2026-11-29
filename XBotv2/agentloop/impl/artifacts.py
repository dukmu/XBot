"""Thread-owned artifact references and immutable session objects."""

from __future__ import annotations

import asyncio
import errno
from collections.abc import AsyncIterable, Iterable, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from functools import partial
from hashlib import file_digest, sha256
from pathlib import Path
from tempfile import mkstemp
import os

from XBotv2.core.api.artifacts import ArtifactKind, ArtifactPayload, ArtifactRef
from XBotv2.core.api.paths import ThreadPaths
from XBotv2.core.api.file_io import copy_file_contents, publish_new_file, run_file_io, sync_directory, try_hardlink
from XBotv2.persistence.api.contracts import (
    Field,
    Model,
    PageRequest,
    ReadTx,
    ScopedStore,
    ValueType,
    WriteTx,
)
from XBotv2.persistence.api.copy import select_records
from XBotv2.session.api.storage import ThreadRepository

CHUNK_BYTES = 256 * 1024
ARTIFACT_REFS = Model(
    "artifact_refs",
    "thread",
    (Field("id", ValueType.TEXT), Field("body", ValueType.BYTES)),
    ("id",),
)


def artifact_ref(tx: ReadTx, identity: str) -> ArtifactRef | None:
    row = tx.get(ARTIFACT_REFS, (identity,))
    return ArtifactRef.model_validate_json(row["body"]) if row is not None else None


def remember_artifact(tx: WriteTx, ref: ArtifactRef) -> None:
    if tx.get(ARTIFACT_REFS, (ref.id,)) is None:
        tx.insert(ARTIFACT_REFS, {"id": ref.id, "body": ref.model_dump_json().encode()})


def _artifact_id(value: str | ArtifactRef) -> str:
    return value.id if isinstance(value, ArtifactRef) else value


def _check_read_range(offset: int, limit: int | None) -> None:
    if offset < 0 or (limit is not None and limit < 0):
        raise ValueError("Artifact offset and limit must be non-negative.")


def _available(path: Path) -> bool:
    return path.is_file() and not path.is_symlink()


def _open_regular(path: Path):
    return os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb")


async def _file_chunks(path: Path, *, offset=0, limit=None, chunk_size=CHUNK_BYTES):
    with await run_file_io(_open_regular, path) as stream:
        if offset:
            await run_file_io(stream.seek, offset)
        remaining = limit
        while remaining is None or remaining > 0:
            size = chunk_size if remaining is None else min(remaining, chunk_size)
            chunk = await run_file_io(stream.read, size)
            if not chunk:
                return
            if remaining is not None:
                remaining -= len(chunk)
            yield chunk


def _make_directory(path: Path) -> None:
    absent = []
    while not path.exists():
        absent.append(path)
        path = path.parent
    for directory in reversed(absent):
        directory.mkdir(exist_ok=True)
        sync_directory(directory.parent)


def _publish(source: Path, target: Path, *, preserve_source: bool = False) -> bool:
    """Publish under the session writer or the live object publication lock."""
    if target.exists() or target.is_symlink():
        if (
            target.is_symlink()
            or not target.is_file()
            or target.stat().st_size != source.stat().st_size
        ):
            raise ValueError("Existing artifact object is invalid")
        return False
    _make_directory(target.parent)
    if preserve_source:
        if not try_hardlink(source, target):
            _copy_into_place(source, target)
    else:
        try:
            os.replace(source, target)
        except OSError as exc:
            if exc.errno != errno.EXDEV:
                raise
            _copy_into_place(source, target)
    try:
        sync_directory(target.parent)
    except OSError:
        target.unlink(missing_ok=True)
        raise
    return True


def _copy_into_place(source: Path, target: Path) -> None:
    descriptor, name = mkstemp(dir=target.parent, prefix=".object-")
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as output:
            copy_file_contents(source, output)
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def _make_spool(directory: Path) -> Path:
    _make_directory(directory)
    descriptor, path = mkstemp(dir=directory, prefix="object-")
    os.close(descriptor)
    return Path(path)


def _seal_spool(path: Path) -> tuple[str, int]:
    with _open_regular(path) as stream:
        digest = file_digest(stream, "sha256")
        os.fsync(stream.fileno())
        return digest.hexdigest(), os.fstat(stream.fileno()).st_size


async def copy_objects(source: ScopedStore, origin: ThreadPaths, destination: ThreadPaths) -> None:
    query = select_records(ARTIFACT_REFS)
    cursor = None
    while True:
        page = await run_file_io(
            source.read, lambda tx: tx.page(query, {}, PageRequest(128, 1024 * 1024, cursor))
        )
        for row in page.rows:
            identity = row["id"]
            source_path = origin.artifact_file(identity)
            if source_path.is_symlink():
                raise ValueError("Cannot copy an artifact backed by a symlink")
            target_path = destination.artifact_file(identity)
            await run_file_io(partial(_publish, preserve_source=True), source_path, target_path)
        if page.next is None:
            return
        cursor = page.next


@dataclass
class _Publication:
    keep: bool
    users: int = 0


class ArtifactObjects:
    """Track concurrent publications of the same immutable session object."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._active: dict[Path, _Publication] = {}

    @asynccontextmanager
    async def publish(self, source: Path, target: Path):
        async with self._lock:
            publication = self._active.get(target)
            if publication is None:
                created = False

                def publish_spool():
                    nonlocal created
                    created = _publish(source, target)

                try:
                    await run_file_io(publish_spool)
                except asyncio.CancelledError:
                    if created:
                        await run_file_io(target.unlink, True)
                    raise
                publication = _Publication(keep=not created)
                self._active[target] = publication
            publication.users += 1
        try:
            yield publication
        finally:
            async with self._lock:
                publication.users -= 1
                if not publication.users:
                    self._active.pop(target)
                    if not publication.keep:
                        await run_file_io(target.unlink, True)


class ArtifactStore:
    def __init__(
        self,
        paths: ThreadPaths,
        data: ScopedStore,
        thread: ThreadRepository,
        objects: ArtifactObjects | None = None,
    ) -> None:
        self._paths = paths
        self._data = data
        self._thread = thread
        self._objects = objects if objects is not None else ArtifactObjects()
        self._spool_dir = paths.session.root / ".spool"

    async def reference(self, identity: str) -> ArtifactRef:
        self._paths.artifact_file(identity)
        ref = await self._find(identity)
        if ref is None:
            raise FileNotFoundError(identity)
        return ref

    async def _find(self, identity: str) -> ArtifactRef | None:
        return await run_file_io(self._data.read, lambda tx: artifact_ref(tx, identity))

    def model_path(self, artifact: ArtifactRef | str) -> str:
        return str(self._paths.artifact_file(_artifact_id(artifact)).absolute())

    def managed_roots(self) -> tuple[str, ...]:
        return (str(self._paths.artifacts_dir),)

    def _managed_identity(self, value: str) -> str | None:
        if value.startswith("artifact:"):
            return value.removeprefix("artifact:")
        return None

    def resolve_model_path(self, value: str) -> str:
        identity = self._managed_identity(value)
        return self.model_path(identity) if identity is not None else value

    async def reference_path(self, value: str) -> ArtifactRef | None:
        identity = self._managed_identity(value)
        return await self.reference(identity) if identity is not None else None

    @asynccontextmanager
    async def resolve_path(self, path: str):
        identity = self._managed_identity(path)
        if identity is None:
            yield path
        else:
            async with self.pin(identity) as resolved:
                yield resolved

    @asynccontextmanager
    async def pin(self, artifact: ArtifactRef | str):
        ref = await self.reference(_artifact_id(artifact))
        yield self.model_path(ref)

    async def expose(self, artifact: ArtifactRef | str, resources: AsyncExitStack) -> str:
        return await resources.enter_async_context(self.pin(artifact))

    @asynccontextmanager
    async def pin_many(self, identities: Iterable[str]):
        def validate(tx):
            for identity in identities:
                self._paths.artifact_file(identity)
                if artifact_ref(tx, identity) is None:
                    raise FileNotFoundError(identity)

        await run_file_io(self._data.read, validate)
        yield

    @asynccontextmanager
    async def spool_file(self):
        path = None

        def create():
            nonlocal path
            path = _make_spool(self._spool_dir)

        try:
            await run_file_io(create)
            yield path
        finally:
            if path is not None:
                await run_file_io(path.unlink, True)

    async def put(self, kind: ArtifactKind, payload: bytes, **metadata) -> ArtifactRef:
        async def chunks():
            for start in range(0, len(payload), CHUNK_BYTES):
                yield payload[start : start + CHUNK_BYTES]

        return await self.put_stream(kind, chunks(), **metadata)

    async def put_stream(
        self, kind: ArtifactKind, chunks: AsyncIterable[bytes], **metadata
    ) -> ArtifactRef:
        async with self.prepare_stream(kind, chunks, **metadata) as ref:
            return ref

    @asynccontextmanager
    async def prepare_stream(
        self,
        kind: ArtifactKind,
        chunks: AsyncIterable[bytes],
        **metadata,
    ):
        async with self.spool_file() as temporary:
            digest, size = await self._spool(temporary, chunks)
            async with self._prepare_object(temporary, kind, digest, size, **metadata) as ref:
                yield ref

    @asynccontextmanager
    async def _prepare_object(
        self, source: Path, kind: ArtifactKind, digest: str, size: int,
        *,
        media_type: str = "application/octet-stream",
        name: str = "",
        suffix: str = "",
    ):
        ref = ArtifactRef(
            id=f"{kind.value}/{digest}{suffix}", kind=kind, size=size, sha256=digest,
            media_type=media_type, name=name,
        )
        async with self._commit_object(source, self._object_target(ref), ref) as canonical:
            yield canonical

    def _object_target(self, ref: ArtifactRef) -> Path:
        if ref.name and (Path(ref.name).name != ref.name or ref.name in {".", ".."}):
            raise ValueError("Artifact name must be a file name.")
        target = self._paths.artifact_file(ref.id)
        if target.name != ref.sha256:
            raise ValueError("Invalid artifact suffix.")
        return target

    @asynccontextmanager
    async def _commit_object(self, path: Path, target: Path, ref: ArtifactRef):
        async with self._objects.publish(path, target) as publication:
            try:
                previous = await self._find(ref.id)
                yield previous or ref
                if previous is None:
                    await self._save(ref)
            except BaseException:
                if not publication.keep:
                    try:
                        publication.keep = await self._find(ref.id) is not None
                    except BaseException:
                        # An uncertain commit must keep its immutable object.
                        publication.keep = True
                raise
            else:
                publication.keep = True

    async def _spool(self, path: Path, chunks: AsyncIterable[bytes]) -> tuple[str, int]:
        digest = sha256()
        size = 0
        with path.open("wb") as output:
            async for chunk in chunks:
                if not isinstance(chunk, bytes):
                    raise TypeError("Artifact chunks must be bytes.")
                for offset in range(0, len(chunk), CHUNK_BYTES):
                    piece = chunk[offset : offset + CHUNK_BYTES]
                    await run_file_io(output.write, piece)
                    digest.update(piece)
                    size += len(piece)
            await run_file_io(output.flush)
            await run_file_io(os.fsync, output.fileno())
        return digest.hexdigest(), size

    async def _save(self, ref: ArtifactRef) -> None:
        await self._thread.ensure()
        await run_file_io(self._data.write, lambda tx: remember_artifact(tx, ref))

    async def adopt_file(self, kind: ArtifactKind, source: Path, **metadata) -> ArtifactRef:
        path = Path(source)
        if path.parent == self._spool_dir:
            digest, size = await run_file_io(_seal_spool, path)
            async with self._prepare_object(path, kind, digest, size, **metadata) as ref:
                pass
        else:
            ref = await self.put_stream(kind, _file_chunks(path), **metadata)
        await run_file_io(path.unlink, True)
        return ref

    async def restore_references(self, refs: Sequence[ArtifactRef]) -> None:
        """Record validated aliases for objects already imported to this thread."""
        if refs:
            for ref in refs:
                self._object_target(ref)

            def write(tx):
                for ref in refs:
                    remember_artifact(tx, ref)

            await self._thread.ensure()
            await run_file_io(self._data.write, write)

    async def read_chunks(
        self, artifact: ArtifactRef | str, *, offset=0, limit=None, chunk_size=CHUNK_BYTES
    ):
        _check_read_range(offset, limit)
        if not 0 < chunk_size <= CHUNK_BYTES:
            raise ValueError(f"Artifact chunk size must be between 1 and {CHUNK_BYTES}.")
        ref = await self.reference(_artifact_id(artifact))
        target = self._paths.artifact_file(ref.id)
        async for chunk in _file_chunks(target, offset=offset, limit=limit, chunk_size=chunk_size):
            yield chunk

    async def read(self, artifact: ArtifactRef | str) -> bytes:
        return b"".join([chunk async for chunk in self.read_chunks(artifact)])

    async def exists(self, artifact: ArtifactRef | str) -> bool:
        try:
            ref = await self.reference(_artifact_id(artifact))
        except FileNotFoundError:
            return False
        return await run_file_io(_available, self._paths.artifact_file(ref.id))

    async def payload(self, identity: str, *, offset=0, limit=None) -> ArtifactPayload:
        _check_read_range(offset, limit)
        ref = await self.reference(identity)
        target = self._paths.artifact_file(ref.id)
        if not await run_file_io(_available, target):
            raise FileNotFoundError(identity)
        available = max(0, ref.size - offset)
        return ArtifactPayload(
            _file_chunks(target, offset=offset, limit=limit),
            ref.media_type, ref.name, available if limit is None else min(available, limit),
        )

    async def import_file(self, source: Path, artifact: ArtifactRef) -> None:
        target = self._paths.artifact_file(artifact.id)
        async with self.spool_file() as temporary:
            digest, size = await self._spool(temporary, _file_chunks(source))
            if digest != target.name or digest != artifact.sha256 or size != artifact.size:
                raise ValueError("Artifact hash or size mismatch.")
            async with self._commit_object(temporary, target, artifact):
                pass

    async def export_file(self, artifact: ArtifactRef, destination: Path) -> None:
        path = Path(destination)
        descriptor, temporary_name = mkstemp(prefix=f".{path.name}.", dir=path.parent)
        os.close(descriptor)
        temporary = Path(temporary_name)
        try:
            digest, size = await self._spool(temporary, self.read_chunks(artifact))
            if digest != artifact.sha256 or size != artifact.size:
                raise ValueError("Artifact hash or size mismatch.")
            await run_file_io(publish_new_file, temporary, path)
        finally:
            await run_file_io(temporary.unlink, True)
