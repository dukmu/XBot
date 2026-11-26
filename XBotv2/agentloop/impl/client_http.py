"""HTTP routes owned by agentloop."""

from __future__ import annotations
from XBotv2.interactions.api.contracts import CLIENT_EVENTS, InteractionNotPending
from XBotv2.interactions.api.models import Answered
from XBotv2.permissions.api.models import Allowed, Denied
from XBotv2.persistence.api.contracts import PERSISTENCE
from XBotv2.agentloop.api.contracts import AGENT_LOOP, AgentLoopPort, HumanInput, InputPayload, RuntimeInput
from XBotv2.agentloop.api.outputs import ExecutionEnded
from XBotv2.agentloop.api.storage import (
    ARCHIVE,
    SHARED_INPUT_RECEIPTS,
    ConversationArchive,
    ExecutionRecord,
)
from XBotv2.session.api.contracts import THREAD_EVENTS
from XBotv2.agentloop.api.models import InterruptResult
import asyncio
import logging
import math
import uuid
from collections.abc import Awaitable
from pathlib import Path
from traceback import format_exception_only
from typing import AsyncIterator, Literal, Protocol, TypeAlias
from urllib.parse import quote
from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field, JsonValue, model_validator
from xcore.api.context import Context
from XBotv2.protocol.api.http_util import (
    _SSE_RESPONSE,
    error_payload,
    _sse_response,
    HttpServerError,
)
from XBotv2.interactions.api.protocol import (
    InteractionResponse,
    UserInputResponseRequest,
)
from XBotv2.permissions.api.protocol import PermissionResponseRequest
from XBotv2.protocol.api.models import (
    OperationThreadScope,
    ResourceResponse,
    ServerEvent,
    WireModel,
)
from XBotv2.server.api.contracts import contribute_operations, operation
from XBotv2.agentloop.api.protocol import (
    RECOVERY_DRAFTS,
    ReadRecoveryDraft,
    RecoveryDraft,
    RecoveryDraftList,
)
from XBotv2.protocol.api.sse import encode_server_event
from XBotv2.core.api.errors import OperationError
from XBotv2.core.api.domain import Cursor, InboxTarget
from XBotv2.core.api.artifacts import ArtifactRef
from XBotv2.core.api.history import HistoryPage, TrajectoryRead
from XBotv2.core.api.messages import AssistantMessage
from XBotv2.core.api.parts import TextPart
from XBotv2.persistence.api.shared_store import SharedInputReceipt
from XBotv2.session.api.events import MessagePublishedEvent, QueueReplacedEvent
from XBotv2.session.api.contracts import (
    SessionsPort,
    InteractionReceipt,
    OpenedThread,
    OpenSession,
    OpenThread,
    SessionExists,
    SessionEventSubscription,
    SessionEventFrame,
    SessionEventCursorExpired,
    SessionNotFound,
    SessionMode,
    SessionSummary,
    ThreadNotActive,
    ThreadSummary,
)
from XBotv2.agentloop.api.models import (
    HistoryMutation,
    PendingInputData,
    PendingInputUpdate,
    RegenerateMessage,
    SendMessage,
)
from XBotv2.session.api.records import ConversationRecord
from XBotv2.session.api.snapshot import thread_snapshot
from XBotv2.session.api.protocol import (
    OpenSessionRequest,
    ThreadListResponse,
    SessionListResponse,
    WorkspaceEventCursor,
    SessionUpdateRequest,
    OpenThreadRequest,
    UndoRequest,
    RegenerateRequest,
    ForkResponse,
    DeleteSessionResponse,
    PendingInputListResponse,
    PendingInputUpdateRequest,
    MessageRequest,
    InterruptResponse,
    CloseResponse,
    OpenSessionResponse,
)


class SubmittedHuman(HumanInput):
    kind: Literal["human"]
    content: str = ""


class SubmitInputRequest(WireModel):
    scope: OperationThreadScope = OperationThreadScope()
    message_id: str = ""
    input: SubmittedHuman = SubmittedHuman(kind="human")
    delivery: Literal["queue", "steer"] = "queue"
    literal: bool = False


class SubmissionReceipt(WireModel):
    scope: OperationThreadScope
    message_id: str
    target: InboxTarget | Literal["completed"]
    duplicate: bool


