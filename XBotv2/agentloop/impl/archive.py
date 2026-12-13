"""Read the AgentLoop archive without activating a thread."""

import codecs
from bisect import bisect_left, bisect_right
from collections.abc import Iterable
from contextlib import aclosing
from dataclasses import dataclass
from itertools import accumulate
from json import JSONEncoder
import os
from pathlib import Path
from sys import getsizeof

from XBotv2.core.api.tools import failed_text, succeeded_text
from XBotv2.agentloop.api.contracts import HumanInput
from XBotv2.agentloop.api.rollout import ForkProjected
from XBotv2.agentloop.impl.artifacts import ArtifactStore, copy_objects
from XBotv2.agentloop.impl.exchange import export_package, import_package
from XBotv2.agentloop.impl.history_store import (
    session_has_messages,
    sessions_with_messages,
)
from XBotv2.agentloop.impl.inbox import content_digest
from XBotv2.agentloop.impl.storage import MODELS, OWNER, ConversationStore, bind_agentloop
from XBotv2.core.api.artifacts import ArtifactKind, ArtifactRef
from XBotv2.core.api.errors import OperationError
from XBotv2.core.api.file_io import run_file_io, sync_directory
from XBotv2.core.api.history import HistoryCursorInvalid
from XBotv2.core.api.messages import (
    AssistantMessage, CompactionSummaryMessage, HumanInputMessage, RuntimeNoticeMessage, ToolMessage,
)
from XBotv2.core.api.parts import MediaPart, ReasoningPart, TextPart
from XBotv2.core.api.tools import ToolFailed, ToolSucceeded
from XBotv2.core.api.cache import SizedLRU
from XBotv2.persistence.api.contracts import ThreadScope
from XBotv2.persistence.api.copy import copy_models
from XBotv2.session.api.records import DisplayBody, DisplayBodyPage, DisplayRecord
from XBotv2.session.api.storage import CopySession

_BODY_CACHE_BYTES = 64 * 1024 * 1024
_ThreadGeneration = tuple[int, int, int]


def _thread_generation(path: Path) -> _ThreadGeneration | None:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    # Appending to the rollout does not change the directory. Recreating
    # a thread with the same public IDs must not reuse an old body.
    return stat.st_dev, stat.st_ino, stat.st_ctime_ns


@dataclass(frozen=True, slots=True)
class _DisplayField:
    chunks: tuple[str, ...]
    ends: tuple[int, ...]

    @classmethod
    def from_chunks(cls, chunks: Iterable[str]) -> "_DisplayField":
        parts = tuple(chunk for chunk in chunks if chunk)
        return cls(parts, tuple(accumulate(map(len, parts))))

    @property
    def weight(self) -> int:
        return 256 + getsizeof(self.chunks) + getsizeof(self.ends) + sum(
            getsizeof(chunk) for chunk in self.chunks
        ) + len(self.ends) * 32

    def page(self, offset: int, limit: int) -> DisplayBodyPage:
        total = self.ends[-1] if self.ends else 0
        if offset > total:
            raise OperationError("invalid_offset", "Body offset exceeds field length")
        end = min(offset + limit, total)
        parts = []
        if end > offset:
            first, stop = bisect_right(self.ends, offset), bisect_left(self.ends, end) + 1
            for index in range(first, stop):
                start = self.ends[index - 1] if index else 0
                parts.append(self.chunks[index][max(0, offset - start) : end - start])
        return DisplayBodyPage(
            content="".join(parts), offset=offset, total=total,
            next_offset=end if end < total else None,
        )


