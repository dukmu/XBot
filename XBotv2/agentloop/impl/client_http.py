"""HTTP routes owned by agentloop."""

from __future__ import annotations

import asyncio
import math
import uuid
from typing import Literal

from fastapi import APIRouter, Query
from fastapi.responses import JSONResponse, Response
from xcore.api.context import Context

from XBotv2.agentloop.api.contracts import AGENT_LOOP, LIST_TOOLS, AgentLoopPort, HumanInput, InputPayload
from XBotv2.agentloop.api.models import HistoryMutation, SendMessage
from XBotv2.agentloop.api.outputs import ExecutionEnded
from XBotv2.agentloop.api.protocol import (
    ReadRecoveryDraft,
    RecoveryDraft,
    RecoveryDraftList,
    RecoveryDraftSummary,
    ToolInfo,
    ToolListResponse,
)
from XBotv2.agentloop.api.storage import ARCHIVE, ConversationArchive, InputProgress
from XBotv2.core.api.domain import InboxTarget
from XBotv2.core.api.errors import OperationError
from XBotv2.core.api.messages import AssistantMessage
from XBotv2.core.api.parts import TextPart
from XBotv2.core.api.operations import EmptyRequest
from XBotv2.protocol.api.http_util import HttpServerError
from XBotv2.protocol.api.models import OperationThreadScope, WireModel
from XBotv2.server.api.contracts import contribute_operations, operation
from XBotv2.session.api.contracts import (
    THREAD_EVENTS,
    SessionEventCursorExpired,
    SessionNotFound,
    SessionsPort,
    ThreadNotActive,
)
from XBotv2.session.api.events import QueueReplacedEvent
from XBotv2.session.api.protocol import (
    InterruptResponse,
    MessageRequest,
    PendingInputListResponse,
    PendingInputUpdateRequest,
    RegenerateRequest,
    UndoRequest,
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


def _problem(
    status: int, code: str, message: str, *, retryable: bool = False,
) -> JSONResponse:
    return JSONResponse(
        {"status": status, "code": code, "message": message, "retryable": retryable},
        status_code=status,
    )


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


_COMPLETED_STATUSES = {
    "completed": "succeeded", "cancelled": "cancelled",
    "failed": "error", "interrupted": "error",
}
_EXECUTION_ERRORS = {
    "failed": ("engine_error", "Input failed"),
    "interrupted": ("execution_interrupted", "The service stopped during this turn"),
}


def _terminal_status(progress: InputProgress):
    if progress.status == "pending":
        return None
    if progress.execution_status in _COMPLETED_STATUSES:
        return _COMPLETED_STATUSES[progress.execution_status]
    if progress.status in {"removed", "discarded"}:
        return "cancelled"
    return None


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

    async def _locate(self, scope: OperationThreadScope) -> Context | JSONResponse:
        try:
            return await self.sessions.locate(scope.session_id, scope.thread_id)
        except ThreadNotActive:
            return _problem(
                status=409, code="scope_inactive", message="Open the scope in resume mode"
            )
        except (ValueError, SessionNotFound):
            try:
                exists = self.sessions.session_exists(scope.session_id)
            except ValueError:
                exists = False
            return _problem(
                status=404,
                code="thread_not_found" if exists else "session_not_found",
                message=scope.thread_id if exists else scope.session_id,
            )

    async def submit(self, request: SubmitInputRequest) -> SubmissionReceipt | JSONResponse:
        ctx = await self._locate(request.scope)
        if isinstance(ctx, JSONResponse):
            return ctx
        payload = request.input
        if not (payload.content or payload.media or payload.artifacts):
            return _problem(
                status=400, code="invalid_input", message="Message requires content or media"
            )
        identity = request.message_id.strip(" \t\r\n")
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
            return _problem(status=400, code="invalid_input", message=str(exc))
        except OperationError as exc:
            status = (
                409 if exc.code in {"input_id_conflict", "session_closing", "thread_busy"} else 400
            )
            return _problem(
                status=status, code=exc.code, message=exc.message, retryable=exc.retryable
            )
        target = result.target
        if result.duplicate and target == "completed":
            sid, tid = request.scope.session_id, request.scope.thread_id
            progress = await self.archive.input_progress(sid, tid, result.message_id)
            if progress is not None:
                if progress.status in {"removed", "discarded"} or (
                    progress.execution_status == "cancelled"
                ):
                    return _problem(
                        status=409, code="input_cancelled", message=result.message_id
                    )
                if progress.execution_status == "running":
                    target = progress.target
        return SubmissionReceipt(
            scope=request.scope,
            message_id=result.message_id,
            target=target,
            duplicate=result.duplicate,
        )

    async def inspect(self, scope: OperationThreadScope) -> InputState | JSONResponse:
        ctx = await self._locate(scope)
        if isinstance(ctx, JSONResponse):
            return ctx
        return self._input_state(ctx.require(AGENT_LOOP), scope)

    @staticmethod
    def _input_state(runtime: AgentLoopPort, scope: OperationThreadScope) -> InputState:
        input_ids = runtime.running_input_ids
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
            return _problem(
                status=400, code="invalid_request", message="Input identity is required"
            )
        if runtime.inbox.get_pending(identity) is not None:
            try:
                await runtime.update_pending_input(identity, "remove")
            except OperationError as error:
                if error.code != "queue_item_not_found":
                    raise
            else:
                return InputCancellation(message_id=identity, cancelled=True, status="cancelled")
        if identity in runtime.running_input_ids and await runtime.interrupt(
            expected_execution_id=runtime.execution_id
        ):
            return InputCancellation(message_id=identity, cancelled=True, status="interrupting")
        progress = await self.archive.input_progress(
            request.scope.session_id, request.scope.thread_id, identity,
        )
        if progress is not None and (status := _terminal_status(progress)) is not None:
            return InputCancellation(
                message_id=identity, cancelled=status == "cancelled", status=status,
            )
        return _problem(status=404, code="input_not_found", message=identity)

    async def interrupt(self, scope: OperationThreadScope) -> InputCancellation | JSONResponse:
        ctx = await self._locate(scope)
        if isinstance(ctx, JSONResponse):
            return ctx
        runtime = ctx.require(AGENT_LOOP)
        execution, input_ids = runtime.execution_id, runtime.running_input_ids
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
                payload = request.input
                if payload is not None:
                    await self._validate_artifacts(ctx, payload)
                await runtime.replace_pending_input(request.message_id, payload, request.delivery)
        except OperationError as error:
            if error.code == "queue_item_not_found":
                return _problem(
                    status=409, code="input_not_pending", message=request.message_id
                )
            raise
        except (KeyError, FileNotFoundError, ValueError) as error:
            return _problem(status=400, code="invalid_input", message=str(error))
        return self._input_state(runtime, request.scope)

    async def wait(self, request: WaitInputRequest) -> InputCompletion | JSONResponse:
        if not math.isfinite(request.timeout_seconds) or request.timeout_seconds < 0:
            return _problem(
                status=400, code="invalid_timeout", message="Wait timeout must be finite and non-negative"
            )
        if not request.message_id:
            return _problem(
                status=400, code="invalid_request", message="Input identity is required"
            )
        ctx = await self._locate(request.scope)
        if isinstance(ctx, JSONResponse):
            return ctx
        duration = request.timeout_seconds if request.timeout_seconds > 0 else None
        try:
            async with asyncio.timeout(duration):
                while True:
                    stream = ctx.require(THREAD_EVENTS).subscribe()
                    try:
                        completion = await self._completion(request.scope, request.message_id)
                        if completion is not None:
                            return completion
                        async for frame in stream:
                            event = frame.event
                            finished = (
                                isinstance(event, ExecutionEnded)
                                and request.message_id in event.execution.input_ids
                            )
                            if finished or isinstance(event, QueueReplacedEvent):
                                completion = await self._completion(request.scope, request.message_id)
                                if completion is not None:
                                    return completion
                        return _problem(
                            status=503,
                            code="input_unavailable",
                            message="Thread was closed",
                            retryable=True,
                        )
                    except SessionEventCursorExpired:
                        continue
                    finally:
                        await stream.aclose()
        except TimeoutError:
            return _problem(
                status=408,
                code="wait_timeout",
                message="Input is still pending or running",
                retryable=True,
            )

    async def _completion(
        self, scope: OperationThreadScope, identity: str
    ) -> InputCompletion | JSONResponse | None:
        sid, tid = scope.session_id, scope.thread_id
        progress = await self.archive.input_progress(sid, tid, identity)
        status = _terminal_status(progress) if progress is not None else None
        if progress is not None and status is None:
            return None
        saved = await self.archive.input_for_id(sid, tid, identity) if progress is not None else None
        if saved is None:
            return _problem(
                status=404, code="input_result_not_found", message=identity
            )
        item, _ = saved
        error = _EXECUTION_ERRORS.get(progress.execution_status)
        return InputCompletion(
            message_id=identity,
            status=status,
            turn_message_id=progress.turn_message_id or identity,
            input=item.input,
            result=await self._output(scope, progress.final_message_id) if status == "succeeded" else None,
            error=InputFailure(code=error[0], message=error[1]) if error is not None else None,
        )

    async def list_recovery(self, scope: OperationThreadScope) -> RecoveryDraftList | JSONResponse:
        ctx = await self._locate(scope)
        if isinstance(ctx, JSONResponse):
            return ctx
        rows = await self.archive.recovery_previews(scope.session_id, scope.thread_id)
        return RecoveryDraftList(items=tuple(
            RecoveryDraftSummary(message_id=identity, preview=preview) for identity, preview in rows
        ))

    async def read_recovery(self, request: ReadRecoveryDraft) -> RecoveryDraft | JSONResponse:
        ctx = await self._locate(request.scope)
        if isinstance(ctx, JSONResponse):
            return ctx
        sid, tid, identity = request.scope.session_id, request.scope.thread_id, request.message_id
        content = await self.archive.recovery_text(sid, tid, identity)
        return RecoveryDraft(message_id=identity, content=content)

    async def _output(self, scope: OperationThreadScope, message_id: str | None) -> InputOutput:
        sid, tid = scope.session_id, scope.thread_id
        assistant, turn, history = await self.archive.execution_output(sid, tid, message_id)
        text = (
            "".join(part.text for part in assistant.parts if isinstance(part, TextPart))
            if isinstance(assistant, AssistantMessage) else None
        )
        return InputOutput(
            text=text or "",
            final_text=text,
            session_id=sid,
            thread_id=tid,
            turn=turn,
            history=history,
        )


async def mount_input_operations(ctx: Context) -> None:
    owner = InputOperations(ctx.sessions, ctx.require(ARCHIVE))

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
            owner.list_recovery,
        ),
        operation(
            "agentloop",
            "agent.input.recovery.read",
            "agent.input.recovery",
            1,
            ReadRecoveryDraft,
            owner.read_recovery,
        ),
    )


def build_router(*, sessions: SessionsPort):
    router = APIRouter()

    @router.get(
        "/sessions/{session_id}/threads/{thread_id}/tools",
        operation_id="list_tools",
    )
    async def list_tools_endpoint(
        session_id: str,
        thread_id: str,
    ) -> ToolListResponse:
        catalog = await (await sessions.locate(session_id, thread_id)).require(AGENT_LOOP).invoke(LIST_TOOLS, EmptyRequest())
        return ToolListResponse(tools=[
            ToolInfo(
                name=tool.name,
                registered_name=tool.registered_name,
                namespace=tool.namespace,
                description=tool.description,
                parameters=tool.parameters,
                timeout_seconds=tool.timeout_seconds,
            )
            for tool in catalog.tools
        ])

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
        scope = await sessions.locate(session_id, thread_id)
        cancelled = await scope.require(AGENT_LOOP).interrupt()
        return InterruptResponse(
            session_id=session_id,
            thread_id=thread_id,
            status="interrupting" if cancelled else "idle",
            cancelled=cancelled,
        )

    return router