class PendingInput(WireModel):
    message_id: str
    target: InboxTarget
    input: InputPayload


class InputState(WireModel):
    scope: OperationThreadScope
    status: Literal["idle", "running"]
    pending_inputs: tuple[PendingInput, ...]
    recovery_notice: str = ""
    running_message_id: str | None = None


class InputProblem(WireModel):
    status: int
    code: str
    message: str
    retryable: bool = False

    def response(self) -> JSONResponse:
        return JSONResponse(self.model_dump(), status_code=self.status)


class WaitInputRequest(WireModel):
    scope: OperationThreadScope = OperationThreadScope()
    message_id: str = ""
    timeout_seconds: float = 0.0


class InputIdentity(WireModel):
    scope: OperationThreadScope = OperationThreadScope()
    message_id: str = ""


class QueueUpdate(InputIdentity):
    operation: Literal["replace", "remove"] = "replace"
    input: SubmittedHuman | None = None
    delivery: Literal["queue", "steer"] | None = None


class InputCancellation(WireModel):
    message_id: str
    cancelled: bool
    status: Literal["idle", "succeeded", "cancelled", "error", "interrupting"]


class InputOutput(WireModel):
    text: str
    turn: int
    history: int
    session_id: str
    thread_id: str
    cancelled: bool = False
    final_text: str | None = None


class InputFailure(WireModel):
    code: str
    message: str


class InputCompletion(WireModel):
    message_id: str
    status: Literal["succeeded", "cancelled", "error"]
    turn_message_id: str
    input: InputPayload
    result: InputOutput | None = None
    error: InputFailure | None = None


