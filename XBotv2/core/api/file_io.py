"""Atomic filesystem operations used by document owners."""

from __future__ import annotations

import asyncio
import errno
import os
import shutil
import tempfile
from contextlib import contextmanager
from contextvars import copy_context
from pathlib import Path

if os.name == "nt":
    import _winapi
    import msvcrt
    import stat
    import time

    def open_data_file(path: Path, flags: int) -> int:
        """Open for reading or updating without following a final reparse point."""
        share_read_write_delete = 0x7
        open_always = 4
        open_reparse_point = 0x00200000
        access = _winapi.GENERIC_READ
        if flags & os.O_RDWR:
            access |= _winapi.GENERIC_WRITE
        handle = _winapi.CreateFile(
            str(path), access, share_read_write_delete, 0,
            open_always if flags & os.O_CREAT else _winapi.OPEN_EXISTING,
            open_reparse_point, 0,
        )
        try:
            fd = msvcrt.open_osfhandle(handle, os.O_BINARY | (flags & os.O_RDWR))
        except BaseException:
            _winapi.CloseHandle(handle)
            raise
        try:
            if os.fstat(fd).st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise OSError(errno.ELOOP, "Refusing reparse point", str(path))
            return fd
        except BaseException:
            os.close(fd)
            raise

    def _lock(fd: int, blocking: bool) -> None:
        while True:
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return
            except PermissionError as exc:
                if not blocking:
                    raise BlockingIOError from exc
                time.sleep(0.05)

else:
    import fcntl

    def open_data_file(path: Path, flags: int) -> int:
        return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)

    def _lock(fd: int, blocking: bool) -> None:
        fcntl.flock(fd, fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB)


def acquire_file_lock(path: Path, *, blocking: bool) -> int:
    """Return a locked descriptor. Closing it releases the lock."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = open_data_file(path, os.O_CREAT | os.O_RDWR)
    try:
        _lock(fd, blocking)
    except BaseException:
        os.close(fd)
        raise
    return fd


@contextmanager
def lock_file(path: Path, *, conflict: str | None = None):
    """Hold a local exclusive file lock, optionally failing on contention."""
    try:
        descriptor = acquire_file_lock(path, blocking=conflict is None)
    except BlockingIOError as exc:
        if conflict is None:
            raise
        raise FileExistsError(conflict) from exc
    try:
        yield
    finally:
        os.close(descriptor)


def lock_text_document(path: Path):
    return lock_file(path.with_name(f".{path.name}.lock"), conflict="The configuration document is in use")


def sync_directory(path: Path) -> None:
    if os.name == "nt":  # Windows cannot fsync directory descriptors.
        return
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def try_hardlink(source: Path, target: Path) -> bool:
    link = getattr(os, "link", None)
    if link is None:
        return False
    try:
        link(source, target)
    except OSError as exc:
        if exc.errno not in {
            errno.EXDEV, errno.EOPNOTSUPP, errno.ENOSYS, errno.EPERM, errno.EMLINK,
        }:
            raise
        return False
    return True


def copy_file_contents(source: Path, output) -> None:
    with source.open("rb") as stream:
        shutil.copyfileobj(stream, output, length=256 * 1024)
    output.flush()
    os.fsync(output.fileno())


def publish_new_file(staged: Path, target: Path) -> None:
    """Publish a complete spool to an external path with exclusive creation.

    Without hard links, the destination is visible during the streaming copy.
    A failed copy removes the file created by this call.
    """
    if not try_hardlink(staged, target):
        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as output:
            try:
                copy_file_contents(staged, output)
            except BaseException:
                try:
                    if os.path.samestat(os.fstat(output.fileno()), target.lstat()):
                        target.unlink()
                except FileNotFoundError:
                    pass
                raise
    sync_directory(target.parent)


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
    _write_atomic(path, content.encode("utf-8"), create_only=create_only)


def write_bytes_atomic(path: Path, content: bytes) -> None:
    """Atomically replace one binary file."""
    _write_atomic(path, content, create_only=False)


def _write_atomic(path: Path, content: bytes, *, create_only: bool) -> None:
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
        if create_only:
            publish_new_file(Path(temporary), path)
        else:
            os.replace(temporary, path)
        for directory in directories:
            if not create_only or directory != path.parent:
                sync_directory(directory)
    finally:
        Path(temporary).unlink(missing_ok=True)


async def run_file_io(function, *args):
    task = asyncio.get_running_loop().run_in_executor(None, copy_context().run, function, *args)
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
