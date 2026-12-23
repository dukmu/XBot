"""Run pending release scripts before any runtime plugin starts."""

from contextlib import closing, contextmanager
import logging
import os
from pathlib import Path
from shutil import copyfileobj
from stat import S_IMODE
from tempfile import NamedTemporaryFile, mkdtemp

from XBotv2.core.api.errors import OperationError
from XBotv2.core.api.file_io import lock_text_document, read_text_document, sync_directory, write_bytes_atomic
from XBotv2.migrations import v0_0_1, v0_0_2, v0_0_3
from XBotv2.persistence.impl import database


_RELEASES = (v0_0_1, v0_0_2, v0_0_3)
_log = logging.getLogger("xbotv2.migrations")


class _Backups:
    def __init__(self, folder: Path, release: str):
        self._folder = folder
        self._release = release
        self._directory: Path | None = None
        self._changed: dict[Path, tuple[Path, bytes, bytes, int]] = {}
        self._rewritten: dict[Path, Path] = {}

    @property
    def directory(self) -> Path:
        if self._directory is None:
            self._folder.mkdir(parents=True, exist_ok=True)
            self._directory = Path(mkdtemp(prefix=f"v{self._release}-", dir=self._folder))
            sync_directory(self._folder)
            sync_directory(self._folder.parent)
        return self._directory

    def database(self, source: Path) -> None:
        target = self.directory / ".state.sqlite3"
        with (
            closing(database.connect(source, "ro")) as reader,
            closing(database.connect(target, "rwc")) as snapshot,
        ):
            reader.backup(snapshot, pages=128)
            snapshot.execute("PRAGMA journal_mode = DELETE")
        os.chmod(target, 0o600)
        with target.open("r+b") as stream:
            os.fsync(stream.fileno())
        os.replace(target, target.with_name("state.sqlite3"))
        sync_directory(target.parent)

    def replace(self, path: Path, transform) -> None:
        path = path.absolute()
        original = read_text_document(path)
        if original is None or (updated := transform(original)) is None:
            return
        with lock_text_document(path):
            current = read_text_document(path)
            if current is None:
                return
            if current != original:
                updated = transform(current)
                if updated is None:
                    return
            if path in self._changed:
                backup, _, _, mode = self._changed[path]
            else:
                backup = self.directory / "files" / path.relative_to(path.anchor)
                mode = S_IMODE(path.stat().st_mode)
                write_bytes_atomic(backup, current)
            self._changed[path] = (backup, current, updated, mode)
            write_bytes_atomic(path, updated)
            os.chmod(path, mode)

    __call__ = replace

    def rewrite(self, path: Path, build) -> None:
        """Stage a large file and retain the original for rollback."""
        path = path.absolute()
        with lock_text_document(path):
            if path.is_symlink() or not path.is_file():
                raise OperationError("migration_file", f"Expected a regular file at {path}")
            with _staged_file(path) as staged:
                if not build(staged):
                    return
                if path not in self._rewritten:
                    backup = self.directory / "files" / path.relative_to(path.anchor)
                    _copy_file(path, backup)
                    self._rewritten[path] = backup
                _publish(staged, path, path)

    def restore(self) -> None:
        for path, backup in reversed(self._rewritten.items()):
            with lock_text_document(path):
                _copy_file(backup, path)
        conflicts = []
        for path, (backup, previous, updated, mode) in reversed(self._changed.items()):
            with lock_text_document(path):
                current = read_text_document(path)
                original = backup.read_bytes()
                if current == original:
                    continue
                if current != updated and current != previous:
                    conflicts.append(str(path))
                    continue
                write_bytes_atomic(path, original)
                os.chmod(path, mode)
        if conflicts:
            raise OperationError(
                "migration_restore_conflict",
                "Configuration changed during migration. Recover from the backup for: "
                + ", ".join(conflicts),
            )


@contextmanager
def _staged_file(destination: Path):
    # Close the creation handle before reopening or replacing on Windows.
    with NamedTemporaryFile(dir=destination.parent, prefix=".migration-", delete=False) as stream:
        staged = Path(stream.name)
    try:
        yield staged
    finally:
        staged.unlink(missing_ok=True)


def _publish(staged: Path, source: Path, destination: Path) -> None:
    with staged.open("r+b") as stream:
        os.chmod(staged, S_IMODE(source.stat().st_mode))
        os.fsync(stream.fileno())
    os.replace(staged, destination)
    sync_directory(destination.parent)


def _copy_file(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with _staged_file(destination) as staged:
        with source.open("rb") as original, staged.open("wb") as target:
            copyfileobj(original, target, 256 * 1024)
        _publish(staged, source, destination)


def migrate_startup(paths, version: str, workspace: str | None = None) -> None:
    target = database.FORMAT_VERSION
    root = paths.data_dir.resolve()
    database_path = root / database.DATABASE
    fresh = not database_path.exists() and not database_path.is_symlink()
    if fresh:
        database.initialize(root, database_path, version=target)
    if database_path.is_symlink() or not database_path.is_file():
        raise OperationError("unsupported_format", "Storage requires a regular database file.")
    with closing(database.connect(database_path, "ro")) as reader:
        if database.format_version(reader) == target:
            return

    with closing(database.connect(database_path, "rw")) as writer:
        writer.execute("BEGIN IMMEDIATE")
        source = database.format_version(writer)
        if source == target:
            return
        by_source = {release.STORAGE_FROM: release for release in _RELEASES}
        plan = []
        while source != target:
            release = by_source.pop(source, None)
            if release is None:
                raise OperationError("unsupported_format", f"No XBot release migration from storage version {source}.")
            plan.append(release)
            source = release.STORAGE_TO

        backups = _Backups(root / "migration-backups", version)
        try:
            if not fresh:
                backups.database(database_path)
            for release in plan:
                release.upgrade(writer, paths, workspace, backups)
                writer.execute(f"PRAGMA user_version = {release.STORAGE_TO}")
            writer.commit()
        except BaseException:
            try:
                backups.restore()
            finally:
                writer.rollback()
            raise
    if backups._directory is not None:
        _log.info("Migrated data to XBot %s. Backup: %s", version, backups._directory)