class InputOperations:
    def __init__(self, sessions: SessionsPort, archive: ConversationArchive) -> None:
        self.sessions = sessions
        self.archive = archive

    @staticmethod
    async def _validate_artifacts(ctx: Context, payload: HumanInput) -> None:
        for item in (*payload.media, *payload.artifacts):
            if await ctx.artifacts.reference(item.id) != item:
                raise ValueError("Artifact reference does not match the scoped record")

    async def _receipt(
        self, ctx: Context, scope: OperationThreadScope, identity: str
    ) -> SharedInputReceipt | None:
        reader = ctx.get(SHARED_INPUT_RECEIPTS, strict=False)
        if reader is None:
            return None
        return await asyncio.to_thread(reader, scope.session_id, scope.thread_id, identity)

    @staticmethod
    def _receipt_payload(receipt: SharedInputReceipt, identity: str) -> InputPayload:
        message = next((m for m in receipt.messages if m.get("id") == identity), {})
        media = tuple(
            ArtifactRef.model_validate(part["media"])
            for part in message.get("parts", ())
            if part.get("kind") == "media"
        )
        artifacts = tuple(ArtifactRef.model_validate(ref) for ref in message.get("artifacts", ()))
        if message.get("kind") == "runtime_notice":
            return RuntimeInput(
                content=receipt.text,
                source=message["source"],
                event=message["event"],
                media=media,
                artifacts=artifacts,
            )
        return HumanInput(content=receipt.text, media=media, artifacts=artifacts)

    async def _locate(self, scope: OperationThreadScope) -> Context | JSONResponse:
        try:
            return await self.sessions.locate(scope.session_id, scope.thread_id)
        except ThreadNotActive:
            return InputProblem(
                status=409, code="scope_inactive", message="Open the scope in resume mode"
            ).response()
        except (ValueError, SessionNotFound):
            try:
                exists = self.sessions.session_exists(scope.session_id)
            except ValueError:
                exists = False
            return InputProblem(
                status=404,
                code="thread_not_found" if exists else "session_not_found",
                message=scope.thread_id if exists else scope.session_id,
            ).response()

    async def submit(self, request: SubmitInputRequest) -> SubmissionReceipt | JSONResponse:
        ctx = await self._locate(request.scope)
        if isinstance(ctx, JSONResponse):
            return ctx
        payload = request.input
        if not (payload.content or payload.media or payload.artifacts):
            return InputProblem(
                status=400, code="invalid_input", message="Message requires content or media"
            ).response()
        identity = request.message_id.strip(" \t\r\n")
        if identity and (saved := await self._receipt(ctx, request.scope, identity)) is not None:
            if saved.status in {"cancelled", "discarded", "removed"}:
                return InputProblem(status=409, code="input_cancelled", message=identity).response()
            native = None
            if payload.media or payload.artifacts:
                native = await self.archive.execution_for_input(
                    request.scope.session_id, request.scope.thread_id, identity
                )
            if native is None:
                if payload.model_dump() != self._receipt_payload(saved, identity).model_dump():
                    return InputProblem(
                        status=409, code="input_id_conflict", message=identity
                    ).response()
                return SubmissionReceipt(
                    scope=request.scope, message_id=identity, target="completed", duplicate=True
                )
        try:
            await self._validate_artifacts(ctx, payload)
            result = await ctx.require(AGENT_LOOP).send_message(
                payload.content,
                identity,
                delivery=request.delivery,
                media=list(payload.media),
                artifacts=list(payload.artifacts),
            )
        except (KeyError, FileNotFoundError, ValueError) as exc:
            return InputProblem(status=400, code="invalid_input", message=str(exc)).response()
        except OperationError as exc:
            status = (
                409 if exc.code in {"input_id_conflict", "session_closing", "thread_busy"} else 400
            )
            return InputProblem(
                status=status, code=exc.code, message=exc.message, retryable=exc.retryable
            ).response()
        target = result.target
        if result.duplicate and target == "completed":
            sid, tid = request.scope.session_id, request.scope.thread_id
            saved = await self.archive.input_for_id(sid, tid, result.message_id)
            if saved is not None:
                item, state = saved
                execution = await self.archive.execution_for_input(sid, tid, result.message_id)
                if state.status in {"removed", "discarded"} or (
                    execution and execution.status == "cancelled"
                ):
                    return InputProblem(
                        status=409, code="input_cancelled", message=result.message_id
                    ).response()
                if execution and execution.status == "running":
                    target = item.target
        return SubmissionReceipt(
            scope=request.scope,
            message_id=result.message_id,
            target=target,
            duplicate=result.duplicate,
        )

    async def _running_inputs(
        self, runtime: AgentLoopPort, scope: OperationThreadScope
    ) -> tuple[str | None, tuple[str, ...]]:
        if (execution_id := runtime.execution_id) is not None:
            execution = await self.archive.execution_for_turn(
                scope.session_id, scope.thread_id, execution_id
            )
            if execution is not None and runtime.execution_id == execution_id:
                return execution_id, tuple(execution.input_ids)
        return execution_id, ()

    async def inspect(self, scope: OperationThreadScope) -> InputState | JSONResponse:
        ctx = await self._locate(scope)
        if isinstance(ctx, JSONResponse):
            return ctx
        runtime = ctx.require(AGENT_LOOP)
        _, input_ids = await self._running_inputs(runtime, scope)
        items = tuple(
            PendingInput(message_id=item.id, target=item.target, input=item.input)
            for item in runtime.inbox.pending
        )
        return InputState(
            scope=scope,
            status="running" if runtime.busy else "idle",
            pending_inputs=items,
            running_message_id=input_ids[0] if input_ids else None,
        )

    async def cancel(self, request: InputIdentity) -> InputCancellation | JSONResponse:
        ctx = await self._locate(request.scope)
        if isinstance(ctx, JSONResponse):
            return ctx
        runtime = ctx.require(AGENT_LOOP)
        identity = request.message_id
        if not identity:
            return InputProblem(
                status=400, code="invalid_request", message="Input identity is required"
            ).response()
        if any(item.id == identity for item in runtime.inbox.pending):
            try:
                await runtime.update_pending_input(identity, "remove")
            except OperationError as error:
                if error.code != "queue_item_not_found":
                    raise
            else:
                return InputCancellation(message_id=identity, cancelled=True, status="cancelled")
        execution, input_ids = await self._running_inputs(runtime, request.scope)
        if identity in input_ids and await runtime.interrupt(expected_execution_id=execution):
            return InputCancellation(message_id=identity, cancelled=True, status="interrupting")
        completion = await self._completion(
            ctx, WaitInputRequest(scope=request.scope, message_id=identity)
        )
        if isinstance(completion, InputCompletion):
            return InputCancellation(
                message_id=identity,
                cancelled=completion.status == "cancelled",
                status=completion.status,
            )
        return InputProblem(status=404, code="input_not_found", message=identity).response()

    async def interrupt(self, scope: OperationThreadScope) -> InputCancellation | JSONResponse:
        ctx = await self._locate(scope)
        if isinstance(ctx, JSONResponse):
            return ctx
        runtime = ctx.require(AGENT_LOOP)
        execution, input_ids = await self._running_inputs(runtime, scope)
        cancelled = execution is not None and await runtime.interrupt(
            expected_execution_id=execution
        )
        return InputCancellation(
            message_id=input_ids[0] if input_ids and cancelled else "",
            cancelled=cancelled,
            status="interrupting" if cancelled else "idle",
        )

    async def update(self, request: QueueUpdate) -> InputState | JSONResponse:
        ctx = await self._locate(request.scope)
        if isinstance(ctx, JSONResponse):
            return ctx
        runtime = ctx.require(AGENT_LOOP)
        try:
            if request.operation == "remove":
                await runtime.update_pending_input(request.message_id, "remove")
            else:
                payload = None
                if request.input is not None:
                    payload = HumanInput.model_validate(request.input.model_dump())
                    await self._validate_artifacts(ctx, payload)
                await runtime.replace_pending_input(request.message_id, payload, request.delivery)
        except OperationError as error:
            if error.code == "queue_item_not_found":
                return InputProblem(
                    status=409, code="input_not_pending", message=request.message_id
                ).response()
            raise
        except (KeyError, FileNotFoundError, ValueError) as error:
            return InputProblem(status=400, code="invalid_input", message=str(error)).response()
        return await self.inspect(request.scope)

    async def wait(self, request: WaitInputRequest) -> InputCompletion | JSONResponse:
        if not math.isfinite(request.timeout_seconds):
            return InputProblem(
                status=400, code="invalid_timeout", message="Wait timeout must be finite"
            ).response()
        if not request.message_id:
            return InputProblem(
                status=400, code="invalid_request", message="Input identity is required"
            ).response()
        ctx = await self._locate(request.scope)
        if isinstance(ctx, JSONResponse):
            return ctx
        duration = request.timeout_seconds if request.timeout_seconds > 0 else None
        try:
            async with asyncio.timeout(duration):
                while True:
                    stream = ctx.require(THREAD_EVENTS).subscribe()
                    try:
                        completion = await self._completion(ctx, request)
                        if completion is not None:
                            return completion
                        async for frame in stream:
                            event = frame.event
                            finished = (
                                isinstance(event, ExecutionEnded)
                                and request.message_id in event.execution.input_ids
                            )
                            if finished or isinstance(event, QueueReplacedEvent):
                                completion = await self._completion(ctx, request)
                                if completion is not None:
                                    return completion
                        return InputProblem(
                            status=503,
                            code="input_unavailable",
                            message="Thread was closed",
                            retryable=True,
                        ).response()
                    except SessionEventCursorExpired:
                        continue
                    finally:
                        await stream.aclose()
        except TimeoutError:
            return InputProblem(
                status=408,
                code="wait_timeout",
                message="Input is still pending or running",
                retryable=True,
            ).response()

    async def _completion(
        self, ctx: Context, request: WaitInputRequest
    ) -> InputCompletion | JSONResponse | None:
        scope = request.scope
        sid, tid, identity = scope.session_id, scope.thread_id, request.message_id
        if (receipt := await self._receipt(ctx, scope, identity)) is not None:
            return self._shared_completion(scope, identity, receipt)
        saved = await self.archive.input_for_id(sid, tid, identity)
        if saved is None:
            return InputProblem(
                status=404, code="input_result_not_found", message=identity
            ).response()
        item, state = saved
        execution = await self.archive.execution_for_input(sid, tid, identity)
        if execution is None or execution.status == "running":
            if state.status in {"removed", "discarded"}:
                return InputCompletion(
                    message_id=identity,
                    status="cancelled",
                    turn_message_id=identity,
                    input=item.input,
                )
            return None
        outcome = {"completed": "succeeded", "cancelled": "cancelled", "failed": "error"}
        result = await self._output(scope, execution) if execution.status == "completed" else None
        return InputCompletion(
            message_id=identity,
            status=outcome[execution.status],
            turn_message_id=execution.input_ids[0],
            input=item.input,
            result=result,
            error=InputFailure(code="engine_error", message="Input failed")
            if execution.status == "failed"
            else None,
        )

    def _shared_completion(
        self, scope: OperationThreadScope, identity: str, receipt: SharedInputReceipt
    ) -> InputCompletion:
        payload = self._receipt_payload(receipt, identity)
        if receipt.status != "completed":
            status = (
                "cancelled" if receipt.status in {"cancelled", "discarded", "removed"} else "error"
            )
            failure = None
            if status == "error":
                failure = (
                    InputFailure(
                        code="input_interrupted",
                        message="Input was interrupted before it completed",
                    )
                    if receipt.status == "interrupted"
                    else InputFailure(code="engine_error", message="Input failed")
                )
            return InputCompletion(
                message_id=identity,
                status=status,
                turn_message_id=receipt.turn_message_id,
                input=payload,
                error=failure,
            )
        reply = []
        final_text = None
        started = False
        for message in receipt.messages:
            if message.get("id") == receipt.turn_message_id:
                started = True
                continue
            if not started or message.get("kind") != "assistant":
                continue
            parts = message.get("parts", ())
            text = "".join(part["text"] for part in parts if part.get("kind") == "text")
            reply.append(text)
            if not any(part.get("kind") == "tool_call" for part in parts):
                final_text = text
        return InputCompletion(
            message_id=identity,
            status="succeeded",
            turn_message_id=receipt.turn_message_id,
            input=payload,
            result=InputOutput(
                text="".join(reply),
                final_text=final_text,
                turn=receipt.turn,
                history=receipt.history,
                session_id=scope.session_id,
                thread_id=scope.thread_id,
            ),
        )

    async def _output(self, scope: OperationThreadScope, execution: ExecutionRecord) -> InputOutput:
        sid, tid = scope.session_id, scope.thread_id
        text = None
        if execution.final_message_id:
            assistant = await self.archive.message(sid, tid, execution.final_message_id)
            if isinstance(assistant, AssistantMessage):
                text = "".join(part.text for part in assistant.parts if isinstance(part, TextPart))
        return InputOutput(
            text=text or "",
            final_text=text,
            session_id=sid,
            thread_id=tid,
            turn=await self.archive.turn_count(sid, tid),
            history=await self.archive.message_count(sid, tid),
        )