class ArchiveService:
    def __init__(self, backend, sessions, paths, log_at):
        self.paths = paths
        self.sessions = sessions
        self.domain = bind_agentloop(backend)
        self._log_at = log_at
        self._display_fields: SizedLRU[
            tuple[str, str, str, str, _ThreadGeneration | None, int | None],
            _DisplayField | ArtifactRef,
        ] = SizedLRU(max_items=32, max_weight=_BODY_CACHE_BYTES)

    def discard_display_fields(self, session_id: str) -> None:
        self._display_fields.discard_where(lambda key: key[0] == session_id)

    def _store(self, session_id, thread_id, *, lease=None):
        paths = self.paths.session(session_id).thread(thread_id)
        return ConversationStore(
            self.domain,
            ThreadScope(session_id, thread_id),
            self.sessions.thread_repository(session_id, thread_id),
            self._log_at(paths.rollout_file),
            lease,
        )

    async def _read_store(self, session_id, thread_id):
        store = self._store(session_id, thread_id)
        if await store.journal.needs_replay():
            async with self.sessions.storage_lease(session_id) as lease:
                await self._store(session_id, thread_id, lease=lease).journal.recover()
        return store

    def records_tool(self, info):
        async def archive_records(
            after_seq: int = 0,
            through_seq: int | None = None,
            record_ids: list[str] | None = None,
        ):
            """Attach canonical JSONL records from this conversation as a managed file.

            Sequence selection returns all records after after_seq through a fixed
            confirmed upper bound (inclusive); omit through_seq to capture the
            current durable head. Later writes do not extend the selection.
            Alternatively record_ids takes decimal trajectory positions in caller order,
            including duplicates. Missing IDs fail; an empty selection is an empty
            file. Use read(path="artifact:<artifact_id>") or the attachment's
            absolute path to inspect it. Raw record payloads retain logical refs.
            """
            try:
                ref = await self.record_selection(
                    info.session_id, info.thread_id,
                    after_seq=after_seq, through_seq=through_seq, record_ids=record_ids,
                )
            except ValueError as error:
                return failed_text("archive_selection_invalid", str(error))
            return succeeded_text(
                f"Fixed canonical record selection: {ref.id} ({ref.size} bytes).",
                artifacts=(ref,),
            )

        return archive_records

    async def copy_session(self, event: CopySession) -> None:
        if OWNER not in event.owners:
            return
        source_paths = self.paths.session(event.source_session_id)
        target_paths = self.paths.session(event.target_session_id)
        for thread_id in event.thread_ids:
            source = self._store(event.source_session_id, thread_id, lease=event.source_lease)
            target = self._store(event.target_session_id, thread_id, lease=event.target_lease)
            await source.journal.recover()
            through, _ = await source.journal.committed_position()
            if through:
                await run_file_io(
                    _copy_rollout, source.journal.log, target_paths.thread(thread_id).rollout_file, through,
                )
            await copy_models(source.data, target.data, MODELS)
            await copy_objects(
                source.data, source_paths.thread(thread_id), target_paths.thread(thread_id)
            )
            if through:
                await target.journal.commit(ForkProjected())
        event.completed.add(OWNER)

    async def session_has_messages(self, session_id: str, *, recover: bool = False) -> bool:
        committed = await session_has_messages(self.domain, session_id)
        if committed or not recover:
            return committed
        directory = self.paths.session(session_id).threads_dir
        thread_ids = await run_file_io(
            lambda: tuple(log.parent.name for log in directory.glob("*/rollout.jsonl"))
        )
        for thread_id in thread_ids:
            store = await self._read_store(session_id, thread_id)
            if await store.history.size(transcript=True):
                return True
        return False

    async def sessions_with_messages(self, session_ids: tuple[str, ...]) -> set[str]:
        return await sessions_with_messages(self.domain, session_ids)

    async def execution_for_turn(self, session_id, thread_id, turn_id):
        return await self._store(session_id, thread_id).executions.by_turn(turn_id)

    async def execution_for_input(self, session_id, thread_id, input_id):
        return await self._store(session_id, thread_id).executions.by_input(input_id)

    async def latest_execution(self, session_id, thread_id):
        return await self._store(session_id, thread_id).executions.latest()

    async def pending_wake_ids(self, session_id, thread_id):
        return await self._store(session_id, thread_id).inbox.pending_wake_ids()

    async def recovery_previews(self, session_id, thread_id):
        return await self._store(session_id, thread_id).executions.recovery_previews()

    async def recovery_text(self, session_id, thread_id, input_id) -> str | None:
        store = self._store(session_id, thread_id)
        saved = await store.recovery_input(input_id)
        if saved is None or not isinstance(saved[0].input, HumanInput):
            return None
        item, digest = saved
        if content_digest(item.input.content) == digest:
            return item.input.content or None
        # The original digest identifies the full text after any input projection.
        original = next((ref for ref in item.input.artifacts if ref.sha256 == digest), None)
        if original is None:
            return None
        payload = await self.artifact(session_id, thread_id, original.id)
        async with aclosing(payload.content):
            return b"".join([chunk async for chunk in payload.content]).decode("utf-8")

    async def input_for_id(self, session_id, thread_id, input_id):
        return await self._store(session_id, thread_id).inbox.input_for_id(input_id)

    async def input_progress(self, session_id, thread_id, input_id):
        return await self._store(session_id, thread_id).input_progress(input_id)

    async def execution_output(self, session_id, thread_id, message_id):
        return await self._store(session_id, thread_id).history.execution_output(message_id)

    async def latest_input(self, session_id, thread_id, *, source=None, event=None):
        return await self._store(session_id, thread_id).inbox.latest(source=source, event=event)

    async def message(self, session_id, thread_id, message_id):
        return await self._store(session_id, thread_id).history.message(message_id)

    async def surface(self, session_id, thread_id):
        return await self._store(session_id, thread_id).history.load_surface()

    async def message_count(self, session_id, thread_id):
        return await self._store(session_id, thread_id).history.size(transcript=True)

    async def turn_count(self, session_id, thread_id):
        return await self._store(session_id, thread_id).history.count_turns()

    async def surface_stats(self, session_id, thread_id):
        return await self._store(session_id, thread_id).history.surface_stats()

    async def message_page(
        self, session_id, thread_id, *, cursor=None, limit=160, before_id=None, after_id=None,
        oldest=False,
    ):
        history = (await self._read_store(session_id, thread_id)).history
        try:
            return await history.page_transcript(
                limit=limit or 160, cursor=cursor, before_id=before_id, after_id=after_id,
                oldest=oldest,
            )
        except HistoryCursorInvalid as error:
            raise OperationError("invalid_cursor", str(error)) from error

    async def display_page(
        self, session_id, thread_id, *, cursor=None, limit=160, before_id=None, after_id=None
    ):
        history = (await self._read_store(session_id, thread_id)).history
        try:
            return await history.display_page(
                _display_record,
                limit=limit or 160,
                cursor=cursor,
                before_id=before_id,
                after_id=after_id,
            )
        except HistoryCursorInvalid as error:
            raise OperationError("invalid_cursor", str(error)) from error

    async def display_body(self, session_id, thread_id, message_id, *, field, offset=0, limit=4096):
        thread_root = self.paths.session(session_id).thread(thread_id).root
        generation = await run_file_io(_thread_generation, thread_root)
        history = None
        version = None
        if field == "args" or field.startswith("argument:"):
            # Arguments belong to the preceding call in the current transcript.
            history = (await self._read_store(session_id, thread_id)).history
            version = await history.transcript_version()
        key = session_id, thread_id, message_id, field, generation, version
        source = self._display_fields.get(key)
        if source is None:
            if history is None:
                history = (await self._read_store(session_id, thread_id)).history
            source = await self._display_field(history, message_id, field)
            if generation is not None:
                weight = source.weight if isinstance(source, _DisplayField) else 512
                self._display_fields.put(key, source, weight)
        if isinstance(source, _DisplayField):
            return source.page(offset, limit)
        return await self._artifact_body(session_id, thread_id, source, offset, limit)

    async def _display_field(self, history, message_id, field):
        try:
            message = await history.message(message_id)
        except KeyError as error:
            raise OperationError("message_not_found", "Message is not available in this thread") from error
        if field.startswith("artifact:"):
            identity = field[len("artifact:") :]
            refs = (
                message.outcome.output.artifacts
                if isinstance(message, ToolMessage)
                and isinstance(message.outcome, (ToolSucceeded, ToolFailed))
                else ()
            )
            ref = next(
                (
                    item
                    for item in refs
                    if item.id == identity and item.media_type.lower().startswith("text/")
                ),
                None,
            )
            if ref is None:
                raise OperationError(
                    "field_not_found", "Text artifact is not referenced by this tool result"
                )
            return ref
        args = (
            await history.tool_arguments(message)
            if (field == "args" or field.startswith("argument:")) and isinstance(message, ToolMessage) else None
        )
        chunks = _body_chunks(message, field, args)
        if field == "args":
            chunks = ("".join(chunks),)
        return _DisplayField.from_chunks(chunks)

    async def _artifact_body(self, session_id, thread_id, ref, offset, limit):
        if offset > ref.size:
            raise OperationError("invalid_offset", "Body offset exceeds field length")
        prefix = min(offset, 3)
        artifact = await self.artifact(
            session_id, thread_id, ref.id, offset=offset - prefix, limit=prefix + limit
        )
        data = b"".join([chunk async for chunk in artifact.content])
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        decoder.decode(data[:prefix], final=False)
        content = decoder.decode(data[prefix:], final=offset + len(data) - prefix >= ref.size)
        end = min(offset + limit, ref.size)
        return DisplayBodyPage(
            content=content,
            offset=offset,
            total=ref.size,
            next_offset=end if end < ref.size else None,
        )

    async def trajectory_page(self, session_id, thread_id, *, cursor=None, limit=160, before=None):
        history = (await self._read_store(session_id, thread_id)).history
        try:
            return await history.page_trajectory(limit=limit, cursor=cursor, before=before)
        except HistoryCursorInvalid as error:
            raise OperationError("invalid_cursor", str(error)) from error

    def _artifacts(self, session_id, thread_id):
        store = self._store(session_id, thread_id)
        return ArtifactStore(
            self.paths.session(session_id).thread(thread_id),
            store.data,
            self.sessions.thread_repository(session_id, thread_id),
        )

    async def record_selection(
        self, session_id, thread_id, *, after_seq=0, through_seq=None, record_ids=None
    ):
        positions = None
        if record_ids is not None:
            if after_seq or through_seq is not None:
                raise ValueError("Pass a trajectory range or record IDs.")
            try:
                positions = [int(identity) for identity in record_ids]
            except ValueError as error:
                raise ValueError("Trajectory record IDs are decimal positions.") from error
        history = self._store(session_id, thread_id).history

        async def chunks():
            async for entry in history.records(
                after=after_seq, through=through_seq, positions=positions
            ):
                yield entry.model_dump_json().encode() + b"\n"

        thread = await self.sessions.locate(session_id, thread_id)
        return await thread.artifacts.put_stream(
            ArtifactKind.CONTEXT,
            chunks(),
            media_type="application/x-ndjson",
            name="conversation-records.jsonl",
            suffix=".jsonl",
        )

    async def artifact(self, session_id, thread_id, artifact_id, *, offset=0, limit=None):
        try:
            return await self._artifacts(session_id, thread_id).payload(
                artifact_id, offset=offset, limit=limit,
            )
        except (FileNotFoundError, ValueError) as error:
            raise OperationError(
                "artifact_not_found", "Artifact is not available in this thread"
            ) from error

    async def export_rollout(self, session_id, thread_id, destination):
        return await export_package(self, session_id, thread_id, destination)

    async def import_rollout(self, source, *, workspace_root=None, provider=None):
        return await import_package(self, source, workspace_root, provider)


