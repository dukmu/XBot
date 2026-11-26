"""Conversation archive business and authorization over the physical backend."""

import json

from XBotv2.agentloop.api.storage import ExecutionRecord, InputRecord
from XBotv2.agentloop.impl.storage import ConversationStore
from XBotv2.agentloop.impl.workset_exchange import (
    workset_artifact,
    workset_page,
    workset_tool_args,
    workset_window,
)
from XBotv2.core.api.artifacts import ArtifactRef
from XBotv2.core.api.errors import OperationError
from XBotv2.core.api.history import HistoryCursorInvalid, HistoryPage
from XBotv2.persistence.api.models import ArtifactPayload
from XBotv2.persistence.api.shared_store import open_shared_artifact
from XBotv2.persistence.api.shared_workset import decode_workset_message


class ArchiveService:
    def __init__(self, backend, sessions):
        self.backend = backend
        self.sessions = sessions
        self._deferred = None

    def bind_deferred_history(self, history):
        self._deferred = history

    async def prepare_history(self, session_id, thread_id):
        if self._deferred is not None:
            await self._deferred.prepare(session_id, thread_id)

    def _workset(self, session_id, thread_id):
        return self._deferred.workset(session_id, thread_id) if self._deferred is not None else None

    def _store(self, session_id, thread_id, *, staged=False):
        repository = (
            self.sessions.bind_thread_repository(session_id, thread_id)
            if staged
            else self.sessions.thread_repository(session_id, thread_id)
        )
        return ConversationStore(self.backend, session_id, thread_id, repository)

    async def flush(self, session_id, thread_id):
        async with self.backend.use(session_id):
            store = self._store(session_id, thread_id)
            async with store.operation():
                return (
                    await store.stream.flush()
                    if await store.has_history()
                    else (0, 0, 0)
                )

    async def copy_state(self, event):
        event.handled.add("agentloop")

    async def finalize_fork(self, event):
        thread = event.thread_id
        store = self._store(event.target_session_id, thread)
        async with store.operation(write=True):
            seq, offset = event.cut
            await store.stream.append(
                "fork_boundary",
                {
                    "source_session": event.source_session_id,
                    "source_stream": thread,
                    "source_seq": seq,
                    "source_offset": offset,
                    "discard_pending": True,
                    "origins": event.origins,
                },
            )

    async def _execution_start(self, session_id, thread_id, record):
        async with self.backend.use(session_id):
            store = self._store(session_id, thread_id)
            async with store.operation(write=True):
                await store.stream.append("execution_started", record.model_dump(mode="json"))

    async def _execution_end(self, session_id, thread_id, record):
        async with self.backend.use(session_id):
            store = self._store(session_id, thread_id)
            async with store.operation(write=True):
                await store.stream.append("execution_ended", record.model_dump(mode="json"))

    async def execution_for_turn(self, session_id, thread_id, turn_id):
        async with self.backend.use(session_id):
            store = self._store(session_id, thread_id)
            if not await store.has_history():
                return None
            async with store.operation():
                rows = await store.sql(lambda sql: sql.execute(
                    "SELECT turn_id,input_ids,status,final_message_id FROM executions WHERE thread_id=? AND turn_id=?", (thread_id, turn_id)))
                if not rows:
                    return None
                turn_id, input_ids, status, final_message_id = rows[0]
                return ExecutionRecord(turn_id=turn_id, input_ids=json.loads(input_ids), status=status, final_message_id=final_message_id)

    async def execution_for_input(self, session_id, thread_id, input_id):
        async with self.backend.use(session_id):
            store = self._store(session_id, thread_id)
            if not await store.has_history():
                return None
            async with store.operation():
                rows = await store.sql(lambda sql: sql.execute(
                    "SELECT e.turn_id,e.input_ids,e.status,e.final_message_id FROM executions e "
                    "JOIN execution_inputs i ON i.thread_id=e.thread_id AND i.turn_id=e.turn_id "
                    "WHERE e.thread_id=? AND i.input_id=? ORDER BY e.order_key DESC LIMIT 1", (thread_id, input_id)))
                if not rows:
                    return None
                turn_id, input_ids, status, final_message_id = rows[0]
                return ExecutionRecord(turn_id=turn_id, input_ids=json.loads(input_ids), status=status, final_message_id=final_message_id)

    async def input_for_id(self, session_id, thread_id, input_id):
        async with self.backend.use(session_id):
            store = self._store(session_id, thread_id)
            if not await store.has_history():
                return None
            async with store.operation():
                rows = await store.sql(
                    lambda sql: sql.execute(
                        "SELECT i.current_record,f.status,f.source,f.event,f.target FROM input_ids i "
                        "JOIN input_facts f ON f.thread_id=i.thread_id AND f.input_id=i.input_id "
                        "WHERE i.thread_id=? AND i.input_id=?",
                        (thread_id, input_id),
                    )
                )
                if not rows:
                    return None
                identity, status, source, event, target = rows[0]
                item = await store.input(identity)
                return item, InputRecord(
                    input_id=input_id, status=status, source=source, event=event, target=target
                )

    async def latest_input(self, session_id, thread_id, *, source=None, event=None):
        async with self.backend.use(session_id):
            store = self._store(session_id, thread_id)
            if not await store.has_history():
                return None
            async with store.operation():
                query = "SELECT input_id,status,source,event,target FROM input_facts WHERE thread_id=?"
                parameters = [thread_id]
                if source is not None:
                    query += " AND source=?"
                    parameters.append(source)
                if event is not None:
                    query += " AND event=?"
                    parameters.append(event)
                query += " ORDER BY order_key DESC LIMIT 1"
                rows = await store.sql(lambda sql: sql.execute(query, parameters))
                if not rows:
                    return None
                input_id, status, source, event, target = rows[0]
                return InputRecord(input_id=input_id, status=status, source=source, event=event, target=target)

    async def latest_execution(self, session_id, thread_id):
        async with self.backend.use(session_id):
            store = self._store(session_id, thread_id)
            if not await store.has_history():
                return None
            async with store.operation():
                rows = await store.sql(lambda sql: sql.execute(
                    "SELECT turn_id,input_ids,status,final_message_id FROM executions WHERE thread_id=? ORDER BY order_key DESC LIMIT 1", (thread_id,)))
                if not rows:
                    return None
                turn_id, input_ids, status, final_message_id = rows[0]
                return ExecutionRecord(turn_id=turn_id, input_ids=json.loads(input_ids), status=status, final_message_id=final_message_id)

    async def message(self, session_id, thread_id, message_id):
        if (workset := self._workset(session_id, thread_id)) is not None:
            position = workset.messages.position(message_id)
            if position is None:
                raise OperationError("message_not_found", "Message not found in this conversation")
            return decode_workset_message(workset.messages[position])
        async with self.backend.use(session_id):
            store = self._store(session_id, thread_id)
            async with store.operation():
                return await store.message(message_id)

    async def surface(self, session_id, thread_id):
        if (workset := self._workset(session_id, thread_id)) is not None:
            return tuple(map(decode_workset_message, workset.messages))
        async with self.backend.use(session_id):
            return await self._store(session_id, thread_id).history.load_surface()

    async def message_count(self, session_id, thread_id):
        if (workset := self._workset(session_id, thread_id)) is not None:
            return len(workset.messages)
        async with self.backend.use(session_id):
            store = self._store(session_id, thread_id)
            if not await store.has_history():
                return 0
            async with store.operation():
                return await store.sql(
                    lambda sql: sql.execute(
                        "SELECT COUNT(*) FROM transcript WHERE thread_id=?",
                        (thread_id,),
                    )[0][0]
                )

    async def turn_count(self, session_id, thread_id):
        if self._deferred is not None:
            summary = await self._deferred.summary(session_id, thread_id)
            if summary is not None:
                return summary[1].turns
        async with self.backend.use(session_id):
            return await self._store(session_id, thread_id).history.count_turns()

    async def surface_stats(self, session_id, thread_id):
        if self._deferred is not None:
            summary = await self._deferred.summary(session_id, thread_id)
            if summary is not None:
                return summary
        async with self.backend.use(session_id):
            return await self._store(session_id, thread_id).history.surface_stats()

    async def message_page(
        self, session_id, thread_id, *, cursor=None, limit=160, before_id=None, after_id=None
    ):
        if (workset := self._workset(session_id, thread_id)) is not None:
            page = self._workset_page(workset, limit, cursor, before_id, after_id)
            messages = tuple(
                decode_workset_message(raw) for raw in workset_window(workset, page.items)
            )
            return HistoryPage(messages, page.older_cursor, page.newer_cursor)
        async with self.backend.use(session_id):
            try:
                return await self._store(session_id, thread_id).history.page_transcript(
                    limit=limit or 160, cursor=cursor, before_id=before_id, after_id=after_id
                )
            except HistoryCursorInvalid as error:
                raise OperationError("invalid_cursor", str(error)) from error

    @staticmethod
    def _workset_page(workset, limit, cursor, before_id, after_id):
        try:
            return workset_page(workset, limit or 160, cursor, before_id, after_id)
        except HistoryCursorInvalid as error:
            raise OperationError("invalid_cursor", str(error)) from error

    async def _display_args(self, store, message):
        from XBotv2.core.api.messages import AssistantMessage
        from XBotv2.core.api.tools import ToolCall

        rows = await store.sql(lambda sql: sql.execute(
            "SELECT owners.assistant_id FROM tool_call_owners owners "
            "JOIN transcript assistant ON assistant.thread_id=owners.thread_id "
            "AND assistant.record_id=owners.assistant_id "
            "JOIN transcript result ON result.thread_id=owners.thread_id "
            "AND result.record_id=? WHERE owners.thread_id=? AND owners.call_id=? "
            "AND assistant.order_key<result.order_key ORDER BY assistant.order_key DESC LIMIT 1",
            (str(message.id), store.thread_id, str(message.call.id)),
        ))
        if not rows:
            raise OperationError("tool_call_not_found", f"No assistant call for {message.call.id}")
        assistant = await store.message(rows[0][0])
        if isinstance(assistant, AssistantMessage):
            for part in assistant.parts:
                if isinstance(part, ToolCall) and part.id == message.call.id:
                    return part.args
        raise OperationError("tool_call_not_found", f"No assistant call for {message.call.id}")

    async def display_page(
        self, session_id, thread_id, *, cursor=None, limit=160, before_id=None, after_id=None
    ):
        from XBotv2.agentloop.impl.display import display_record
        from XBotv2.core.api.messages import ToolMessage

        if (workset := self._workset(session_id, thread_id)) is not None:
            page = self._workset_page(workset, limit, cursor, before_id, after_id)
            records = []
            for index, raw in zip(page.items, workset_window(workset, page.items)):
                message = decode_workset_message(raw)
                args = (
                    workset_tool_args(workset, index, message.call.id)
                    if isinstance(message, ToolMessage)
                    else None
                )
                records.append(display_record(message, args))
            return HistoryPage(tuple(records), page.older_cursor, page.newer_cursor)
        async with self.backend.use(session_id):
            store = self._store(session_id, thread_id)
            try:
                async with store.operation():
                    page = await store.history.page_refs(
                        "transcript", limit or 160, cursor, before_id, after_id
                    )

                    async def project(message):
                        args = (
                            await self._display_args(store, message)
                            if isinstance(message, ToolMessage)
                            else None
                        )
                        return display_record(message, args)

                    records = await store.messages(page.items, project=project)
                    return HistoryPage(tuple(records), page.older_cursor, page.newer_cursor)
            except HistoryCursorInvalid as error:
                raise OperationError("invalid_cursor", str(error)) from error

    async def display_body(self, session_id, thread_id, message_id, *, field, offset=0, limit=4096):
        from XBotv2.core.api.messages import ToolMessage

        if (workset := self._workset(session_id, thread_id)) is not None:
            position = workset.messages.position(message_id)
            if position is None:
                raise OperationError("message_not_found", "Message not found in this conversation")
            message = decode_workset_message(workset.messages[position])
            args = None
            if isinstance(message, ToolMessage) and field == "args":
                args = workset_tool_args(workset, position, message.call.id)
            return await self._display_body(
                session_id, thread_id, message, args, field, offset, limit
            )
        async with self.backend.use(session_id):
            store = self._store(session_id, thread_id)
            async with store.operation():
                message = await store.message(message_id)
                args = (
                    await self._display_args(store, message)
                    if isinstance(message, ToolMessage) and field == "args"
                    else None
                )
                return await self._display_body(
                    session_id, thread_id, message, args, field, offset, limit
                )

    async def _display_body(self, session_id, thread_id, message, args, field, offset, limit):
        import codecs
        from XBotv2.agentloop.impl.display import body_fields
        from XBotv2.core.api.messages import ToolMessage
        from XBotv2.core.api.tools import ToolSucceeded, ToolFailed
        from XBotv2.session.api.records import DisplayBodyPage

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
            if offset > ref.size:
                raise OperationError("invalid_offset", "Body offset exceeds field length")
            prefix = min(offset, 3)
            artifact = await self.artifact(
                session_id, thread_id, identity, offset=offset - prefix, limit=prefix + limit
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
        fields = body_fields(message, args)
        if field not in fields:
            raise OperationError("field_not_found", f"Unknown field {field!r}")
        text = fields[field]
        if offset > len(text):
            raise OperationError("invalid_offset", "Body offset exceeds field length")
        end = min(offset + limit, len(text))
        return DisplayBodyPage(
            content=text[offset:end],
            offset=offset,
            total=len(text),
            next_offset=end if end < len(text) else None,
        )

    async def trajectory_page(
        self, session_id, thread_id, *, cursor=None, limit=160, before=None
    ):
        await self.prepare_history(session_id, thread_id)
        async with self.backend.use(session_id):
            try:
                return await self._store(session_id, thread_id).history.page_trajectory(
                    limit=limit, cursor=cursor, before=before
                )
            except HistoryCursorInvalid as error:
                raise OperationError("invalid_cursor", str(error)) from error

    async def record_selection(
        self, session_id, thread_id, *, after_seq=0, through_seq=None, record_ids=None,
    ):
        """Reference this conversation's fixed canonical JSONL record selection."""
        await self.prepare_history(session_id, thread_id)
        async with self.backend.use(session_id):
            claim = None if self.backend.owns(session_id) else self.backend.acquire(session_id)
            try:
                store = self._store(session_id, thread_id)
                async with store.operation(write=True):
                    await store.stream.flush()
                    ref = await self.backend.artifacts(session_id, thread_id).reference_records(
                        thread_id, after_seq=after_seq, through_seq=through_seq,
                        record_ids=record_ids, name="conversation-records.jsonl",
                    )
                    await store.stream.append("artifact_referenced", {"artifact": ref.model_dump(mode="json")})
                    return ref
            finally:
                if claim is not None:
                    claim.release()

    async def artifact(self, session_id, thread_id, artifact_id, *, offset=0, limit=None):
        if (workset := self._workset(session_id, thread_id)) is not None:
            ref = await workset_artifact(workset, artifact_id)
            if ref is None:
                raise OperationError(
                    "artifact_not_found", "Artifact is not referenced by this conversation"
                )
            return await open_shared_artifact(workset.objects, ref, offset, limit)
        async with self.backend.use(session_id):
            store = self._store(session_id, thread_id)
            metadata = None
            if await store.has_history():
                async with store.operation():
                    rows = await store.sql(
                        lambda sql: sql.execute(
                            "SELECT metadata FROM conversation_artifacts WHERE thread_id=? AND artifact_id=?",
                            (thread_id, artifact_id),
                        )
                    )
                    metadata = rows[0][0] if rows else None
            if metadata is None:
                raise OperationError(
                    "artifact_not_found", "Artifact is not referenced by this conversation"
                )
            ref = ArtifactRef.model_validate_json(metadata)
            artifacts = self.backend.artifacts(session_id, thread_id)
            if not await artifacts.exists(ref):
                raise OperationError("artifact_not_found", "Referenced artifact is missing")
            return ArtifactPayload(
                artifacts.read_chunks(ref, offset=offset, limit=limit),
                ref.media_type,
                ref.name,
                min(ref.size - min(offset, ref.size), limit)
                if limit is not None
                else ref.size - min(offset, ref.size),
            )

    async def export_workset(self, session_id, thread_id, destination):
        from XBotv2.agentloop.impl.workset_exchange import export_workset

        await self.prepare_history(session_id, thread_id)
        async with self.backend.use(session_id):
            await export_workset(self, session_id, thread_id, destination)

    async def read_workset(self, session_id, thread_id, objects=None, *, allow_empty=False):
        from XBotv2.agentloop.impl.workset_exchange import read_workset

        await self.prepare_history(session_id, thread_id)
        async with self.backend.use(session_id):
            document = await read_workset(
                self, session_id, thread_id, objects, allow_empty=allow_empty
            )
            return document.model_dump(mode="json")

    async def install_workset(
        self,
        document,
        workspace,
        provider,
        target_id,
        objects=None,
        *,
        allow_empty=False,
        effort=None,
    ):
        from XBotv2.agentloop.impl.workset_exchange import WorksetDocument, install_workset

        async with self.backend.use():
            return await install_workset(
                self,
                WorksetDocument.model_validate(document),
                workspace,
                provider,
                target_id,
                objects,
                allow_empty=allow_empty,
                effort=effort,
            )

    async def import_workset(self, source, workspace, provider=None):
        from XBotv2.agentloop.impl.workset_exchange import import_workset

        async with self.backend.use():
            return await import_workset(self, source, workspace, provider)

    async def install_child_worksets(self, session_id, workspace, children, objects):
        from XBotv2.agentloop.impl.workset_exchange import install_child_worksets

        await install_child_worksets(self, session_id, workspace, children, objects)

    async def register_child_worksets(self, session_id, workspace, children):
        from XBotv2.agentloop.impl.workset_exchange import register_child_worksets

        await register_child_worksets(self, session_id, workspace, children)

    async def export_rollout(self, session_id, thread_id, destination):
        from XBotv2.agentloop.impl.exchange import export_rollout

        await self.prepare_history(session_id, thread_id)
        async with self.backend.use(session_id):
            return await export_rollout(self, session_id, thread_id, destination)

    async def import_rollout(
        self, source, *, workspace_root=None, artifact_source=None
    ):
        from XBotv2.agentloop.impl.exchange import import_rollout

        async with self.backend.use():
            return await import_rollout(
                self,
                source,
                workspace_root=workspace_root,
                artifact_source=artifact_source,
            )