async def mount_input_operations(ctx: Context) -> None:
    owner = InputOperations(ctx.sessions, ctx.require(ARCHIVE))

    async def list_recovery(scope: OperationThreadScope) -> RecoveryDraftList:
        source = ctx.get(RECOVERY_DRAFTS, strict=False)
        return source.list(scope) if source is not None else RecoveryDraftList()

    async def read_recovery(request: ReadRecoveryDraft) -> RecoveryDraft:
        source = ctx.get(RECOVERY_DRAFTS, strict=False)
        if source is None:
            return RecoveryDraft(message_id=request.message_id)
        return await asyncio.to_thread(source.read, request)

    await contribute_operations(
        ctx,
        operation(
            "agentloop", "agent.input.submit", "agent.input", 3, SubmitInputRequest, owner.submit
        ),
        operation(
            "agentloop",
            "agent.input.inspect",
            "agent.input.state",
            2,
            OperationThreadScope,
            owner.inspect,
        ),
        operation("agentloop", "agent.input.wait", "agent.input", 3, WaitInputRequest, owner.wait),
        operation("agentloop", "agent.input.cancel", "agent.input", 3, InputIdentity, owner.cancel),
        operation("agentloop", "agent.input.update", "agent.input", 3, QueueUpdate, owner.update),
        operation(
            "agentloop", "agent.input.interrupt", "agent.input", 3, OperationThreadScope, owner.interrupt
        ),
        operation(
            "agentloop",
            "agent.input.recovery.list",
            "agent.input.recovery",
            1,
            OperationThreadScope,
            list_recovery,
        ),
        operation(
            "agentloop",
            "agent.input.recovery.read",
            "agent.input.recovery",
            1,
            ReadRecoveryDraft,
            read_recovery,
        ),
    )