def _body_chunks(message, field, args) -> Iterable[str]:
    if field == "content" and isinstance(message, (HumanInputMessage, RuntimeNoticeMessage, AssistantMessage)):
        return (part.text for part in message.parts if isinstance(part, TextPart))
    if field == "reasoning" and isinstance(message, AssistantMessage):
        return (part.text for part in message.parts if isinstance(part, ReasoningPart))
    if field == "summary" and isinstance(message, CompactionSummaryMessage):
        return (message.summary,)
    if isinstance(message, ToolMessage):
        if field == "args":
            return JSONEncoder(ensure_ascii=False, indent=2).iterencode(args)
        if field.startswith("argument:"):
            value = (args or {}).get(field.removeprefix("argument:"))
            if isinstance(value, str):
                return (value,)
        if field == "result":
            outcome = message.outcome
            if isinstance(outcome, (ToolSucceeded, ToolFailed)):
                parts = [part.text for part in outcome.output.parts if isinstance(part, TextPart) and part.text]
                if not parts and isinstance(outcome, ToolFailed):
                    return (outcome.error.message,)
                return parts
            return (outcome.reason,)
    raise OperationError("field_not_found", f"Unknown field {field!r}")


def _body_window(chunks: Iterable[str], offset: int, limit: int) -> tuple[str, int]:
    content = []
    total = 0
    for chunk in chunks:
        end = total + len(chunk)
        if end > offset and total < offset + limit:
            content.append(chunk[max(0, offset - total) : offset + limit - total])
        total = end
    return "".join(content), total


