"""Shared append-only text session store used by both native runtimes."""

from __future__ import annotations

import json
import os
import re
import stat
from contextlib import contextmanager
from pathlib import Path
from time import time
from uuid import uuid4

from XBotv2.core.api.errors import OperationError
from XBotv2.persistence.api.files import write_text_atomic

try:
    import fcntl
except ImportError:  # POSIX is the initial shared writer target.
    fcntl = None

FORMAT = "xbot.session-store"
CODEC = "xbot.shared-workset/1"
TEXT_FEATURE = "text-worksets"
BLOB_FEATURE = "content-blobs"
_SESSION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _encode(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n"


def init_store(root: Path) -> None:
    if fcntl is None:
        raise ValueError("Shared stores require POSIX file locking")
    root = root.expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    lock = root / ".store-init.lock"
    with _lock_file(lock) as descriptor:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        if (root / "store.json").exists():
            read_manifest(root)
            return
        if any(path != lock for path in root.iterdir()):
            raise ValueError("Initialize a shared store in an empty directory")
        write_text_atomic(root / "store.json", _encode({
            "format": FORMAT, "version": 1, "min_reader": 1, "min_writer": 1,
            "store_id": uuid4().hex, "features": [TEXT_FEATURE, BLOB_FEATURE],
        }))


def read_manifest(root: Path) -> tuple[str, ...]:
    value = json.loads((root / "store.json").read_bytes())
    if (
        not isinstance(value, dict)
        or value.get("format") != FORMAT
        or value.get("version") != 1
        or value.get("min_reader") != 1
        or value.get("min_writer") != 1
        or not isinstance(value.get("store_id"), str)
        or value.get("features") not in ([TEXT_FEATURE], [TEXT_FEATURE, BLOB_FEATURE])
    ):
        raise ValueError("Unsupported shared XBot data format")
    return tuple(value["features"])


def blob_path(objects: Path, digest: str) -> Path:
    if not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise ValueError("A shared artifact requires a SHA-256 content identity")
    return objects / digest[:2] / digest


def list_sessions(root: Path) -> tuple[str, ...]:
    read_manifest(root)
    directory = root / "sessions"
    if not directory.is_dir():
        return ()
    return tuple(sorted(
        path.name for path in directory.iterdir()
        if len(path.name) <= 120 and _SESSION_ID.fullmatch(path.name)
        and path.is_dir() and not path.is_symlink()
        and (path / "threads" / "main" / "rollout.jsonl").is_file()
    ))


@contextmanager
def _lock_file(path: Path):
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError("The shared store lock must be a regular file")
        yield descriptor
    finally:
        os.close(descriptor)


@contextmanager
def open_session(root: Path, session_id: str | None):
    """Hold the same writer lock across recovery and publication in either runtime."""
    features = read_manifest(root)
    if fcntl is None:
        raise ValueError("Shared stores require POSIX file locking")
    new = session_id is None
    identity = session_id or uuid4().hex
    if len(identity) > 120 or not _SESSION_ID.fullmatch(identity):
        raise ValueError("Invalid shared session ID")
    locks = root / "locks" / "sessions"
    locks.mkdir(parents=True, exist_ok=True)
    with _lock_file(locks / f"{identity}.lock") as descriptor:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise OperationError("session_in_use", f"Shared session {identity} has an active writer") from exc
        path = root / "sessions" / identity / "threads" / "main" / "rollout.jsonl"
        if new:
            write_text_atomic(path, _encode({
                "format": 1, "codec": CODEC, "session_id": identity, "thread_id": "main",
                "generation": uuid4().hex,
            }))
        elif not path.is_file():
            raise ValueError(f"Unknown shared session: {identity}")
        objects = root / "blobs" / "sha256" if BLOB_FEATURE in features else None
        yield SharedSession(root, identity, path, objects)


class SharedSession:
    """Canonical workset and terminal facts held under a session writer lease."""

    def __init__(self, root: Path, identity: str, path: Path, objects: Path | None):
        self.root = root
        self.identity = identity
        self.path = path
        self.objects = objects
        self.sequence = 0
        self.committed_sequence = 0
        self.workspace = ""
        self.workset: dict | None = None
        self.pending: str | None = None
        self._recover()

    def _recover(self) -> None:
        with self.path.open("rb+") as stream:
            line = stream.readline()
            if not line.endswith(b"\n"):
                raise ValueError("Invalid shared session header")
            header = json.loads(line)
            if (
                not isinstance(header, dict) or header.get("format") != 1 or header.get("codec") != CODEC
                or header.get("session_id") != self.identity or header.get("thread_id") != "main"
            ):
                raise ValueError("Invalid shared session header")
            while line := stream.readline():
                if not line.endswith(b"\n"):
                    stream.truncate(stream.tell() - len(line))
                    stream.flush()
                    os.fsync(stream.fileno())
                    break
                self._apply(json.loads(line))
        if self.pending is not None:
            self.finish(self.pending, "interrupted")

    def _apply(self, record: dict) -> None:
        if not isinstance(record, dict) or record.get("format") != 1 or record.get("seq") != self.sequence + 1:
            raise ValueError("Shared session sequence is corrupt")
        payload = record.get("payload")
        kind = record.get("type")
        if not isinstance(payload, dict) or not isinstance(payload.get("input_id"), str):
            raise ValueError("Invalid shared session input record")
        input_id = payload["input_id"]
        if kind == "input.accepted":
            if self.pending is not None:
                raise ValueError("Shared session has overlapping inputs")
            self.pending = input_id
        elif input_id != self.pending:
            raise ValueError("A shared session termination has no accepted input")
        elif kind == "turn.committed":
            incoming = payload.get("workset")
            previous = self.workset["messages"] if self.workset is not None else []
            prefix = payload.get("prefix")
            if type(prefix) is not int or not 0 <= prefix <= len(previous):
                raise ValueError("Shared history prefix is invalid")
            if (
                not isinstance(incoming, dict) or incoming.get("format") != "xbot.session-workset"
                or incoming.get("version") != 1 or not isinstance(incoming.get("messages"), list)
                or incoming.get("source_session") != self.identity or incoming.get("source_thread") != "main"
                or not isinstance(payload.get("workspace"), str)
            ):
                raise ValueError("Invalid shared session workset")
            del previous[prefix:]
            previous.extend(incoming["messages"])
            self.workset = {**incoming, "messages": previous}
            self.workspace = payload["workspace"]
            self.committed_sequence = record["seq"]
            self.pending = None
        elif kind == "input.ended":
            self.pending = None
        else:
            raise ValueError("Unknown event in the shared session")
        self.sequence += 1

    def _append(self, kind: str, input_id: str, payload: dict) -> None:
        record = {"format": 1, "seq": self.sequence + 1, "id": uuid4().hex, "type": kind,
                  "at": time(), "payload": {"input_id": input_id, **payload}}
        with self.path.open("ab") as stream:
            stream.write(_encode(record).encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        self._apply(record)

    def accept(self, text: str, projection: str, runtime: str) -> str:
        input_id = f"input-{uuid4().hex}"
        self._append("input.accepted", input_id, {"text": text, "runtime": runtime, "projection": projection})
        return input_id

    def commit(self, input_id: str, workset: dict, workspace: Path) -> None:
        previous = self.workset["messages"] if self.workset is not None else []
        incoming = workset["messages"]
        prefix = 0
        for old, new in zip(previous, incoming):
            if old["id"] != new["id"]:
                break
            prefix += 1
        self._append("turn.committed", input_id, {
            "prefix": prefix, "workspace": str(workspace),
            "workset": {**workset, "messages": incoming[prefix:]},
        })

    def finish(self, input_id: str, status: str) -> None:
        self._append("input.ended", input_id, {"status": status})

    def projection(self, runtime: str) -> tuple[Path, bool]:
        directory = self.root / ".native" / runtime / self.identity
        try:
            head = json.loads((directory / "head.json").read_bytes())
        except (FileNotFoundError, ValueError):
            head = None
        if isinstance(head, dict) and head.get("seq") == self.committed_sequence:
            generation = head.get("generation")
            if isinstance(generation, str) and re.fullmatch(r"[a-f0-9-]{32,36}", generation):
                path = directory / generation
                if path.is_dir():
                    return path, True
        return directory / uuid4().hex, False

    def invalidate_projection(self, path: Path) -> None:
        head = path.parent / "head.json"
        if head.exists():
            write_text_atomic(head, _encode(None))

    def remember_projection(self, path: Path) -> None:
        write_text_atomic(path.parent / "head.json", _encode({
            "seq": self.committed_sequence, "generation": path.name,
        }))
