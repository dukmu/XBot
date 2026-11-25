"""Filesystem preparation and verification for an offline native-store migration."""

from __future__ import annotations

import ctypes
import json
import os
import shutil
import stat
import sys
import tempfile
from contextlib import ExitStack
from hashlib import file_digest
from pathlib import Path

from XBotv2.core.api.errors import OperationError
from XBotv2.persistence.api.files import write_text_atomic
from XBotv2.persistence.api.shared_store import (
    SharedStoreVerification,
    _verification_lock,
    list_sessions,
    read_manifest,
    verify_store,
)

FORMAT = "xbot.session-migration/1"
REPORT = Path("migration/report.json")
BACKUP = Path("migration/native")


def _snapshot_paths(source: Path, destination: Path) -> tuple[Path, Path]:
    source = source.resolve(strict=True)
    destination = destination.expanduser().absolute()
    destination = destination.parent.resolve(strict=True) / destination.name
    if destination == source or destination.is_relative_to(source):
        raise ValueError("Choose a destination outside the source directory")
    if destination.exists() or destination.is_symlink():
        raise ValueError("The destination already exists")
    return source, destination


def migration_paths(source: Path, destination: Path) -> tuple[Path, Path]:
    source, destination = _snapshot_paths(source, destination)
    if not source.is_dir() or (source / "store.json").exists():
        raise ValueError("Select a native XBot data directory")
    return source, destination


def _entries(root: Path):
    entries = {}
    for path in sorted(root.rglob("*")):
        info = path.lstat()
        if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
            raise ValueError(
                f"Store snapshot requires ordinary files and directories: {path.relative_to(root)}"
            )
        entries[path.relative_to(root)] = (
            info.st_mode,
            info.st_size,
            info.st_mtime_ns,
            info.st_ino,
        )
    return entries


def _sync(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _copy_snapshot(source: Path, archive: Path, before: dict, *, checksums: bool) -> list[dict]:
    archive.mkdir(parents=True, mode=0o700)
    files = []
    for relative, (mode, size, _, _) in before.items():
        target = archive / relative
        if stat.S_ISDIR(mode):
            target.mkdir(mode=0o700)
        else:
            shutil.copyfile(source / relative, target)
            target.chmod(0o600)
            with target.open("rb") as stream:
                if checksums:
                    digest = file_digest(stream, "sha256").hexdigest()
                    files.append({"path": relative.as_posix(), "size": size, "sha256": digest})
                os.fsync(stream.fileno())
    if _entries(source) != before:
        raise OperationError(
            "source_changed", "The data changed during the snapshot. Close its runtime and retry."
        )
    for target in sorted((path for path in archive.rglob("*") if path.is_dir()), reverse=True):
        _sync(target)
    _sync(archive)
    return files


def snapshot_python_store(source: Path, archive: Path) -> list[dict]:
    sessions = source / "sessions"
    if not sessions.is_dir() or not (
        (source / "plugin-state.sqlite3").is_file() or any(sessions.glob("*/state.sqlite3"))
    ):
        raise ValueError("The native Python data directory has no session database")
    with ExitStack() as locks:
        for path in sorted((source / ".locks" / "sessions").glob("*.lock")):
            locks.enter_context(_verification_lock(path))
        return _copy_snapshot(source, archive, _entries(source), checksums=True)


def backup_shared_store(source: Path, destination: Path) -> SharedStoreVerification:
    """Publish a verified, separately openable snapshot of an offline shared root."""
    if sys.platform != "linux":
        raise ValueError("Shared store backup is supported on Linux")
    source, destination = _snapshot_paths(source, destination)
    read_manifest(source)
    before = _entries(source)
    with ExitStack() as stack:
        for relative in before:
            if relative == Path(".store-init.lock") or (
                relative.parent == Path("locks/sessions") and relative.suffix == ".lock"
            ):
                stack.enter_context(_verification_lock(source / relative))
        stage = stack.enter_context(
            tempfile.TemporaryDirectory(prefix=".xbot-backup-", dir=destination.parent)
        )
        archive = Path(stage) / "store"
        _copy_snapshot(source, archive, before, checksums=False)
        report = verify_store(archive)
        publish_migration(archive, destination)
        return report


def write_report(
    target: Path, source: Path, runtime: str, files: list[dict], threads: list[dict]
) -> dict:
    verified = verify_store(target)
    report = {
        "format": FORMAT,
        "source_runtime": runtime,
        "source_root": str(source),
        "native_backup": BACKUP.as_posix(),
        "files": files,
        "threads": threads,
        "sessions": verified.sessions,
        "records": verified.records,
        "objects": verified.objects,
    }
    write_text_atomic(target / REPORT, json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    return report


def verify_migration(target: Path):
    report = json.loads((target / REPORT).read_bytes())
    if (
        not isinstance(report, dict)
        or report.get("format") != FORMAT
        or report.get("native_backup") != BACKUP.as_posix()
        or not isinstance(report.get("files"), list)
        or not isinstance(report.get("threads"), list)
    ):
        raise ValueError("Invalid native migration report")
    archive = target / BACKUP
    if archive.is_symlink() or not archive.is_dir():
        raise ValueError("Missing or invalid native backup directory")
    entries = _entries(archive)
    current = {
        path.as_posix(): size for path, (mode, size, _, _) in entries.items() if stat.S_ISREG(mode)
    }
    try:
        expected = {entry["path"]: entry["size"] for entry in report["files"]}
        required = {
            row["target_session"] for row in report["threads"] if row["state"] == "migrated"
        }
    except (KeyError, TypeError) as exc:
        raise ValueError("Invalid native migration report") from exc
    if current != expected or len(expected) != len(report["files"]):
        raise ValueError("Native backup files or sizes differ from the migration report")
    for entry in report["files"]:
        with (archive / entry["path"]).open("rb") as stream:
            if file_digest(stream, "sha256").hexdigest() != entry.get("sha256"):
                raise ValueError(f"Native backup checksum does not match: {entry['path']}")
    verified = verify_store(target)
    if not required.issubset(list_sessions(target)):
        raise ValueError("A session listed in the migration report is missing")
    return verified, len(current)


def publish_migration(staged: Path, destination: Path) -> None:
    # The destination must remain absent until the directory is published.
    rename = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
    if rename is None:
        raise ValueError("Native store migration is supported on Linux")
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    at_cwd, no_replace = -100, 1
    if rename(at_cwd, os.fsencode(staged), at_cwd, os.fsencode(destination), no_replace) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), str(destination))
    _sync(destination.parent)
