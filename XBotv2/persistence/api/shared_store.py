"""Shared append-only text session store used by both native runtimes."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
from math import isfinite
from collections import deque
from contextlib import closing, contextmanager
from dataclasses import dataclass, field, replace
from hashlib import file_digest, sha256
from pathlib import Path
from time import time
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator

from XBotv2.core.api.artifacts import ArtifactRef, ArtifactStorePort
from XBotv2.core.api.errors import OperationError
from XBotv2.core.api.goal_checkpoint import GoalCheckpoint
from XBotv2.core.api.task_board import TaskBoardChange
from XBotv2.core.api.messages import message_artifacts
from XBotv2.persistence.api.files import run_file_io, write_bytes_atomic, write_text_atomic
from XBotv2.persistence.api.shared_index import SharedJournalIndex
from XBotv2.persistence.api.models import ArtifactPayload
from XBotv2.persistence.api.shared_workset import WorksetDocument, decode_workset_message
from XBotv2.persistence.api.shared_task_board import SharedTaskBoard
from XBotv2.persistence.api.shared_teams import TeamBoards
from XBotv2.team.api.journal import SharedTeams, TeamChange

try:
    import fcntl
except ImportError:  # POSIX is the initial shared writer target.
    fcntl = None

FORMAT = "xbot.session-store"
CODEC = "xbot.shared-workset/1"
TEXT_FEATURE = "text-worksets"
BLOB_FEATURE = "content-blobs"
INTERACTIVE_FEATURE = "interactive-inputs"
HISTORY_FEATURE = "history-edits"
INPUT_CHECKPOINTS_FEATURE = "input-checkpoints"
TOOL_CHECKPOINTS_FEATURE = "tool-checkpoints"
TOOL_OUTPUT_FEATURE = "tool-output-references"
FILE_CHANGE_FEATURE = "file-change-references"
JOB_HISTORY_FEATURE = "job-history"
INTERACTION_HISTORY_FEATURE = "interaction-history"
GOAL_CHECKPOINT_FEATURE = "goal-checkpoint"
SELECTION_FEATURE = "thread-selection"
TASK_BOARD_FEATURE = "task-board"
CHILD_THREADS_FEATURE = "child-threads"
CHILD_INPUT_FEATURE = "child-input-checkpoints"
CHILD_TOOL_FEATURE = "child-tool-checkpoints"
TEAM_BOARD_FEATURE = "team-boards"
_INTERACTIVE_FEATURES = [TEXT_FEATURE, BLOB_FEATURE, INTERACTIVE_FEATURE]
_HISTORY_FEATURES = [*_INTERACTIVE_FEATURES, HISTORY_FEATURE]
_INPUT_FEATURES = [*_HISTORY_FEATURES, INPUT_CHECKPOINTS_FEATURE]
_TOOL_FEATURES = [*_INPUT_FEATURES, TOOL_CHECKPOINTS_FEATURE]
_OUTPUT_FEATURES = [*_TOOL_FEATURES, TOOL_OUTPUT_FEATURE]
_FILE_CHANGE_FEATURES = [*_OUTPUT_FEATURES, FILE_CHANGE_FEATURE]
_JOB_FEATURES = [*_FILE_CHANGE_FEATURES, JOB_HISTORY_FEATURE]
_INTERACTION_FEATURES = [*_JOB_FEATURES, INTERACTION_HISTORY_FEATURE]
_GOAL_FEATURES = [*_INTERACTION_FEATURES, GOAL_CHECKPOINT_FEATURE]
_SELECTION_FEATURES = [*_GOAL_FEATURES, SELECTION_FEATURE]
_TASK_BOARD_FEATURES = [*_SELECTION_FEATURES, TASK_BOARD_FEATURE]
_CHILD_THREADS_FEATURES = [*_TASK_BOARD_FEATURES, CHILD_THREADS_FEATURE]
_CHILD_INPUT_FEATURES = [*_CHILD_THREADS_FEATURES, CHILD_INPUT_FEATURE]
_CHILD_TOOL_FEATURES = [*_CHILD_INPUT_FEATURES, CHILD_TOOL_FEATURE]
_CURRENT_FEATURES = [*_CHILD_TOOL_FEATURES, TEAM_BOARD_FEATURE]
_SESSION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_DELIVERY_TARGETS = ("next-turn", "next-step")
_HISTORY_OPERATIONS = ("undo", "clear", "import", "compact")
_TOOL_OUTCOMES = ("succeeded", "failed", "denied", "cancelled")
_TOOL_OUTPUT_PAGE = 4096
_ACTIVE_JOB_STATES = {"queued", "running"}
_INTERACTION_STATES = {
    "pending",
    "allowed_once",
    "allowed_session",
    "denied",
    "answered",
    "cancelled",
    "timeout",
    "unavailable",
    "interrupted",
}
_TERMINAL_JOB_STATES = {
    "succeeded",
    "failed_before_start",
    "failed_running",
    "cancelled_before_start",
    "cancelled_running",
    "interrupted_queued",
    "interrupted_running",
}


@dataclass(frozen=True, slots=True)
class SharedInputReceipt:
    text: str
    status: str
    turn_message_id: str
    turn: int
    history: int = 0
    messages: tuple[dict, ...] = ()


@dataclass(frozen=True, slots=True)
class InterruptedInput:
    id: str
    text: str
    phase: str
    plain_text: bool
    tool_count: int = 0
    unresolved_tools: int = 0


@dataclass(frozen=True, slots=True)
class ChildInputCheckpoint:
    thread_id: str
    input_id: str
    phase: str
    text: str | None
    interrupted: bool = False


@dataclass(frozen=True, slots=True)
class SharedOutput:
    sha256: str
    size: int


class SharedModelSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    provider: str = Field(min_length=1)
    model: str = Field(min_length=1)
    effort: str | None = None


class SharedThreadSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    model: SharedModelSelection | None = None
    agent: str | None = Field(default=None, min_length=1)
    workspace: str | None = None

    @field_validator("workspace")
    @classmethod
    def _absolute_workspace(cls, value: str | None) -> str | None:
        if value is not None and not Path(value).is_absolute():
            raise ValueError("A shared workspace must use an absolute path")
        return value


@dataclass(frozen=True, slots=True)
class SharedStoreVerification:
    sessions: int
    records: int
    objects: int
    pending: int


@dataclass(frozen=True, slots=True)
class SharedSessionEntry:
    session_id: str
    title: str
    workspace: str


@dataclass(frozen=True, slots=True)
class SharedJob:
    id: str
    kind: str
    state: str
    exit_code: int | None = None
    output: SharedOutput | None = None


@dataclass(frozen=True, slots=True)
class SharedInteraction:
    id: str
    kind: str
    subject: str
    state: str


@dataclass(frozen=True, slots=True)
class SharedFileChange:
    path: str
    before_sha256: str | None
    after_sha256: str | None
    diff: SharedOutput


@dataclass(frozen=True, slots=True)
class ToolCheckpoint:
    input_id: str
    execution_id: str
    name: str
    call_id: str
    outcome: str | None = None
    exit_code: int | None = None
    output: SharedOutput | None = None
    change: SharedFileChange | None = None
    thread_id: str = "main"


@dataclass(frozen=True, slots=True)
class ToolTicket:
    thread_id: str
    input_id: str
    execution_id: str


@dataclass(slots=True)
class _PendingInput:
    text: str
    target: str | None
    phase: str
    plain_text: bool
    offset: int
    tools: dict[str, ToolCheckpoint] = field(default_factory=dict)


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
        write_text_atomic(
            root / "store.json",
            _encode(
                {
                    "format": FORMAT,
                    "version": 1,
                    "min_reader": 1,
                    "min_writer": 1,
                    "store_id": uuid4().hex,
                    "features": _CURRENT_FEATURES,
                }
            ),
        )


def upgrade_store(root: Path) -> None:
    if fcntl is None:
        raise ValueError("Shared stores require POSIX file locking")
    path = root / "store.json"
    if not path.is_file():
        raise ValueError("No initialized shared store at this path")
    with _lock_file(root / ".store-init.lock") as descriptor:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        manifest = _read_manifest(root)
        if manifest["features"] != _CURRENT_FEATURES:
            write_text_atomic(path, _encode({**manifest, "features": _CURRENT_FEATURES}))


def _read_manifest(root: Path) -> dict:
    value = json.loads((root / "store.json").read_bytes())
    if (
        not isinstance(value, dict)
        or value.get("format") != FORMAT
        or value.get("version") != 1
        or value.get("min_reader") != 1
        or value.get("min_writer") != 1
        or not isinstance(value.get("store_id"), str)
        or value.get("features")
        not in (
            [TEXT_FEATURE],
            [TEXT_FEATURE, BLOB_FEATURE],
            _INTERACTIVE_FEATURES,
            _HISTORY_FEATURES,
            _INPUT_FEATURES,
            _TOOL_FEATURES,
            _OUTPUT_FEATURES,
            _FILE_CHANGE_FEATURES,
            _JOB_FEATURES,
            _INTERACTION_FEATURES,
            _GOAL_FEATURES,
            _SELECTION_FEATURES,
            _TASK_BOARD_FEATURES,
            _CHILD_THREADS_FEATURES,
            _CHILD_INPUT_FEATURES,
            _CHILD_TOOL_FEATURES,
            _CURRENT_FEATURES,
        )
    ):
        raise ValueError("Unsupported shared XBot data format")
    return value


def read_manifest(root: Path) -> tuple[str, ...]:
    return tuple(_read_manifest(root)["features"])


def blob_path(objects: Path, digest: str) -> Path:
    if not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise ValueError("A shared artifact requires a SHA-256 content identity")
    return objects / digest[:2] / digest


def _read_output_reference(raw) -> SharedOutput:
    if (
        not isinstance(raw, dict)
        or raw.keys() != {"sha256", "size"}
        or not isinstance(raw["sha256"], str)
        or not re.fullmatch(r"[a-f0-9]{64}", raw["sha256"])
        or type(raw["size"]) is not int
        or not 0 <= raw["size"] < 2**63
    ):
        raise ValueError("Invalid shared tool output reference")
    return SharedOutput(raw["sha256"], raw["size"])


def _read_file_change(raw) -> SharedFileChange:
    if not isinstance(raw, dict) or not raw.keys() <= {
        "path",
        "before_sha256",
        "after_sha256",
        "diff",
    }:
        raise ValueError("Invalid shared file change")
    path, before, after = raw.get("path"), raw.get("before_sha256"), raw.get("after_sha256")
    if (
        not isinstance(path, str)
        or any(segment in {"", ".", ".."} for segment in path.split("/"))
        or before == after
        or any(
            value is not None
            and (not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value))
            for value in (before, after)
        )
    ):
        raise ValueError("Invalid shared file change")
    return SharedFileChange(path, before, after, _read_output_reference(raw.get("diff")))


def _published_blob(objects: Path, output: SharedOutput) -> tuple[Path, bool]:
    target = blob_path(objects, output.sha256)
    if target.is_symlink() or (target.exists() and not target.is_file()):
        raise ValueError("Shared artifact paths must be regular files")
    return target, target.is_file() and target.stat().st_size == output.size


async def publish_artifact(
    objects: Path, ref: ArtifactRef, artifacts: ArtifactStorePort
) -> SharedOutput:
    output = SharedOutput(ref.sha256, ref.size)
    target, present = _published_blob(objects, output)
    if not present:
        await artifacts.export_file(ref, target)
    return output


def publish_tool_text(objects: Path, text: str) -> SharedOutput:
    data = text.encode()
    output = SharedOutput(sha256(data).hexdigest(), len(data))
    target, present = _published_blob(objects, output)
    if not present:
        write_bytes_atomic(target, data)
    return output


@contextmanager
def _verified_stream(objects: Path, output: SharedOutput):
    path = blob_path(objects, output.sha256)
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size != output.size:
            raise ValueError("Shared artifact is missing or has the wrong size")
        if file_digest(stream, "sha256").hexdigest() != output.sha256:
            raise ValueError("Shared artifact checksum does not match")
        yield stream


async def open_shared_artifact(
    objects: Path, ref: ArtifactRef, offset: int, limit: int | None
) -> ArtifactPayload:
    if offset < 0 or (limit is not None and limit < 0):
        raise ValueError("Artifact offset and limit must be non-negative")
    output = SharedOutput(ref.sha256, ref.size)
    try:
        _, present = await run_file_io(_published_blob, objects, output)
    except (OSError, ValueError) as error:
        raise OperationError("artifact_not_found", "Referenced artifact is unavailable") from error
    if not present:
        raise OperationError("artifact_not_found", "Referenced artifact is unavailable")
    available = ref.size - min(offset, ref.size)
    size = available if limit is None else min(available, limit)

    async def chunks():
        if size == 0:
            return
        remaining = size
        handle = _verified_stream(objects, output)
        try:
            stream = await run_file_io(handle.__enter__)
            await run_file_io(stream.seek, offset)
            while remaining:
                data = await run_file_io(stream.read, min(remaining, 256 * 1024))
                if not data:
                    break
                remaining -= len(data)
                yield data
        finally:
            handle.__exit__(None, None, None)

    return ArtifactPayload(chunks(), ref.media_type, ref.name, size)


def read_tool_output(objects: Path, output: SharedOutput, offset: int) -> tuple[str, int]:
    if not 0 <= offset <= output.size:
        raise ValueError("Output offset is outside the file")
    with _verified_stream(objects, output) as stream:
        stream.seek(offset)
        data = stream.read(_TOOL_OUTPUT_PAGE + 1)
    end = min(len(data), _TOOL_OUTPUT_PAGE)
    if len(data) > end:
        while end > _TOOL_OUTPUT_PAGE - 4 and data[end] & 0xC0 == 0x80:
            end -= 1
    text = data[:end].decode(errors="replace")
    text = "".join(
        char if char in "\n\t" or ord(char) >= 0x20 and not 0x7F <= ord(char) <= 0x9F else " "
        for char in text
    )
    return text, offset + end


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


def shared_session_catalog(root: Path) -> tuple[SharedSessionEntry, ...]:
    def last_write(identity: str) -> tuple[int | float, str]:
        path = root / "sessions" / identity / "threads" / "main" / "rollout.jsonl"
        try:
            return path.stat().st_mtime_ns, identity
        except OSError:
            return -float("inf"), identity

    identities = sorted(list_sessions(root), key=last_write, reverse=True)
    return tuple(_session_entry(root, identity) for identity in identities)


def _session_entry(root: Path, identity: str) -> SharedSessionEntry:
    directory = root / "sessions" / identity
    try:
        metadata = json.loads((directory / ".catalog.json").read_bytes())
        if isinstance(metadata, dict) and all(
            isinstance(metadata.get(key), str) for key in ("title", "workspace")
        ):
            return SharedSessionEntry(identity, metadata["title"], metadata["workspace"])
    except (OSError, ValueError):
        pass
    # Older stores lack a summary. Read only the recent complete records.
    workspace = ""
    try:
        with (directory / "threads" / "main" / "rollout.jsonl").open("rb") as stream:
            start = max(0, stream.seek(0, os.SEEK_END) - 64 * 1024)
            stream.seek(start)
            lines = stream.read(64 * 1024).split(b"\n")
        for line in reversed(lines[bool(start) : -1]):
            record = json.loads(line)
            payload = record.get("payload", {})
            if record.get("type") == "selection.updated" and not workspace:
                workspace = payload["selection"].get("workspace", "")
            if record.get("type") in {"history.replaced", "turn.committed"}:
                return SharedSessionEntry(
                    identity,
                    payload["workset"].get("title", ""),
                    workspace or payload.get("workspace", ""),
                )
    except (OSError, ValueError, AttributeError, KeyError, TypeError):
        pass
    return SharedSessionEntry(identity, "", workspace)


def check_shared_session_switch(root: Path, identity: str) -> None:
    if len(identity) > 120 or not _SESSION_ID.fullmatch(identity):
        raise ValueError("Invalid shared session ID")
    directory = root / "sessions" / identity
    if directory.is_symlink() or not (directory / "threads" / "main" / "rollout.jsonl").is_file():
        raise ValueError(f"Unknown shared session: {identity}")
    with _verification_lock(root / "locks" / "sessions" / f"{identity}.lock"):
        pass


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
def open_session(root: Path, session_id: str | None, *, create: bool = False):
    """Hold the same writer lock across recovery and publication in either runtime."""
    features = read_manifest(root)
    if fcntl is None:
        raise ValueError("Shared stores require POSIX file locking")
    new = session_id is None or create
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
            if path.exists() or path.is_symlink():
                raise ValueError(f"Shared session already exists: {identity}")
            write_text_atomic(path, _encode({
                "format": 1, "codec": CODEC, "session_id": identity, "thread_id": "main",
                "generation": uuid4().hex,
            }))
        elif not path.is_file():
            raise ValueError(f"Unknown shared session: {identity}")
        objects = root / "blobs" / "sha256" if BLOB_FEATURE in features else None
        with closing(SharedJournalIndex(path)) as index:
            yield SharedSession(root, identity, path, objects, features, index=index)


class SharedSession:
    """Canonical workset and terminal facts held under a session writer lease."""

    def __init__(
        self,
        root: Path,
        identity: str,
        path: Path,
        objects: Path | None,
        features: tuple[str, ...],
        *,
        index: SharedJournalIndex,
        verify_record=None,
    ):
        self.root = root
        self.identity = identity
        self.path = path
        self.objects = objects
        self.sequence = 0
        self.committed_sequence = 0
        self.selection_sequence = 0
        self.child_sequence = 0
        self.selection = SharedThreadSelection()
        self._selection_write_failed = False
        self._catalog_metadata: tuple[str, str] | None = None
        self.workspace = ""
        self.workset: dict | None = None
        self.interactive_inputs = INTERACTIVE_FEATURE in features
        self.history_edits = HISTORY_FEATURE in features
        self.input_checkpoints = INPUT_CHECKPOINTS_FEATURE in features
        self.tool_checkpoints = TOOL_CHECKPOINTS_FEATURE in features
        self.tool_output_references = TOOL_OUTPUT_FEATURE in features
        self.file_change_references = FILE_CHANGE_FEATURE in features
        self.job_history_enabled = JOB_HISTORY_FEATURE in features
        self.interaction_history_enabled = INTERACTION_HISTORY_FEATURE in features
        self.goal_checkpoint_enabled = GOAL_CHECKPOINT_FEATURE in features
        self.selection_enabled = SELECTION_FEATURE in features
        self.task_board = SharedTaskBoard() if TASK_BOARD_FEATURE in features else None
        team_boards = TeamBoards(identity) if TEAM_BOARD_FEATURE in features else None
        self._team_boards = team_boards
        self.teams = (
            SharedTeams(identity, team_boards.teams.get, team_boards.named, team_boards.visible,
                        team_boards.read, team_boards.receipts.get, self.record_team_change,
                        self._accepted_team_input)
            if team_boards is not None else None
        )
        self.child_threads_enabled = CHILD_THREADS_FEATURE in features
        self.children: dict[str, tuple[str, str, dict]] = {}
        self._index = index
        self._index_failed = False
        self.child_input_enabled = CHILD_INPUT_FEATURE in features
        self.child_tool_enabled = CHILD_TOOL_FEATURE in features
        self._child_pending: dict[tuple[str, str], ChildInputCheckpoint] = {}
        self._child_started: dict[str, str] = {}
        self._child_tools: dict[tuple[str, str], dict[str, ToolCheckpoint]] = {}
        self._child_interrupted: deque[ChildInputCheckpoint] = deque(maxlen=50)
        self.recovered_child_inputs = 0
        self.goal_checkpoint: GoalCheckpoint | None = None
        self.has_goal_checkpoint = False
        self._pending_interactions: dict[str, SharedInteraction] = {}
        self._interaction_history: deque[SharedInteraction] = deque(maxlen=50)
        self._active_jobs: dict[str, SharedJob] = {}
        self._finished_jobs: deque[SharedJob] = deque(maxlen=50)
        self._pending: dict[str, _PendingInput] = {}
        self._started_input: str | None = None
        self._tool_recovery: deque[ToolCheckpoint] = deque(maxlen=50)
        self._tool_history: deque[ToolCheckpoint] = deque(maxlen=50)
        self._file_changes: deque[ToolCheckpoint] = deque(maxlen=50)
        self._recovery_drafts: dict[str, tuple[int, str]] = {}
        self._turns = 0
        if verify_record is None:
            self._recover()
        else:
            self._scan(repair_tail=False, verify_record=verify_record)

    def _scan(self, *, repair_tail: bool, verify_record=None) -> None:
        with self.path.open("rb+" if repair_tail else "rb") as stream:
            line = stream.readline()
            if not line.endswith(b"\n"):
                raise ValueError("Invalid shared session header")
            try:
                header = json.loads(line)
            except ValueError as exc:
                raise ValueError("Invalid shared session header") from exc
            if (
                not isinstance(header, dict) or header.get("format") != 1 or header.get("codec") != CODEC
                or header.get("session_id") != self.identity or header.get("thread_id") != "main"
            ):
                raise ValueError("Invalid shared session header")
            if not isinstance(header.get("generation"), str) or not header["generation"]:
                raise ValueError("Invalid shared session header generation")
            for line_number, line in enumerate(iter(stream.readline, b""), start=2):
                if not line.endswith(b"\n"):
                    if not repair_tail:
                        raise ValueError(f"Line {line_number}: incomplete journal tail")
                    stream.truncate(stream.tell() - len(line))
                    stream.flush()
                    os.fsync(stream.fileno())
                    break
                try:
                    record = json.loads(line)
                    self._apply(record, stream.tell() - len(line))
                    if verify_record is not None:
                        verify_record(record)
                except (ValueError, TypeError, KeyError, OverflowError) as exc:
                    raise ValueError(f"Line {line_number}: {exc}") from exc

    def _recover(self) -> None:
        self._scan(repair_tail=True)
        self.interrupted = tuple(
            InterruptedInput(
                identity,
                item.text,
                item.phase,
                item.plain_text,
                len(item.tools),
                sum(tool.outcome is None for tool in item.tools.values()),
            )
            for identity, item in self._pending.items()
        )
        self.interrupted_inputs = tuple(item.id for item in self.interrupted)
        for item in self.interrupted:
            self.finish(item.id, "interrupted")
        self.recovered_child_inputs = len(self._child_pending)
        for thread_id, input_id in tuple(self._child_pending):
            self.record_child_input(thread_id, input_id, "interrupted")
        self.interrupted_jobs = len(self._active_jobs)
        for job in sorted(self._active_jobs.values(), key=lambda item: item.id):
            self.record_job(SharedJob(job.id, job.kind, f"interrupted_{job.state}"))
        self.interrupted_interactions = len(self._pending_interactions)
        for identity in sorted(self._pending_interactions):
            self.finish_interaction(identity, "interrupted")

    def _check_accept(self, input_id: str, target: str | None) -> None:
        if (not input_id.strip(" \t\r\n") or input_id in self._pending
                or (self._pending and not self.interactive_inputs)):
            raise ValueError("Shared session has conflicting pending inputs")
        if target is not None and (not self.interactive_inputs or target not in _DELIVERY_TARGETS):
            raise ValueError("Invalid shared input target")

    def _check_completion(self, input_ids: tuple[str, ...]) -> None:
        if (
            not input_ids or (len(input_ids) > 1 and not self.interactive_inputs)
            or any(not isinstance(input_id, str) or input_id not in self._pending for input_id in input_ids)
            or len(set(input_ids)) != len(input_ids)
        ):
            raise ValueError("A shared session termination requires distinct accepted inputs")

    def pending(self, input_id: str) -> bool:
        return input_id in self._pending

    def pending_inputs(self) -> tuple[str, ...]:
        return tuple(self._pending)

    def has_live_work(self) -> bool:
        return bool(
            self._pending or self._child_pending or self._active_jobs or self._pending_interactions
        )

    def _record_terminal(self, input_id: str, offset: int) -> None:
        self._index.finish_main(input_id, offset, self._turns)
        del self._pending[input_id]
        if self._started_input == input_id:
            self._started_input = next(
                (identity for identity, item in self._pending.items() if item.phase == "started"),
                None,
            )

    def input_receipt(self, input_id: str) -> SharedInputReceipt | None:
        location = self._index.main_input(input_id)
        if location is None or location[1] is None:
            return None
        accepted, terminal, turn = location
        with self.path.open("rb") as stream:
            stream.seek(accepted)
            text = json.loads(stream.readline())["payload"]["text"]
            stream.seek(terminal)
            record = json.loads(stream.readline())
        payload = record["payload"]
        if record["type"] == "turn.committed":
            messages = tuple(payload["workset"]["messages"])
            return SharedInputReceipt(
                text,
                "completed",
                payload["input_id"],
                turn,
                payload["prefix"] + len(messages),
                messages,
            )
        return SharedInputReceipt(text, payload["status"], input_id, turn)

    def recovery_drafts(self) -> tuple[tuple[str, str], ...]:
        return tuple(
            (identity, preview)
            for identity, (_, preview) in reversed(self._recovery_drafts.items())
        )

    def read_recovery_draft(self, identity: str) -> str | None:
        entry = self._recovery_drafts.get(identity)
        if entry is None:
            return None
        offset, _ = entry
        with self.path.open("rb") as stream:
            stream.seek(offset)
            record = json.loads(stream.readline())
        field = "replacement_text" if record["type"] == "input.updated" else "text"
        return record["payload"][field]

    def _apply(self, record: dict, offset: int) -> None:
        if not isinstance(record, dict) or record.get("format") != 1 or record.get("seq") != self.sequence + 1:
            raise ValueError("Shared session sequence is corrupt")
        payload = record.get("payload")
        kind = record.get("type")
        if not isinstance(payload, dict):
            raise ValueError("Invalid shared session input record")
        if kind == "selection.updated":
            if not self.selection_enabled or set(payload) != {"selection"}:
                raise ValueError("Shared thread selection is unavailable or invalid")
            self.selection = SharedThreadSelection.model_validate(payload["selection"])
            if (
                self.selection.model is None
                and self.selection.agent is None
                and self.selection.workspace is None
            ):
                raise ValueError("Shared thread selection is empty")
            if self.selection.workspace:
                self.workspace = self.selection.workspace
            self.sequence += 1
            self.selection_sequence = self.sequence
            return
        if kind == "goal.updated":
            self.goal_checkpoint = self._read_goal_checkpoint(payload)
            self.has_goal_checkpoint = True
            self.sequence += 1
            return
        if kind == "task.changed":
            self._read_task_change(payload).apply(
                TaskBoardChange.model_validate(payload["task_change"])
            )
            self.sequence += 1
            return
        if kind == "teams.changed":
            change = self._read_team_change(payload)
            self._team_boards.apply(change)
            self.sequence += 1
            return
        if kind == "child.saved":
            identity, parent, agent, workset, prefix, inputs = self._read_child(payload)
            previous = self.children.get(identity)
            previous_count = len(previous[2]["messages"]) if previous else 0
            messages = self._index.replace(
                identity, prefix, previous_count, workset["messages"], offset,
            )
            self.children[identity] = (parent, agent, {**workset, "messages": messages})
            for input_id in inputs:
                self._finish_child_input((identity, input_id), recover_tools=False)
            self.sequence += 1
            self.child_sequence = self.sequence
            return
        if kind == "child.input":
            key, state, text = self._read_child_input(payload)
            previous = self._child_pending.get(key)
            if state in {"queued", "started"}:
                self._child_pending[key] = ChildInputCheckpoint(
                    *key, state, previous.text if state == "started" else text
                )
                if state == "started":
                    self._child_started.setdefault(key[0], key[1])
            else:
                if state == "interrupted":
                    self._child_interrupted.append(replace(previous, interrupted=True))
                self._finish_child_input(key, recover_tools=state != "discarded")
            self.sequence += 1
            return
        if kind == "interaction.updated":
            item = self._interaction_update(payload)
            if item.state == "pending":
                self._pending_interactions[item.id] = item
            else:
                del self._pending_interactions[item.id]
                self._interaction_history.append(item)
            self.sequence += 1
            return
        if kind == "job.updated":
            job = self._job_update(payload)
            if job.state in _ACTIVE_JOB_STATES:
                self._active_jobs[job.id] = job
            else:
                del self._active_jobs[job.id]
                self._finished_jobs.append(job)
            self.sequence += 1
            return
        if kind == "history.replaced":
            self._check_history_edit(payload.get("operation"))
            self._install_history(payload, record["seq"])
            self.sequence += 1
            return
        if not isinstance(payload.get("input_id"), str):
            raise ValueError("Invalid shared session input record")
        input_id = payload["input_id"]
        if kind == "input.accepted":
            self._check_accept(input_id, payload.get("target"))
            if self._index.main_input(input_id) is not None:
                raise ValueError("Input identity was already accepted in this session")
            checkpointed = payload.get("checkpointed", False)
            if (
                not isinstance(payload.get("text"), str)
                or not isinstance(checkpointed, bool)
                or (checkpointed and (not self.input_checkpoints or not payload.get("target")))
            ):
                raise ValueError("Invalid shared input checkpoint")
            self._pending[input_id] = _PendingInput(
                payload["text"],
                payload.get("target"),
                "queued" if checkpointed else "unknown",
                payload.get("plain_text") is True,
                offset,
            )
            self._index.accept_main(input_id, offset)
        elif kind in {"input.started", "input.updated"}:
            self._check_checkpoint(input_id)
            item = self._pending[input_id]
            if kind == "input.started":
                if payload.get("started") is not True:
                    raise ValueError("Invalid shared input checkpoint")
                item.phase = "started"
                if self._started_input is None:
                    self._started_input = input_id
            else:
                text, target = payload.get("replacement_text"), payload.get("target")
                if not isinstance(text, str) or target not in _DELIVERY_TARGETS:
                    raise ValueError("Invalid shared input update")
                item.text, item.target = text, target
                item.offset = offset
                if "plain_text" in payload:
                    if not isinstance(payload["plain_text"], bool):
                        raise ValueError("Invalid shared input update")
                    item.plain_text = payload["plain_text"]
        elif kind in {"tool.dispatched", "tool.finished"}:
            checkpoint = self._tool_checkpoint(kind, input_id, payload)
            if checkpoint.thread_id == "main":
                tools = self._pending[input_id].tools
            else:
                tools = self._child_tools.setdefault((checkpoint.thread_id, input_id), {})
            tools[checkpoint.execution_id] = checkpoint
            if kind == "tool.finished":
                self._tool_history.append(checkpoint)
            if checkpoint.change is not None:
                self._file_changes.append(checkpoint)
        elif kind == "turn.committed":
            group = payload.get("input_ids")
            if group is None:
                group = [input_id]
            elif (not self.interactive_inputs or not isinstance(group, list)
                    or len(group) < 2 or group[0] != input_id):
                raise ValueError("Invalid shared turn input group")
            self._check_completion(tuple(group))
            self._install_history(payload, record["seq"])
            self._turns += 1
            for identity in group:
                self._record_terminal(identity, offset)
        elif kind == "input.ended":
            self._check_completion((input_id,))
            item = self._pending[input_id]
            if payload.get("status") in {"interrupted", "failed", "cancelled"}:
                self._tool_recovery.extend(item.tools.values())
            if (
                payload.get("status") == "interrupted"
                and item.phase == "queued"
                and item.plain_text
            ):
                preview = " ".join(item.text.split())
                preview = "".join(char for char in preview if char.isprintable())
                if preview:
                    self._recovery_drafts[input_id] = item.offset, preview[:80]
            self._record_terminal(input_id, offset)
        else:
            raise ValueError("Unknown event in the shared session")
        self.sequence += 1

    def _check_history_edit(self, operation: str | None) -> None:
        if not self.history_edits:
            raise ValueError(
                "Enable shared history editing with xbot session upgrade --data-dir PATH"
            )
        if operation not in _HISTORY_OPERATIONS:
            raise ValueError("Unknown shared history edit")

    def _validate_history(self, payload: dict) -> None:
        previous = self.workset["messages"] if self.workset is not None else []
        prefix = payload.get("prefix")
        if type(prefix) is not int or not 0 <= prefix <= len(previous):
            raise ValueError("Shared history prefix is invalid")
        incoming = payload.get("workset")
        if (
            not isinstance(incoming, dict)
            or incoming.get("format") != "xbot.session-workset"
            or incoming.get("version") != 1
            or not isinstance(incoming.get("messages"), list)
            or incoming.get("source_session") != self.identity
            or incoming.get("source_thread") != "main"
            or not isinstance(payload.get("workspace"), str)
        ):
            raise ValueError("Invalid shared session workset")

    def _install_history(self, payload: dict, sequence: int) -> None:
        self._validate_history(payload)
        incoming = payload["workset"]
        previous = self.workset["messages"] if self.workset is not None else []
        del previous[payload["prefix"] :]
        previous.extend(incoming["messages"])
        self.workset = {**incoming, "messages": previous}
        self.workspace = payload["workspace"]
        self.committed_sequence = sequence

    def _append(self, kind: str, input_id: str | None, payload: dict) -> None:
        if self._index_failed:
            raise OperationError("shared_index_failed", "Reopen the shared session to rebuild its index.")
        if kind == "job.updated":
            self._job_update(payload)
        if kind == "interaction.updated":
            self._interaction_update(payload)
        if kind == "goal.updated":
            self._read_goal_checkpoint(payload)
        if kind == "task.changed":
            self._read_task_change(payload).validate(
                TaskBoardChange.model_validate(payload["task_change"])
            )
        if kind == "teams.changed":
            self._read_team_change(payload)
        if kind == "child.saved":
            self._read_child(payload)
        if kind == "child.input":
            self._read_child_input(payload)
        if input_id is not None:
            payload = {"input_id": input_id, **payload}
            if kind in {"tool.dispatched", "tool.finished"}:
                self._tool_checkpoint(kind, input_id, payload)
        record = {
            "format": 1,
            "seq": self.sequence + 1,
            "id": uuid4().hex,
            "type": kind,
            "at": time(),
            "payload": payload,
        }
        with self.path.open("ab") as stream:
            offset = stream.tell()
            stream.write(_encode(record).encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        try:
            self._apply(record, offset)
        except sqlite3.Error as exc:
            self._index_failed = True
            raise OperationError(
                "shared_index_failed", "The record was saved. Reopen the shared session to rebuild its index.",
            ) from exc
        if kind in {"selection.updated", "turn.committed", "history.replaced"}:
            self._publish_catalog()

    def _publish_catalog(self) -> None:
        title = (self.workset or {}).get("title", "")
        metadata = (title, self.workspace)
        if metadata == self._catalog_metadata:
            return
        try:
            write_text_atomic(
                self.path.parents[2] / ".catalog.json",
                _encode({"title": title, "workspace": self.workspace}),
            )
        except OSError:
            return  # Listing can fall back to the journal after a failed cache update.
        self._catalog_metadata = metadata

    def accept(
        self,
        text: str,
        projection: str,
        runtime: str,
        *,
        input_id: str | None = None,
        target: str | None = None,
        plain_text: bool = False,
    ) -> str:
        input_id = f"input-{uuid4().hex}" if input_id is None else input_id
        self._check_accept(input_id, target)
        if self._index.main_input(input_id) is not None:
            raise OperationError(
                "input_id_conflict", "Input identity was already accepted in this session"
            )
        payload = {"text": text, "runtime": runtime, "projection": projection}
        if target is not None:
            payload["target"] = target
            if self.input_checkpoints:
                payload["checkpointed"] = True
                if plain_text:
                    payload["plain_text"] = True
        self._append("input.accepted", input_id, payload)
        return input_id

    def _check_checkpoint(self, input_id: str) -> None:
        item = self._pending.get(input_id)
        if not self.input_checkpoints or item is None or item.phase != "queued":
            raise ValueError("Shared input checkpoint requires a queued input")

    def start_input(self, input_id: str) -> None:
        item = self._pending.get(input_id)
        if item is not None and item.phase == "queued":
            self._append("input.started", input_id, {"started": True})

    def _tool_checkpoint(self, event: str, input_id: str, payload: dict) -> ToolCheckpoint:
        thread_id = payload.get("thread_id", "main")
        if "thread_id" in payload and (
            not self.child_tool_enabled or not isinstance(thread_id, str) or thread_id == "main"
        ):
            raise ValueError("Invalid shared tool thread")
        if thread_id == "main":
            item = self._pending.get(input_id)
            tools = item.tools if item is not None else {}
        else:
            key = thread_id, input_id
            item = self._child_pending.get(key)
            tools = self._child_tools.get(key, {})
        execution_id = payload.get("execution_id")
        if not self.tool_checkpoints or item is None or item.phase != "started":
            raise ValueError("A tool checkpoint requires a started shared input")
        if not isinstance(execution_id, str) or not execution_id:
            raise ValueError("Invalid shared tool execution identity")
        if event == "tool.dispatched":
            name, call_id = payload.get("name"), payload.get("call_id")
            if (
                execution_id in tools
                or not isinstance(name, str)
                or not name
                or not isinstance(call_id, str)
                or not call_id
            ):
                raise ValueError("Invalid shared tool dispatch")
            return ToolCheckpoint(input_id, execution_id, name, call_id, thread_id=thread_id)
        prior = tools.get(execution_id)
        outcome, exit_code = payload.get("outcome"), payload.get("exit_code")
        if (
            prior is None
            or prior.outcome is not None
            or outcome not in _TOOL_OUTCOMES
            or (
                exit_code is not None
                and (type(exit_code) is not int or not -(2**31) <= exit_code < 2**31)
            )
        ):
            raise ValueError("Invalid shared tool completion")
        output = None
        if "output" in payload:
            if not self.tool_output_references or outcome not in {"succeeded", "failed"}:
                raise ValueError("Invalid shared tool output reference")
            output = _read_output_reference(payload["output"])
        change = None
        if "change" in payload:
            if not self.file_change_references or outcome != "succeeded":
                raise ValueError("Invalid shared file change")
            change = _read_file_change(payload["change"])
        return replace(prior, outcome=outcome, exit_code=exit_code, output=output, change=change)

    def begin_tool(self, name: str, call_id: str, *, thread_id: str = "main") -> ToolTicket | None:
        if not self.tool_checkpoints or (thread_id != "main" and not self.child_tool_enabled):
            return None
        input_id = (
            self._started_input if thread_id == "main" else self._child_started.get(thread_id)
        )
        if input_id is None:
            return None
        execution_id = uuid4().hex
        payload = {"execution_id": execution_id, "name": name, "call_id": call_id}
        if thread_id != "main":
            payload["thread_id"] = thread_id
        self._append(
            "tool.dispatched",
            input_id,
            payload,
        )
        return ToolTicket(thread_id, input_id, execution_id)

    def finish_tool(
        self,
        ticket: ToolTicket,
        outcome: str,
        exit_code: int | None,
        output: SharedOutput | None = None,
        change: SharedFileChange | None = None,
    ) -> None:
        if ticket.thread_id == "main" and ticket.input_id not in self._pending:
            return
        if ticket.thread_id != "main" and not self.child_pending(ticket.thread_id, ticket.input_id):
            return
        payload = {"execution_id": ticket.execution_id, "outcome": outcome}
        if ticket.thread_id != "main":
            payload["thread_id"] = ticket.thread_id
        if exit_code is not None:
            payload["exit_code"] = exit_code
        if output is not None:
            payload["output"] = {"sha256": output.sha256, "size": output.size}
        if change is not None:
            payload["change"] = {
                "path": change.path,
                "before_sha256": change.before_sha256,
                "after_sha256": change.after_sha256,
                "diff": {"sha256": change.diff.sha256, "size": change.diff.size},
            }
        self._append("tool.finished", ticket.input_id, payload)

    def tool_recovery(self, thread_id: str | None = None) -> tuple[ToolCheckpoint, ...]:
        return tuple(
            tool
            for tool in reversed(self._tool_recovery)
            if thread_id is None or tool.thread_id == thread_id
        )

    def tool_history(self) -> tuple[ToolCheckpoint, ...]:
        return tuple(reversed(self._tool_history))

    def file_changes(self) -> tuple[ToolCheckpoint, ...]:
        return tuple(reversed(self._file_changes))

    def _job_update(self, payload: dict) -> SharedJob:
        identity, kind, state = payload.get("job_id"), payload.get("kind"), payload.get("state")
        exit_code = payload.get("exit_code")
        if (
            not self.job_history_enabled
            or not isinstance(identity, str)
            or not identity
            or not isinstance(kind, str)
            or not kind
            or not isinstance(state, str)
            or state not in _ACTIVE_JOB_STATES | _TERMINAL_JOB_STATES
            or (
                exit_code is not None
                and (type(exit_code) is not int or not -(2**31) <= exit_code < 2**31)
            )
            or (state in _ACTIVE_JOB_STATES and ("output" in payload or exit_code is not None))
        ):
            raise ValueError("Invalid shared job update")
        prior = self._active_jobs.get(identity)
        if prior is None:
            if state != "queued" or any(job.id == identity for job in self._finished_jobs):
                raise ValueError("A shared job must be queued before advancing")
        elif (
            prior.kind != kind
            or state == "queued"
            or prior.state == state
            or (state.startswith("interrupted_") and state != f"interrupted_{prior.state}")
        ):
            raise ValueError("Invalid shared job transition")
        output = _read_output_reference(payload["output"]) if "output" in payload else None
        return SharedJob(identity, kind, state, exit_code, output)

    def record_job(self, job: SharedJob) -> None:
        payload = {"job_id": job.id, "kind": job.kind, "state": job.state}
        if job.exit_code is not None:
            payload["exit_code"] = job.exit_code
        if job.output is not None:
            payload["output"] = {"sha256": job.output.sha256, "size": job.output.size}
        self._append("job.updated", None, payload)

    def job_history(self) -> tuple[SharedJob, ...]:
        return (
            *sorted(self._active_jobs.values(), key=lambda job: job.id),
            *reversed(self._finished_jobs),
        )

    def _interaction_update(self, payload: dict) -> SharedInteraction:
        identity, kind, subject, state = (
            payload.get(key) for key in ("interaction_id", "kind", "subject", "state")
        )
        if (
            not self.interaction_history_enabled
            or not all(
                isinstance(value, str) and value for value in (identity, kind, subject, state)
            )
            or kind not in {"permission", "question"}
            or state not in _INTERACTION_STATES
            or (kind == "permission" and state == "answered")
            or (kind == "question" and state in {"allowed_once", "allowed_session", "denied"})
        ):
            raise ValueError("Invalid shared interaction update")
        prior = self._pending_interactions.get(identity)
        if state == "pending":
            if prior is not None or any(item.id == identity for item in self._interaction_history):
                raise ValueError("Shared interaction is already recorded")
        elif prior is None or prior.kind != kind or prior.subject != subject:
            raise ValueError("Shared interaction has no matching pending request")
        return SharedInteraction(identity, kind, subject, state)

    def start_interaction(self, identity: str, kind: str, subject: str) -> None:
        self._append(
            "interaction.updated",
            None,
            {
                "interaction_id": identity,
                "kind": kind,
                "subject": subject,
                "state": "pending",
            },
        )

    def finish_interaction(self, identity: str, state: str) -> None:
        if (prior := self._pending_interactions.get(identity)) is not None:
            self._append(
                "interaction.updated",
                None,
                {
                    "interaction_id": identity,
                    "kind": prior.kind,
                    "subject": prior.subject,
                    "state": state,
                },
            )

    def interaction_history(self) -> tuple[SharedInteraction, ...]:
        return (*self._pending_interactions.values(), *reversed(self._interaction_history))

    def _read_goal_checkpoint(self, payload: dict) -> GoalCheckpoint | None:
        if not self.goal_checkpoint_enabled or set(payload) != {"goal"}:
            raise ValueError("Invalid shared goal record")
        document = payload["goal"]
        return None if document is None else GoalCheckpoint.model_validate(document)

    def save_goal_checkpoint(self, goal: GoalCheckpoint | None) -> None:
        if self.has_goal_checkpoint and self.goal_checkpoint == goal:
            return
        self._append(
            "goal.updated",
            None,
            {
                "goal": goal.model_dump(mode="json", exclude_none=True)
                if goal is not None
                else None,
            },
        )

    def _read_task_change(self, payload: dict) -> SharedTaskBoard:
        if self.task_board is None or set(payload) != {"task_change"}:
            raise ValueError("Invalid shared task board record")
        return self.task_board

    def record_task_change(self, change: TaskBoardChange) -> None:
        self._append(
            "task.changed",
            None,
            {"task_change": change.model_dump(mode="json", by_alias=True, exclude_none=True)},
        )

    def _read_team_change(self, payload: dict) -> TeamChange:
        if self._team_boards is None or set(payload) != {"team_change"}:
            raise ValueError("Invalid shared team board record")
        change = TeamChange.model_validate(payload["team_change"])
        if change.team is not None and any(
            member != "main" and member not in self.children for member in change.team.members
        ):
            raise ValueError("Shared team member is not a saved thread")
        self._team_boards.validate(change)
        return change

    def record_team_change(self, change: TeamChange) -> None:
        self._append("teams.changed", None, {"team_change": change.model_dump(mode="json", exclude_none=True)})

    def _accepted_team_input(self, thread_id: str, input_id: str) -> bool:
        if thread_id == "main":
            return self._index.main_input(input_id) is not None
        identity = thread_id, input_id
        return identity in self._child_pending or self._index.completed(identity)

    def _read_child(self, payload: dict):
        required = {"parent_thread_id", "agent", "workset", "prefix"}
        optional = {"inputs"} if self.child_input_enabled else set()
        if not self.child_threads_enabled or not required <= set(payload) <= required | optional:
            raise ValueError("Invalid shared child record")
        document = WorksetDocument.model_validate(payload["workset"])
        identity = document.source_thread
        parent, agent, prefix = payload["parent_thread_id"], payload["agent"], payload["prefix"]
        if (
            document.source_session != self.identity
            or identity == "main"
            or len(identity) > 120
            or not _SESSION_ID.fullmatch(identity)
            or not isinstance(parent, str)
            or identity == parent
            or (parent != "main" and parent not in self.children)
            or not isinstance(agent, str)
            or not agent
            or type(prefix) is not int
            or prefix < 0
        ):
            raise ValueError("Invalid shared child thread identity or parent")
        known = self.children.get(identity)
        if (known is not None and known[0] != parent) or prefix > (
            len(known[2]["messages"]) if known else 0
        ):
            raise ValueError("Invalid shared child history prefix or parent change")
        inputs = payload.get("inputs", [])
        if (
            not isinstance(inputs, list)
            or any(
                not isinstance(item, str)
                or (pending := self._child_pending.get((identity, item))) is None
                or pending.phase != "started"
                for item in inputs
            )
            or len(inputs) != len(set(inputs))
        ):
            raise ValueError("Invalid shared child input completion")
        return identity, parent, agent, payload["workset"], prefix, inputs

    def save_child(
        self, parent: str, agent: str, workset: dict, inputs: tuple[str, ...] = ()
    ) -> None:
        known = self.children.get(workset["source_thread"])
        previous = known[2]["messages"] if known else ()
        incoming = workset["messages"]
        prefix = 0
        for old, new in zip(previous, incoming):
            if old != new:
                break
            prefix += 1
        if (
            not inputs and known and known[:2] == (parent, agent)
            and prefix == len(previous) == len(incoming)
            and {**known[2], "messages": incoming} == workset
        ):
            return
        self._append(
            "child.saved",
            None,
            {
                "parent_thread_id": parent,
                "agent": agent,
                "workset": {**workset, "messages": incoming[prefix:]},
                "prefix": prefix,
                **({"inputs": list(inputs)} if inputs else {}),
            },
        )

    def _read_child_input(self, payload: dict):
        required = {"thread_id", "child_input_id", "state"}
        if not self.child_input_enabled or not required <= set(payload) <= required | {
            "draft_text"
        }:
            raise ValueError("Invalid shared child input record")
        key = payload["thread_id"], payload["child_input_id"]
        state, text = payload["state"], payload.get("draft_text")
        if (
            any(not isinstance(value, str) or not value.strip() for value in (*key, state))
            or key[0] not in self.children
        ):
            raise ValueError("Invalid shared child input identity")
        previous = self._child_pending.get(key)
        if state == "queued" and (previous is None or previous.phase == "queued"):
            if self._index.completed(key):
                raise ValueError("This child input has ended. Submit a new input to continue.")
            if text is None or isinstance(text, str):
                return key, state, text
        elif (
            text is None
            and previous is not None
            and (
                (state == "started" and previous.phase == "queued")
                or state in {"failed", "cancelled", "discarded", "interrupted"}
            )
        ):
            return key, state, text
        raise ValueError("Invalid shared child input transition")

    def record_child_input(
        self, thread_id: str, input_id: str, state: str, text: str | None = None
    ) -> None:
        self._append(
            "child.input",
            None,
            {
                "thread_id": thread_id,
                "child_input_id": input_id,
                "state": state,
                **({"draft_text": text} if text is not None else {}),
            },
        )

    def child_pending(self, thread_id: str, input_id: str) -> bool:
        return (thread_id, input_id) in self._child_pending

    def _finish_child_input(self, key: tuple[str, str], *, recover_tools: bool) -> None:
        del self._child_pending[key]
        self._index.complete(key)
        tools = self._child_tools.pop(key, {})
        if recover_tools:
            self._tool_recovery.extend(tools.values())
        thread_id, input_id = key
        if self._child_started.get(thread_id) == input_id:
            del self._child_started[thread_id]

    def child_input_review(self) -> tuple[ChildInputCheckpoint, ...]:
        return (*self._child_pending.values(), *reversed(self._child_interrupted))

    def update_input(
        self,
        input_id: str,
        *,
        text: str | None = None,
        target: str | None = None,
        plain_text: bool | None = None,
    ) -> None:
        item = self._pending.get(input_id)
        if item is None or item.phase != "queued":
            return
        if target is not None and target not in _DELIVERY_TARGETS:
            raise ValueError("Invalid shared input update")
        updated = {
            "replacement_text": item.text if text is None else text,
            "target": target or item.target,
        }
        if plain_text is not None:
            updated["plain_text"] = plain_text
        self._append("input.updated", input_id, updated)

    def commit(self, input_id: str, workset: dict, workspace: Path) -> None:
        self.commit_turn((input_id,), workset, workspace)

    def commit_turn(self, input_ids: tuple[str, ...], workset: dict, workspace: Path) -> None:
        self._check_completion(input_ids)
        payload = self._history_payload(workset, workspace, reuse_prefix=True)
        if len(input_ids) > 1:
            payload["input_ids"] = list(input_ids)
        self._append("turn.committed", input_ids[0], payload)

    def replace_history(self, operation: str, workset: dict, workspace: Path) -> None:
        self._check_history_edit(operation)
        payload = self._history_payload(workset, workspace, reuse_prefix=operation != "import")
        self._append("history.replaced", None, {"operation": operation, **payload})

    def _history_payload(self, workset: dict, workspace: Path, *, reuse_prefix: bool) -> dict:
        previous = self.workset["messages"] if self.workset is not None else []
        incoming = workset["messages"]
        prefix = 0
        if reuse_prefix:
            for old, new in zip(previous, incoming):
                if old["id"] != new["id"]:
                    break
                prefix += 1
        payload = {
            "prefix": prefix, "workspace": str(workspace),
            "workset": {**workset, "messages": incoming[prefix:]},
        }
        self._validate_history(payload)
        return payload

    def finish(self, input_id: str, status: str) -> None:
        self._check_completion((input_id,))
        self._append("input.ended", input_id, {"status": status})

    def save_selection(
        self,
        *,
        model: SharedModelSelection | None = None,
        agent: str | None = None,
        workspace: str | None = None,
    ) -> None:
        if not self.selection_enabled:
            return
        selected = SharedThreadSelection(
            model=model or self.selection.model,
            agent=agent or self.selection.agent,
            workspace=workspace or self.selection.workspace,
        )
        if selected != self.selection:
            try:
                self._append(
                    "selection.updated", None, {"selection": selected.model_dump(exclude_none=True)}
                )
            except OSError:
                self._selection_write_failed = True
                raise

    def projection(self, runtime: str, *, rebuild: bool = False) -> tuple[Path, bool]:
        directory = self.root / ".native" / runtime / self.identity
        if rebuild:
            return directory / uuid4().hex, False
        try:
            head = json.loads((directory / "head.json").read_bytes())
        except (FileNotFoundError, ValueError):
            head = None
        if isinstance(head, dict) and head.get("seq") == max(
            self.committed_sequence, self.selection_sequence, self.child_sequence
        ):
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
        if self._selection_write_failed:
            return
        write_text_atomic(
            path.parent / "head.json",
            _encode(
                {
                    "seq": max(
                        self.committed_sequence, self.selection_sequence, self.child_sequence
                    ),
                    "generation": path.name,
                }
            ),
        )


@contextmanager
def _verification_lock(path: Path):
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        yield False  # Archived roots may omit lock files.
        return
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError("The shared store lock must be a regular file")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise OperationError(
                "session_in_use", "Active writer. Close the session and retry."
            ) from exc
        yield True
    finally:
        os.close(descriptor)


def _record_objects(record: dict):
    payload = record["payload"]
    kind = record["type"]
    if kind in {"tool.finished", "job.updated"} and "output" in payload:
        yield _read_output_reference(payload["output"])
    if kind == "tool.finished" and "change" in payload:
        yield _read_file_change(payload["change"]).diff
    if kind in {"turn.committed", "history.replaced", "child.saved"}:
        workset = WorksetDocument.model_validate(payload["workset"])
        for raw in workset.messages:
            message = decode_workset_message(raw)
            for ref in message_artifacts(message):
                yield SharedOutput(ref.sha256, ref.size)


def _verify_session(
    root: Path, identity: str, features: tuple[str, ...], verified: dict[str, int]
) -> SharedSession:
    lock = root / "locks" / "sessions" / f"{identity}.lock"
    directory = root / "sessions" / identity
    journal = directory / "threads" / "main" / "rollout.jsonl"
    objects = root / "blobs" / "sha256" if BLOB_FEATURE in features else None
    event_ids = set()

    def verify_record(record: dict) -> None:
        identity, when = record.get("id"), record.get("at")
        if (
            set(record) != {"format", "seq", "id", "type", "at", "payload"}
            or type(record["format"]) is not int
            or type(record["seq"]) is not int
            or not isinstance(identity, str)
            or not identity
            or identity in event_ids
            or type(when) not in (int, float)
            or not isfinite(when)
        ):
            raise ValueError("Invalid or duplicate shared event identity or envelope")
        event_ids.add(identity)
        for output in _record_objects(record):
            if objects is None:
                raise ValueError("This store does not support referenced content objects")
            if output.sha256 in verified:
                if verified[output.sha256] != output.size:
                    raise ValueError(f"Conflicting sizes for object {output.sha256}")
                continue
            try:
                with _verified_stream(objects, output):
                    pass
            except (OSError, ValueError) as exc:
                raise ValueError(f"Object {output.sha256}: {exc}") from exc
            verified[output.sha256] = output.size

    with _verification_lock(lock) as locked:
        if directory.is_symlink() or journal.is_symlink() or not journal.is_file():
            raise ValueError("Missing or invalid shared session journal")
        before = journal.stat()
        with closing(SharedJournalIndex(journal)) as index:
            state = SharedSession(
                root, identity, journal, objects, features, index=index,
                verify_record=verify_record,
            )
        after = journal.stat()
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
            after.st_dev,
            after.st_ino,
            after.st_size,
            after.st_mtime_ns,
        ) or (not locked and (lock.exists() or lock.is_symlink())):
            raise OperationError(
                "session_in_use",
                "The journal changed during verification. Close the session and retry.",
            )
    return state


def verify_store(root: Path, identity: str | None = None) -> SharedStoreVerification:
    """Check canonical journals and their referenced objects without initializing or recovering them."""
    if fcntl is None:
        raise ValueError("Shared stores require POSIX file locking")
    if not (root / "store.json").is_file():
        raise ValueError("No initialized shared store at this path")
    manifest = _read_manifest(root)
    directory = root / "sessions"
    if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
        raise ValueError("Invalid shared sessions directory")
    if identity is not None:
        if len(identity) > 120 or not _SESSION_ID.fullmatch(identity):
            raise ValueError("Invalid shared session ID")
        identities = [identity]
    else:
        identities = (
            sorted(
                path.name
                for path in directory.iterdir()
                if len(path.name) <= 120
                and _SESSION_ID.fullmatch(path.name)
                and (path.is_dir() or path.is_symlink())
            )
            if directory.is_dir()
            else []
        )
    records = pending = 0
    verified: dict[str, int] = {}
    for session_id in identities:
        try:
            state = _verify_session(root, session_id, tuple(manifest["features"]), verified)
        except OperationError as exc:
            raise OperationError(exc.code, f"Session {session_id}: {exc}") from exc
        except (ValueError, OSError) as exc:
            raise ValueError(f"Session {session_id}: {exc}") from exc
        records += state.sequence
        pending += (
            len(state._pending)
            + len(state._child_pending)
            + len(state._active_jobs)
            + len(state._pending_interactions)
        )
    if _read_manifest(root) != manifest:
        raise OperationError(
            "store_changed", "The store manifest changed during verification. Retry."
        )
    return SharedStoreVerification(len(identities), records, len(verified), pending)
