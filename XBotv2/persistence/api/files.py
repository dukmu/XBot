"""Small filesystem primitives shared by persistence-owning capabilities."""

from __future__ import annotations

import os
import asyncio
import tempfile
from contextlib import contextmanager
from pathlib import Path

try:
    import fcntl
except ImportError:
    fcntl = None


@contextmanager
def lock_text_document(path: Path):
    """Serialize edits of one document across local runtime processes."""
    if fcntl is None:
        raise ValueError("Configuration editing requires POSIX file locking")
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(f".{path.name}.lock")
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise FileExistsError("The configuration document is in use") from exc
        yield
    finally:
        os.close(descriptor)


def read_text_document(path: Path) -> bytes | None:
    """Read one revision of a regular document, including its original line endings."""
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError("Configuration documents must be regular files")
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def write_text_atomic(path: Path, content: str, *, create_only: bool = False) -> None:
    """Atomically publish one UTF-8 text file."""
    directories = []
    parent = path.parent
    while not parent.exists():
        directories.append(parent)
        parent = parent.parent
    directories.append(parent)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(
        dir=path.parent,
        prefix=f".{path.name}.",
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if create_only:
            os.link(temporary, path)
            os.unlink(temporary)
        else:
            os.replace(temporary, path)
        for directory in directories if len(directories) > 1 else [path.parent]:
            descriptor = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def write_bytes_atomic(path: Path, content: bytes) -> None:
    """Atomically replace one binary file."""
    directories = []
    parent = path.parent
    while not parent.exists():
        directories.append(parent)
        parent = parent.parent
    directories.append(parent)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(
        dir=path.parent,
        prefix=f".{path.name}.",
    )
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        for directory in directories if len(directories) > 1 else [path.parent]:
            descriptor = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


async def run_file_io(function, *args):
    task = asyncio.create_task(asyncio.to_thread(function, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
        task.result()
        raise