def _display_record(message, args=None, turn_end=None):
    tool = message if isinstance(message, ToolMessage) else None
    notice = message if isinstance(message, RuntimeNoticeMessage) else None
    body = message if isinstance(message, (HumanInputMessage, RuntimeNoticeMessage)) else None
    if tool is not None:
        text_fields = tuple(f"argument:{key}" for key in ("command", "patch") if isinstance((args or {}).get(key), str))
        fields = ("args", "result", *text_fields)
        if isinstance(tool.outcome, (ToolSucceeded, ToolFailed)):
            body = tool.outcome.output
    elif isinstance(message, AssistantMessage):
        fields = ("content", "reasoning")
    elif isinstance(message, CompactionSummaryMessage):
        fields = ("summary",)
    else:
        fields = ("content",)
    previews = {}
    for field in fields:
        preview, length = _body_window(_body_chunks(message, field, args), 0, 512)
        previews[field] = DisplayBody(preview=preview, length=length)
    return DisplayRecord(
        kind=message.kind, id=str(message.id), fields=previews, turn_end=turn_end,
        source=notice.source if notice is not None else "",
        event=notice.event if notice is not None else "",
        media=tuple(
            part.artifact for part in body.parts if isinstance(part, MediaPart)
        ) if body is not None else (),
        artifacts=body.artifacts if body is not None else (),
        tool_name=tool.call.name if tool else "",
        call_id=str(tool.call.id) if tool else "",
        outcome=tool.outcome.kind if tool else "",
        duration_ms=tool.timing.duration_ms if tool else 0,
    )


def _copy_rollout(log, destination, through):
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("xb") as output:
        log.copy_prefix(output, through)
        output.flush()
        os.fsync(output.fileno())
    for directory in (destination.parent, destination.parent.parent, destination.parent.parent.parent):
        sync_directory(directory)
