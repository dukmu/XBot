"""Run pending release scripts before any runtime plugin starts."""

from contextlib import closing
import logging
import os
from pathlib import Path
from stat import S_IMODE
from tempfile import mkdtemp

from XBotv2.core.api.errors import OperationError
from XBotv2.core.api.file_io import lock_text_document, read_text_document, sync_directory, write_bytes_atomic
from XBotv2.migrations import v0_0_1
from XBotv2.persistence.impl import database


_RELEASES = (v0_0_1,)
_log = logging.getLogger("xbotv2.migrations")


class _Backups:
    def __init__(self, folder: Path, release: str):
        self._folder = folder
        self._release = release
        self._directory: Path | None = None
        self._changed: dict[Path, tuple[Path, bytes, bytes, int]] = {}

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
        with target.open("rb") as stream:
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

    def restore(self) -> None:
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


def migrate_startup(paths, version: str, workspace: str | None = None) -> None:
    target = next(release.STORAGE_TO for release in _RELEASES if release.RELEASE == version)
    root = paths.data_dir.resolve()
    database_path = root / database.DATABASE
    fresh = not database_path.exists() and not database_path.is_symlink()
    if fresh:
        database.initialize(root, database_path, version=_RELEASES[0].STORAGE_FROM)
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
            release = by_source.get(source)
            if release is None:
                raise OperationError("unsupported_format", f"No XBot release migration from storage version {source}.")
            plan.append(release)
            source = release.STORAGE_TO

        backups = _Backups(root / "migration-backups", version)
        try:
            if not fresh:
                backups.database(database_path)
            for release in plan:
                release.upgrade(writer, paths, workspace, backups.replace)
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
