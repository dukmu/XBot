"""Bounded file I/O for owner-defined JSONL batches."""

from __future__ import annotations

import os
from contextlib import ExitStack, contextmanager
from pathlib import Path
from stat import S_ISREG

from XBotv2.core.api.errors import OperationError
from XBotv2.core.api.file_io import sync_directory
from XBotv2.persistence.api.log import MAX_BATCH_BYTES, LogBatch, LogPage


class Jsonl:
    def __init__(self, path: Path) -> None:
        self.path = path

    def head(self) -> int:
        try:
            return self.path.stat(follow_symlinks=False).st_size
        except FileNotFoundError:
            return 0

    def _open(self, flags: int):
        descriptor = os.open(self.path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        if not S_ISREG(os.fstat(descriptor).st_mode):
            os.close(descriptor)
            raise OperationError("rollout_invalid", "Expected a regular log file.")
        return os.fdopen(descriptor, "r+b" if flags & os.O_RDWR else "rb")

    def append_batch(self, expected_offset: int, body: bytes) -> int:
        if not body or b"\n" in body or len(body) >= MAX_BATCH_BYTES or expected_offset < 0:
            raise ValueError("The log batch must be one bounded JSON line.")
        directories = []
        parent = self.path.parent
        while not parent.is_dir():
            directories.append(parent)
            parent = parent.parent
        if directories:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        line = body + b"\n"
        created = not self.path.exists()
        with self._open(os.O_RDWR | os.O_CREAT) as stream:
            end = stream.seek(0, os.SEEK_END)
            after = expected_offset + len(line)
            if end == expected_offset:
                stream.write(line)
            elif end >= after:
                stream.seek(expected_offset)
                if stream.read(len(line)) != line:
                    raise self._conflict(expected_offset)
            else:
                raise self._conflict(expected_offset)
            stream.flush()
            os.fsync(stream.fileno())
        if created:
            sync_directory(self.path.parent)
            for directory in directories:
                sync_directory(directory.parent)
        return after

    def read_page(
        self,
        after_offset: int,
        through_offset: int,
        *,
        limit: int,
        budget: int,
    ) -> LogPage:
        if not 0 <= after_offset <= through_offset or limit <= 0 or budget <= 0:
            raise ValueError("Invalid log page bounds.")
        if after_offset == through_offset:
            return LogPage((), after_offset, False)
        batches = []
        offset = after_offset
        with self._open(os.O_RDONLY) as stream:
            if after_offset:
                stream.seek(after_offset - 1)
                if stream.read(1) != b"\n":
                    raise self._conflict(after_offset)
            while offset < through_offset and len(batches) < limit and budget:
                remaining = through_offset - offset
                line = stream.readline(min(remaining, MAX_BATCH_BYTES + 1))
                if not line:
                    raise self._conflict(offset)
                if len(line) > MAX_BATCH_BYTES:
                    raise OperationError(
                        "rollout_corrupt", f"Oversized log batch at byte {offset}."
                    )
                if not line.endswith(b"\n"):
                    if len(line) == remaining:
                        return LogPage(tuple(batches), offset, True)
                    raise self._conflict(offset)
                if len(line) > budget:
                    if batches:
                        break
                    raise OperationError(
                        "page_budget", "The next log batch exceeds the byte budget."
                    )
                batches.append(LogBatch(offset, offset + len(line), line[:-1]))
                offset += len(line)
                budget -= len(line)
        return LogPage(tuple(batches), offset, False)

    @contextmanager
    def indexed_reader(self, through_offset: int):
        """Read exact, complete batches from one committed prefix."""
        with ExitStack() as lifetime:
            stream = None

            def read(before: int, after: int) -> bytes:
                nonlocal stream
                size = after - before
                if not 0 <= before < after <= through_offset or size > MAX_BATCH_BYTES:
                    raise OperationError("rollout_corrupt", f"Invalid indexed log range at byte {before}.")
                if stream is None:
                    stream = lifetime.enter_context(self._open(os.O_RDONLY))
                if before:
                    stream.seek(before - 1)
                    if stream.read(1) != b"\n":
                        raise self._conflict(before)
                else:
                    stream.seek(0)
                line = stream.readline(size)
                if len(line) != size or not line.endswith(b"\n"):
                    raise OperationError("rollout_corrupt", f"Incomplete indexed log batch at byte {before}.")
                return line[:-1]

            yield read

    def flush(self, *, discard_after: int | None = None) -> None:
        with self._open(os.O_RDWR) as stream:
            if discard_after is not None:
                stream.seek(discard_after)
                suffix = stream.read(MAX_BATCH_BYTES + 1)
                if b"\n" in suffix or len(suffix) > MAX_BATCH_BYTES:
                    raise self._conflict(discard_after)
                stream.truncate(discard_after)
            stream.flush()
            os.fsync(stream.fileno())
        sync_directory(self.path.parent)

    def copy_prefix(self, output, through_offset: int) -> None:
        if through_offset < 0:
            raise ValueError("Invalid log prefix.")
        if through_offset == 0:
            return
        with self._open(os.O_RDONLY) as stream:
            stream.seek(through_offset - 1)
            if stream.read(1) != b"\n":
                raise self._conflict(through_offset)
            stream.seek(0)
            remaining = through_offset
            while remaining:
                chunk = stream.read(min(remaining, 64 * 1024))
                if not chunk:
                    raise self._conflict(through_offset - remaining)
                output.write(chunk)
                remaining -= len(chunk)

    @staticmethod
    def _conflict(offset: int) -> OperationError:
        return OperationError("rollout_conflict", f"Log content conflicts at byte {offset}.")