def build_router(*, sessions):
    router = APIRouter()

    @router.post(
        "/sessions/{session_id}/threads/{thread_id}/history/clear",
        operation_id="clear_thread_history",
    )
    async def clear_thread_history(
        session_id: str,
        thread_id: str,
        history_limit: int | None = Query(default=None, ge=1, le=500),
    ) -> HistoryMutation:
        scope = await sessions.locate(session_id, thread_id)
        return await scope.require(AGENT_LOOP).clear_history(
            history_limit=history_limit
        )

    @router.post(
        "/sessions/{session_id}/threads/{thread_id}/history/undo",
        operation_id="undo_thread_history",
    )
    async def undo_thread_history(
        session_id: str,
        thread_id: str,
        payload: UndoRequest,
    ) -> HistoryMutation:
        scope = await sessions.locate(session_id, thread_id)
        return await scope.require(AGENT_LOOP).undo_history(
            payload.count, history_limit=payload.history_limit
        )

    @router.post(
        "/sessions/{session_id}/threads/{thread_id}/history/regenerate",
        operation_id="regenerate_message",
        status_code=202,
        responses={
            202: {
                "description": "Command accepted; events are delivered on the session stream."
            }
        },
    )
    async def regenerate_message_endpoint(
        session_id: str,
        thread_id: str,
        payload: RegenerateRequest,
    ) -> Response:
        request_id = payload.request_id.strip() or f"req-{uuid.uuid4().hex}"
        await (
            (await sessions.locate(session_id, thread_id))
            .require(AGENT_LOOP)
            .regenerate(request_id)
        )
        return Response(status_code=202)

    @router.post(
        "/sessions/{session_id}/threads/{thread_id}/messages",
        operation_id="send_message",
        status_code=202,
        responses={
            202: {
                "description": "Command accepted; events are delivered on the session stream."
            }
        },
    )
    async def post_message(
        session_id: str,
        thread_id: str,
        payload: MessageRequest,
    ) -> Response:
        content = payload.content
        client_request_id = payload.request_id.strip() or f"req-{uuid.uuid4().hex}"
        message = SendMessage(
            session_id=session_id,
            thread_id=thread_id,
            content=content,
            request_id=client_request_id,
            delivery=payload.delivery,
            media=tuple(payload.media),
            attachments=tuple(payload.attachments),
        )
        try:
            await (
                (await sessions.locate(message.session_id, message.thread_id))
                .require(AGENT_LOOP)
                .submit_message(message)
            )
        except ValueError as exc:
            raise HttpServerError("invalid_request", str(exc), status=400) from exc
        return Response(status_code=202)

    @router.get(
        "/sessions/{session_id}/threads/{thread_id}/queue",
        operation_id="list_pending_inputs",
    )
    async def list_pending_inputs_endpoint(
        session_id: str,
        thread_id: str,
    ) -> PendingInputListResponse:
        items = (
            (await sessions.locate(session_id, thread_id))
            .require(AGENT_LOOP)
            .pending_inputs()
        )
        return PendingInputListResponse(
            session_id=session_id,
            thread_id=thread_id,
            items=list(items),
        )

    @router.patch(
        "/sessions/{session_id}/threads/{thread_id}/queue/{message_id}",
        operation_id="update_pending_input",
    )
    async def update_pending_input_endpoint(
        session_id: str,
        thread_id: str,
        message_id: str,
        payload: PendingInputUpdateRequest,
    ) -> PendingInputListResponse:
        try:
            items = (
                await (await sessions.locate(session_id, thread_id))
                .require(AGENT_LOOP)
                .update_pending_input(message_id, payload.action, payload.content)
            )
        except OperationError as exc:
            raise HttpServerError(exc.code, exc.message, status=404) from exc
        return PendingInputListResponse(
            session_id=session_id,
            thread_id=thread_id,
            items=list(items),
        )

    @router.post(
        "/sessions/{session_id}/threads/{thread_id}/interrupt",
        operation_id="interrupt_thread",
    )
    async def interrupt_session(
        session_id: str,
        thread_id: str,
    ) -> InterruptResponse:
        result = InterruptResult(
            cancelled=await (await sessions.locate(session_id, thread_id))
            .require(AGENT_LOOP)
            .interrupt()
        )
        if not result.cancelled:
            # No running turn to cancel — treat as no-op success so
            # the TUI can press ESC any time without a 4xx.
            return InterruptResponse(
                session_id=session_id,
                thread_id=thread_id,
                status="idle",
                cancelled=False,
            )
        return InterruptResponse(
            session_id=session_id,
            thread_id=thread_id,
            status="interrupting",
            cancelled=True,
        )

    return router
