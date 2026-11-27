"""Core ReAct loop engine.

The engine runs a 3-node ReAct loop and contains no planning, DAG, skill,
compaction, memory, summary, persistence, or subagent concepts.

Without plugins, the engine implements:
    prepare_context → agent → tools → repeat (ReAct loop)

Each stage dispatches runtime events on the plugin context. Loop events
(before/after context/agent/tools) are short-circuit: the first non-None result
is interpreted by the engine.

Architecture constraint: Engine imports only loop-owned services and core
contracts. Application composition resolves all feature-plugin dependencies.
"""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
import time
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import Any
from XBotv2.agentloop.impl.inbox import AgentInbox
from XBotv2.agentloop.api.rollout import ModelRequested, ModelRequestFailed
from XBotv2.agentloop.impl.request_trace import request_context
from XBotv2.agentloop.api.outputs import (
    AssistantCompleted,
    AssistantReasoningDelta,
    AssistantTextDelta,
    LoopError,
    LoopEvent,
    LoopTurnEnded,
    LoopTurnStarted,
    StartedToolCall,
    ToolCallArgumentsDelta,
    ToolCallsStarted,
    ToolCompleted,
    TurnCancelled,
    TurnFinished,
    UsageObserved,
    is_loop_event,
)
from xcore.api.events import EventDispatch, EventKey
from XBotv2.agentloop.api.events import (
    Events,
    AcceptInput,
    AfterContextBuild,
    AfterModelResponse,
    BeforeContextBuild,
    BeforeModelRequest,
    CompleteTurn as HookCompleteTurn,
    InputAccepted,
    KeepContext,
    KeepContextRequest,
    KeepRequest,
    KeepResponse,
    LoopFailure,
    ModelRequestReady,
    ModelResponseObserved,
    OnModelFailure,
    OnTurnInput,
    PropagateFailure,
    RejectInput,
    ReplaceContext,
    ReplaceContextRequest,
    ReplaceRequest,
    ReplaceResponse,
    RetryRequest,
    SessionLifecycle,
    StateChanged,
    ToolCallsObserved,
    ToolMessageObserved,
    TurnEnded,
    TurnStarted,
    SHORT_CIRCUIT_EVENTS,
)
from XBotv2.agentloop.api.contracts import (
    HumanInput,
    InboxItem,
    RuntimeInput,
    ToolsPort,
)
from XBotv2.agentloop.api.state import LoopState, ThreadExecution
from XBotv2.core.api.domain import (
    InboxTarget,
    MessageId,
    ModelExchange,
    ModelTiming,
    RequestObservation,
    TurnRequest,
    ToolTiming,
)
from XBotv2.agentloop.impl.history import ConversationHistory
from XBotv2.core.api.errors import OperationError
from XBotv2.core.api.messages import (
    AssistantMessage,
    HumanInputMessage,
    RuntimeNoticeMessage,
    ToolMessage,
)
from XBotv2.core.api.parts import MediaPart, ReasoningPart, TextPart
from XBotv2.core.api.provider import (
    ModelRequest,
    ProviderMessage,
    ProviderSystem,
)
from XBotv2.core.api.providers import ProviderFailure
from XBotv2.core.api.stream import (
    ModelCancelled,
    ModelCompleted,
    ModelFailed,
    ModelResponse,
    ToolCallDelta,
    ReasoningDelta,
    TextDelta,
)
from XBotv2.core.api.domain import UserContext
from XBotv2.core.api.runtime_logging import (
    DEFAULT_RUNTIME_LOG,
    RuntimeLog,
    push_log_context,
    reset_log_context,
)
from XBotv2.agentloop.api.context_events import (
    BUILD_CONTEXT,
    CONTEXT_BUILD_INPUTS_READY,
    ContextBuildRequest,
)
from XBotv2.agentloop.api.context import CompiledContext
from XBotv2.core.api.tokens import estimate_request_tokens
from XBotv2.llm.api.contracts import ModelPort
from XBotv2.core.api.tools import (
    Tool,
    ToolCall,
    ToolCallRef,
    CompleteTurn as CompleteTurnDirective,
    ToolCancelled,
    ToolExecution,
    ContinueTurn,
    TurnDirective,
    ToolError,
    ToolFailed,
    ToolOutput,
    ToolOutcome,
    ToolSucceeded,
)


class _Unchanged:
    """Sentinel distinguishing an omitted model replacement from ``None``."""


_UNCHANGED = _Unchanged()


@dataclass(slots=True)
class _TurnStartResult:
    user_input: str
    events: list[LoopEvent]
    proceed: bool


@dataclass(frozen=True, slots=True)
class _ContextReady:
    messages: tuple[ProviderMessage, ...]
    provenance: CompiledContext


@dataclass(frozen=True, slots=True)
class RequestContext:
    provider: str
    model: str
    turn: int
    roles: dict[str, int]
    tools: tuple[str, ...]
    estimated_tokens: int
    context_window: int
    prompt_sources: tuple[str, ...] | None
    compaction_summaries: int | None


@dataclass(frozen=True, slots=True)
class _ContextCompleted:
    event: LoopEvent


_ContextBuildResult = _ContextReady | _ContextCompleted


@dataclass(frozen=True, slots=True)
class _ModelRequestReady:
    request: ModelRequest
    estimated_input_tokens: int


@dataclass(frozen=True, slots=True)
class _ModelRequestRebuild:
    pass


@dataclass(frozen=True, slots=True)
class _ModelRequestCompleted:
    event: LoopEvent


_ModelRequestResult = _ModelRequestReady | _ModelRequestRebuild | _ModelRequestCompleted


@dataclass(frozen=True, slots=True)
class _ToolBatchResult:
    directive: TurnDirective


@dataclass(slots=True)
class _ModelResponseEvent:
    response: ModelResponse
    timing: ModelTiming


class Engine:
    """Core ReAct loop engine.

    No plugin imports. No DAG, skills, or compaction logic.
    All extension behavior comes through runtime events and the tool registry.

    Usage::

        engine = Engine(model_client=..., tools=..., events=..., state=...)
        item = InboxItem(
            target=InboxTarget.NEXT_TURN,
            input=HumanInput(content="list files"),
        )
        async for event in engine.run_turn(item):
            print(event)
    """

    def __init__(
        self,
        *,
        model_client: ModelPort,
        tools: ToolsPort,
        events: EventDispatch,
        state: LoopState,
        user_identity: UserContext,
        memory: str,
        max_iterations: int | None = None,
        max_tool_calls: int | None = None,
        runtime_log: RuntimeLog = DEFAULT_RUNTIME_LOG,
        inbox: AgentInbox,
        artifacts=None,
        record_step: Callable[[ModelRequested | ModelRequestFailed], Awaitable[object]] | None = None,
    ) -> None:
        self.model_client = model_client
        self.tools = tools
        self._events = events
        self.state = state
        self.user_identity = user_identity
        self.memory = memory
        self.max_iterations = max_iterations
        self.max_tool_calls = max_tool_calls
        self._log = runtime_log.bind("agent_loop")
        self.inbox = inbox
        self.artifacts = artifacts
        self._record_step = record_step
        self.latest_context: RequestContext | None = None
        self._request_id: ContextVar[str] = ContextVar(
            f"xbotv2_request_id_{id(self)}",
            default="",
        )

    @property
    def messages(self) -> ConversationHistory:
        return self.state.messages

    @property
    def turn_count(self) -> int:
        return self.state.turn_count

    @turn_count.setter
    def turn_count(self, value: int) -> None:
        self.state.turn_count = value

    @property
    def session(self) -> ThreadExecution:
        return self.state.session

    async def _dispatch(
        self,
        event: EventKey,
        payload: object,
        *,
        short_circuit: bool | None = None,
    ) -> Any:
        """Dispatch one runtime event on the plugin context.

        Short-circuit events use ``ctx.serial``: listeners run in registration
        order and the first non-``None`` typed hook result wins, so later listeners
        do not run. Independent observers of a short-circuit event must
        therefore register with ``prepend=True`` (they never answer) — that
        is the explicit priority contract for these events; observers of
        non-short-circuit events use ``ctx.emit`` and all run.
        """
        if short_circuit is None:
            short_circuit = event in SHORT_CIRCUIT_EVENTS
        if short_circuit:
            return await self._events.serial(event, payload)
        await self._events.emit(event, payload)
        return None

    # ------------------------------------------------------------------
    # Session lifecycle
    # ------------------------------------------------------------------

    async def start_session(self) -> None:
        """Dispatch lifecycle for the already-prepared loop state."""
        if self.state.resumed:
            await self._resume_loaded_state()
            return
        await self._dispatch(
            Events.SESSION_START, SessionLifecycle(), short_circuit=False
        )

    async def _resume_loaded_state(self) -> None:
        await self._close_interrupted_tool_calls(
            ToolFailed(
                error=ToolError(
                    code="session_restarted",
                    message="Tool call did not complete: session_restarted",
                ),
                output=ToolOutput(
                    parts=(
                        TextPart(text="Tool call did not complete: session_restarted."),
                    )
                ),
            )
        )
        await self._dispatch(
            Events.SESSION_RESUME, SessionLifecycle(), short_circuit=False
        )
        await self._publish_state_change()

    async def close_session(self) -> None:
        """Dispatch the loop lifecycle close boundary."""
        await self._dispatch(
            Events.SESSION_CLOSE, SessionLifecycle(), short_circuit=False
        )
        await self._publish_state_change()

    async def _prepare_tool_calls(
        self,
        tool_calls: list[ToolCall],
        *,
        agent_response: ModelResponse | None = None,
    ) -> bool:
        del agent_response
        await self._dispatch(
            Events.TOOL_CALLS_OBSERVED,
            ToolCallsObserved(tuple(tool_calls)),
            short_circuit=False,
        )
        return True

    def _tool_kind(self, name: str) -> str:
        """Read the tool owner's declared model-facing category."""
        tool = self.tools.resolve(name) if name else None
        return tool.kind if tool is not None else "other"

    async def submit_input(
        self, item: InboxItem, *, wake: bool, resources: AsyncExitStack | None = None,
    ) -> bool:
        if self.state.session.status != "active":
            raise OperationError("session_closing", "Thread is closing")
        return await self.inbox.submit(item, wake=wake, resources=resources)

    @property
    def pending_input_count(self) -> int:
        return len(self.inbox)

    @property
    def pending_inputs(self) -> tuple[InboxItem, ...]:
        return tuple(self.inbox.pending)

    async def edit_input(self, message_id: str, content: str) -> InboxItem:
        return await self.inbox.edit(message_id, content)

    async def remove_input(self, message_id: str) -> InboxItem:
        return await self.inbox.remove(message_id)

    async def retarget_input(
        self,
        message_id: str,
        target: InboxTarget,
    ) -> InboxItem:
        return await self.inbox.retarget(message_id, target)

    async def discard_inputs(self) -> None:
        await self.inbox.discard()

    def configure(
        self,
        *,
        model_client: ModelPort | _Unchanged = _UNCHANGED,
        max_iterations: int | None | _Unchanged = _UNCHANGED,
        max_tool_calls: int | None | _Unchanged = _UNCHANGED,
    ) -> None:
        """Replace loop-owned runtime ports without copying effective config."""
        if model_client is not _UNCHANGED:
            self.model_client = model_client
        if max_iterations is not _UNCHANGED:
            self.max_iterations = max_iterations
        if max_tool_calls is not _UNCHANGED:
            self.max_tool_calls = max_tool_calls

    # ------------------------------------------------------------------
    # Turn execution
    # ------------------------------------------------------------------

    async def run_turn(
        self,
        item: InboxItem,
        *,
        request_id: str = "",
        on_claimed=None,
        interactive: bool = True,
    ) -> AsyncIterator[LoopEvent]:
        if item.target is not InboxTarget.NEXT_TURN:
            raise ValueError("A direct turn input must target the next turn")
        if not await self.inbox.submit(item, wake=False):
            return
        async for event in self.run_pending(request_id=request_id, on_claimed=on_claimed, interactive=interactive):
            yield event

    async def run_pending(
        self,
        *,
        request_id: str = "",
        on_claimed=None,
        interactive: bool = True,
    ) -> AsyncIterator[LoopEvent]:
        """Run one turn claimed from the agent-owned inbox."""
        for retry_delay in (0.02, 0.05, None):
            try:
                claimed = await self.inbox.claim_turn()
                break
            except OperationError as error:
                if error.code != "busy" or retry_delay is None:
                    raise
                await asyncio.sleep(retry_delay)
        if not claimed:
            return
        request_token = self._request_id.set(request_id)
        log_token = push_log_context(
            session_id=self.session.session_id,
            thread_id=self.session.thread_id,
            request_id=request_id,
        )
        turn_started = False
        turn_ended = False
        turn_started_at = time.perf_counter()
        outcome = "completed"
        self._log.info(
            "turn.start",
            inputs=len(claimed),
            input_chars=sum(len(item.input.content) for item in claimed),
        )
        try:
            if on_claimed is not None:
                await on_claimed(claimed)
            async for event in self._run_turn_impl(
                claimed, interactive,
            ):
                if event.kind == "turn_started":
                    turn_started = True
                elif event.kind == "turn_ended":
                    turn_ended = True
                    event = event.model_copy(update={
                        "duration_ms": round((time.perf_counter() - turn_started_at) * 1000, 3),
                    })
                yield event
        except asyncio.CancelledError:
            outcome = "cancelled"
            self._log.info("turn.interrupted", turn=self.turn_count)
            interrupted = await self._close_interrupted_tool_calls(
                ToolCancelled(reason="client_interrupt")
            )
            for message, name in interrupted:
                yield ToolCompleted(
                    execution=ToolExecution(
                        message=message,
                        directive=ContinueTurn(),
                    )
                )
            if turn_started and not turn_ended:
                await self._dispatch(
                    Events.TURN_END,
                    TurnEnded(tuple(self.messages), "client_interrupt"),
                    short_circuit=False,
                )
                yield LoopTurnEnded(
                    turn=self.turn_count,
                    outcome=TurnCancelled(reason="client_interrupt"),
                    duration_ms=round((time.perf_counter() - turn_started_at) * 1000, 3),
                )
            raise
        except BaseException as exc:
            outcome = "error"
            self._log.exception(
                "turn.failed",
                turn=self.turn_count,
                error_type=type(exc).__name__,
            )
            failure_ctx = LoopFailure(tuple(self.messages), exc)
            await self._dispatch(
                Events.ON_STOP_FAILURE, failure_ctx, short_circuit=False
            )
            await self._dispatch(Events.ON_ERROR, failure_ctx, short_circuit=False)
            yield LoopError(
                code="engine_error",
                message=str(exc) or type(exc).__name__,
                exception_type=type(exc).__name__,
            )
            if turn_started:
                yield LoopTurnEnded(
                    turn=self.turn_count,
                    outcome=TurnFinished(stop_reason="error"),
                    duration_ms=round((time.perf_counter() - turn_started_at) * 1000, 3),
                )
        finally:
            try:
                await self.inbox.reconcile(
                    {
                        message.id
                        for message in self.messages
                        if isinstance(
                            message, (HumanInputMessage, RuntimeNoticeMessage)
                        )
                    },
                )
                await self._publish_state_change()
            except Exception:
                outcome = "state_error"
                raise
            finally:
                self._request_id.reset(request_token)
                self._log.info(
                    "turn.finish",
                    turn=self.turn_count,
                    outcome=outcome,
                    duration_ms=round(
                        (time.perf_counter() - turn_started_at) * 1000,
                        3,
                    ),
                )
                reset_log_context(log_token)

    async def _run_turn_impl(self, claimed, interactive):
        async with AsyncExitStack() as resources:
            async for event in self._run_turn_with_resources(claimed, resources, interactive):
                yield event

    async def _run_turn_with_resources(
        self,
        claimed: list[InboxItem],
        resources: AsyncExitStack,
        interactive: bool,
    ) -> AsyncIterator[LoopEvent]:
        """Execute one user turn through the ReAct loop.

        Yields event dicts: {"type": str, "data": {...}}
        """
        turn_start = await self._start_claimed_turn(claimed, interactive)
        for event in turn_start.events:
            yield event
        if not turn_start.proceed:
            return
        # 4. ReAct loop
        iteration = 0
        turn_complete = False
        finishing_for: str | None = None
        remaining_calls = self.max_tool_calls
        retrying_iteration = False
        retry_request: ModelRequest | None = None
        model_request: ModelRequest | None = None
        provenance: CompiledContext | None = None
        context_messages: tuple[ProviderMessage, ...] = ()

        while not turn_complete:
            if retrying_iteration:
                retrying_iteration = False
            else:
                if remaining_calls == 0:
                    finishing_for = "max_tool_calls"
                elif self.max_iterations is not None and iteration >= self.max_iterations:
                    finishing_for = "max_iterations"
                else:
                    iteration += 1
            finalizing = finishing_for is not None

            if retry_request is not None:
                if finalizing and retry_request.tools:
                    retry_request = retry_request.model_copy(update={"tools": ()})
                if retry_request is not model_request:
                    model_preparation = await self._observe_model_request(retry_request)
                    if isinstance(model_preparation, _ModelRequestRebuild):
                        retry_request = None
                        retrying_iteration = True
                        continue
                    model_request = model_preparation.request
                    estimated_input_tokens = model_preparation.estimated_input_tokens
                retry_request = None
            else:
                while True:
                    await resources.aclose()
                    context_build = await self._build_turn_context(resources)
                    if isinstance(context_build, _ContextCompleted):
                        yield context_build.event
                        turn_complete = True
                        break
                    context_messages = context_build.messages
                    provenance = context_build.provenance
                    if context_messages is not provenance.messages:
                        provenance = None
                    if finishing_for is not None:
                        notice_at = (
                            1
                            if context_messages and context_messages[0].role == "system"
                            else 0
                        )
                        notice = ProviderSystem(
                            parts=(TextPart(text=self._limit_notice(finishing_for)),)
                        )
                        context_messages = (
                            *context_messages[:notice_at], notice,
                            *context_messages[notice_at:],
                        )
                    model_preparation = await self._prepare_model_request(
                        context_messages, finalizing=finalizing
                    )
                    if isinstance(model_preparation, _ModelRequestCompleted):
                        yield model_preparation.event
                        turn_complete = True
                        break
                    if isinstance(model_preparation, _ModelRequestRebuild):
                        continue
                    model_request = model_preparation.request
                    estimated_input_tokens = model_preparation.estimated_input_tokens
                    break
            if turn_complete:
                break
            request_provenance = provenance
            if request_provenance is not None and (
                len(model_request.messages) != len(context_messages)
                or any(
                    actual is not expected
                    for actual, expected in zip(
                        model_request.messages,
                        context_messages,
                    )
                )
            ):
                request_provenance = None
            route = model_request.selection.route
            self.latest_context = RequestContext(
                route.provider,
                route.model,
                self.turn_count,
                dict(Counter(message.role for message in model_request.messages)),
                tuple(tool.name for tool in model_request.tools),
                estimated_input_tokens,
                model_request.selection.context_window,
                request_provenance.prompt_sources if request_provenance is not None else None,
                request_provenance.compaction_summaries if request_provenance is not None else None,
            )
            response_id = MessageId(f"assistant-{self.turn_count}-{iteration}-{uuid.uuid4().hex}")
            if self._record_step is not None:
                await self._record_step(ModelRequested(
                    turn=self.turn_count,
                    step=max(1, iteration),
                    response_id=response_id,
                    turn_id=self._request_id.get(),
                    selection=model_request.selection,
                    context=request_context(
                        model_request, request_provenance, self.messages.committed_version,
                    ),
                    tools=model_request.tools,
                    estimated_input_tokens=estimated_input_tokens,
                ))
            try:
                response = None
                response_timing = ModelTiming(total_ms=0.0)
                async for model_event in self._stream_model_response(
                    model_request,
                    response_id,
                ):
                    if isinstance(model_event, _ModelResponseEvent):
                        response = model_event.response
                        response_timing = model_event.timing
                    else:
                        yield model_event
                if response is None:
                    raise RuntimeError("LLM stream completed without a response")
            except asyncio.TimeoutError as exc:
                await self._record_failed_step(response_id, exc)
                self._log.error("llm.request.timeout", turn=self.turn_count)
                failure_revision = self.state.history.surface_revision
                recovery = await self._dispatch(
                    Events.MODEL_REQUEST_ERROR,
                    OnModelFailure(model_request, exc, estimated_input_tokens),
                    short_circuit=True,
                )
                if isinstance(recovery, RetryRequest):
                    retry_request = (
                        recovery.request
                        if self.state.history.surface_revision == failure_revision
                        else None
                    )
                    retrying_iteration = True
                    continue
                if isinstance(recovery, HookCompleteTurn):
                    if not is_loop_event(recovery.result):
                        raise TypeError("CompleteTurn result must be a LoopEvent")
                    yield recovery.result
                    turn_complete = True
                    break
                if recovery is not None and not isinstance(recovery, PropagateFailure):
                    raise TypeError(
                        "OnModelFailure must return PropagateFailure, "
                        "RetryRequest, CompleteTurn, or None"
                    )
                raise asyncio.TimeoutError("LLM call timed out") from None
            except Exception as exc:
                await self._record_failed_step(response_id, exc)
                self._log.exception(
                    "llm.request.error",
                    provider=model_request.selection.route.provider,
                    model=model_request.selection.route.model,
                    error_type=type(exc).__name__,
                )
                failure_revision = self.state.history.surface_revision
                recovery = await self._dispatch(
                    Events.MODEL_REQUEST_ERROR,
                    OnModelFailure(model_request, exc, estimated_input_tokens),
                    short_circuit=True,
                )
                if isinstance(recovery, RetryRequest):
                    retry_request = (
                        recovery.request
                        if self.state.history.surface_revision == failure_revision
                        else None
                    )
                    retrying_iteration = True
                    continue
                if isinstance(recovery, HookCompleteTurn):
                    if not is_loop_event(recovery.result):
                        raise TypeError("CompleteTurn result must be a LoopEvent")
                    yield recovery.result
                    turn_complete = True
                    break
                if recovery is not None and not isinstance(recovery, PropagateFailure):
                    raise TypeError(
                        "OnModelFailure must return PropagateFailure, "
                        "RetryRequest, CompleteTurn, or None"
                    )
                raise
            response_result = await self._dispatch(
                Events.AFTER_MODEL_RESPONSE,
                AfterModelResponse(model_request, response),
                short_circuit=True,
            )
            if isinstance(response_result, ReplaceResponse):
                response = response_result.response
            elif isinstance(response_result, HookCompleteTurn):
                if not is_loop_event(response_result.result):
                    raise TypeError("CompleteTurn result must be a LoopEvent")
                yield response_result.result
                turn_complete = True
                break
            elif response_result is not None and not isinstance(
                response_result, KeepResponse
            ):
                raise TypeError(
                    "AfterModelResponse must return KeepResponse, "
                    "ReplaceResponse, CompleteTurn, or None"
                )
            text_parts = tuple(
                part for part in response.parts if isinstance(part, TextPart)
            )
            reasoning_parts = tuple(
                part for part in response.parts if isinstance(part, ReasoningPart)
            )
            tool_calls = tuple(
                part for part in response.parts if isinstance(part, ToolCall)
            )
            content = "".join(part.text for part in text_parts)
            if finalizing and tool_calls:
                names = ", ".join(call.name for call in tool_calls)
                raise RuntimeError(
                    f"LLM requested tools after the execution budget was exhausted: {names}"
                )
            if not content.strip() and not tool_calls:
                reasoning = "".join(part.text for part in reasoning_parts)
                after_tool = bool(
                    self.messages and isinstance(self.messages[-1], ToolMessage)
                )
                stop_reason = response.stop.kind
                context = " after ToolResult" if after_tool else ""
                self._log.debug(
                    "llm.response.invalid",
                    after_tool=after_tool,
                    stop_reason=stop_reason,
                    reasoning_chars=len(reasoning),
                )
                raise RuntimeError(
                    f"LLM returned no assistant content or ToolUse{context} "
                    f"(stop_reason={stop_reason}, reasoning_chars={len(reasoning)})"
                )
            observation = RequestObservation(
                selection=model_request.selection,
                purpose=TurnRequest(turn_id=self._request_id.get()),
                estimated_input_tokens=estimated_input_tokens,
                observed_context=response.observed_context,
            )
            exchange = ModelExchange(
                observation=observation,
                usage=response.usage,
                timing=response_timing,
                stop=response.stop,
                provider_extensions=response.provider_extensions,
            )
            response_msg = AssistantMessage(
                id=response_id,
                parts=response.parts,
                exchange=exchange,
            )
            await self._dispatch(
                Events.MODEL_RESPONSE_OBSERVED,
                ModelResponseObserved(exchange),
                short_circuit=False,
            )
            await self.messages.append(response_msg)
            yield AssistantCompleted(message=response_msg)
            counters = response.usage.counters
            if any((counters.input, counters.output, counters.cache_read, counters.cache_create, counters.prompt_cache_write)):
                yield UsageObserved(usage=response.usage)

            if tool_calls:
                batch_result: _ToolBatchResult | None = None
                async for tool_event in self._run_tool_batch(
                    response, response_msg.id, remaining_calls
                ):
                    if isinstance(tool_event, _ToolBatchResult):
                        batch_result = tool_event
                    else:
                        yield tool_event
                if batch_result is None:
                    raise RuntimeError("Tool batch completed without an outcome")
                if remaining_calls is not None:
                    remaining_calls = max(0, remaining_calls - len(tool_calls))
                if isinstance(batch_result.directive, CompleteTurnDirective):
                    turn_complete = True
                    break

            await resources.aclose()
            if finalizing:
                break

            # Both response paths share the same input boundary. A hook may
            # end the turn; only the processed prefix may then be consumed.
            items = await self.inbox.claim_step()
            for index, item in enumerate(items):
                accepted = await self._accept_user_message(item)
                if not accepted.proceed:
                    await self.inbox.commit([item.id for item in items[: index + 1]])
                    turn_complete = True
                for event in accepted.events:
                    yield event
                if turn_complete:
                    break
            else:
                if items:
                    await self.inbox.commit([item.id for item in items])
                elif not tool_calls:
                    turn_complete = True

        yield await self._finish_turn(finishing_for or "completed")

    async def _run_tool_batch(
        self,
        response: ModelResponse,
        assistant_message_id: MessageId,
        max_calls: int | None = None,
    ) -> AsyncIterator[LoopEvent | _ToolBatchResult]:
        tool_calls = [part for part in response.parts if isinstance(part, ToolCall)]
        if not await self._prepare_tool_calls(
            tool_calls,
            agent_response=response,
        ):
            yield _ToolBatchResult(directive=CompleteTurnDirective())
            return

        self._log.info(
            "tool.batch.started",
            turn=self.turn_count,
            count=len(tool_calls),
            names=[call.name for call in tool_calls],
        )
        yield ToolCallsStarted(
            calls=tuple(
                StartedToolCall(
                    call=call,
                    category=self._tool_kind(call.name),
                )
                for call in tool_calls
            ),
        )
        tool_names_by_id = {call.id: call.name or "tool" for call in tool_calls}

        tool_messages: list[ToolMessage] = []
        directives: list[TurnDirective] = []

        # The serial stream yields one completed result at a time; the
        # AFTER_TOOLS boundary below remains before the next model request.
        async for execution in self.tools.execute_each(
            tool_calls,
            assistant_message_id=assistant_message_id,
            max_calls=max_calls,
        ):
            message = execution.message
            directives.append(execution.directive)
            tool_messages.append(message)
            call_id = str(message.call.id)
            name = tool_names_by_id.get(call_id, "tool")
            await self.messages.append(message)
            await self._publish_state_change()
            await self._dispatch(Events.TOOL_MESSAGE_OBSERVED, ToolMessageObserved(message))
            for client_event in execution.events:
                yield client_event
            yield ToolCompleted(execution=execution)

        self._log.info(
            "tool.batch.finished",
            turn=self.turn_count,
            count=len(tool_messages),
            names=[
                tool_names_by_id.get(str(message.call.id), "tool")
                for message in tool_messages
            ],
            statuses=[message.outcome.kind for message in tool_messages],
            result_chars=sum(
                len(
                    "".join(
                        part.text
                        for part in message.outcome.output.parts
                        if isinstance(part, TextPart)
                    )
                )
                if isinstance(message.outcome, (ToolSucceeded, ToolFailed))
                else 0
                for message in tool_messages
            ),
        )
        if any(
            isinstance(directive, CompleteTurnDirective) for directive in directives
        ):
            yield _ToolBatchResult(directive=CompleteTurnDirective())
            return

        yield _ToolBatchResult(directive=ContinueTurn())

    async def _start_turn(
        self,
        item: InboxItem,
        interactive: bool,
    ) -> _TurnStartResult:
        accepted = await self._accept_user_message(
            item,
            new_turn=True,
        )
        if not accepted.proceed:
            return accepted
        user_input = accepted.user_input
        await self._dispatch(
            Events.TURN_START,
            TurnStarted(tuple(self.messages), interactive=interactive),
            short_circuit=False,
        )
        accepted.events.append(LoopTurnStarted(turn=self.turn_count))
        return accepted

    async def _start_claimed_turn(
        self,
        claimed: list[InboxItem],
        interactive: bool,
    ) -> _TurnStartResult:
        """Start a turn from one atomic DSH-style boundary claim."""
        primary_index = next(
            (
                index
                for index, item in enumerate(claimed)
                if item.target is InboxTarget.NEXT_TURN
            ),
            len(claimed) - 1,
        )
        events: list[LoopEvent] = []
        for index, item in enumerate(claimed[:primary_index]):
            accepted = await self._accept_user_message(
                item,
            )
            events.extend(accepted.events)
            if not accepted.proceed:
                await self.inbox.commit(
                    [claimed_item.id for claimed_item in claimed[: index + 1]]
                )
                return _TurnStartResult(item.input.content, events, False)
        primary = claimed[primary_index]
        started = await self._start_turn(primary, interactive)
        await self.inbox.commit([item.id for item in claimed])
        started.events = [*events, *started.events]
        return started

    @staticmethod
    def _user_message_rejected_event() -> LoopEvent:
        return LoopError(
            code="user_message_rejected",
            message="User message was rejected before entering history.",
        )

    async def _build_turn_context(self, resources) -> _ContextBuildResult:
        await self.messages.synchronize()
        history = self.messages.snapshot()
        build_request = ContextBuildRequest(
            history=history,
            runtime_selection=self.state.metadata.value.runtime_selection,
            user_identity=self.user_identity,
            memory=self.memory,
            runtime_paths=self.state.variables,
            turn=self.turn_count,
            resources=resources,
        )
        before_context_result = await self._dispatch(
            Events.BEFORE_CONTEXT_BUILD,
            BeforeContextBuild(build_request),
            short_circuit=True,
        )
        if isinstance(before_context_result, ReplaceContextRequest):
            build_request = before_context_result.request
        elif isinstance(before_context_result, HookCompleteTurn):
            if not is_loop_event(before_context_result.result):
                raise TypeError("CompleteTurn result must be a LoopEvent")
            return _ContextCompleted(event=before_context_result.result)
        elif before_context_result is not None and not isinstance(
            before_context_result, KeepContextRequest
        ):
            raise TypeError(
                "BeforeContextBuild must return KeepContextRequest, "
                "ReplaceContextRequest, CompleteTurn, or None"
            )

        if build_request.resources is not resources:
            raise ValueError("Context preparation cannot replace its resource scope")
        await self._events.emit(CONTEXT_BUILD_INPUTS_READY, build_request)
        compiled = await self._events.serial(BUILD_CONTEXT, build_request)
        if compiled is None:
            raise RuntimeError(f"No context builder handled {BUILD_CONTEXT}")
        if not isinstance(compiled, CompiledContext):
            raise TypeError(f"{BUILD_CONTEXT} must return CompiledContext")
        if build_request.history is not history:
            compiled = replace(compiled, canonical_history_count=0)
        context_messages = compiled.messages

        after_result = await self._dispatch(
            Events.AFTER_CONTEXT_BUILD,
            AfterContextBuild(context_messages),
            short_circuit=True,
        )
        if isinstance(after_result, ReplaceContext):
            context_messages = after_result.context
        elif isinstance(after_result, HookCompleteTurn):
            if not is_loop_event(after_result.result):
                raise TypeError("CompleteTurn result must be a LoopEvent")
            return _ContextCompleted(event=after_result.result)
        elif after_result is not None and not isinstance(after_result, KeepContext):
            raise TypeError(
                "AfterContextBuild must return KeepContext, ReplaceContext, "
                "CompleteTurn, or None"
            )

        return _ContextReady(messages=context_messages, provenance=compiled)

    async def _prepare_model_request(
        self,
        context_messages: Sequence[ProviderMessage],
        *,
        finalizing: bool,
    ) -> _ModelRequestResult:
        model_request = ModelRequest(
            messages=tuple(context_messages),
            tools=self.tools.schemas(),
            selection=self.state.metadata.value.runtime_selection.model,
        )
        history_revision = self.state.history.surface_revision
        request_result = await self._dispatch(
            Events.BEFORE_MODEL_REQUEST,
            BeforeModelRequest(model_request),
            short_circuit=True,
        )
        if isinstance(request_result, ReplaceRequest):
            model_request = request_result.request
        elif isinstance(request_result, HookCompleteTurn):
            if not is_loop_event(request_result.result):
                raise TypeError("CompleteTurn result must be a LoopEvent")
            return _ModelRequestCompleted(event=request_result.result)
        elif request_result is not None and not isinstance(request_result, KeepRequest):
            raise TypeError(
                "BeforeModelRequest must return KeepRequest, ReplaceRequest, "
                "CompleteTurn, or None"
            )
        if self.state.history.surface_revision != history_revision:
            return _ModelRequestRebuild()
        if finalizing:
            model_request = model_request.model_copy(update={"tools": ()})
        return await self._observe_model_request(model_request)

    async def _record_failed_step(self, response_id: MessageId, error: Exception) -> None:
        if self._record_step is not None:
            await self._record_step(ModelRequestFailed(
                response_id=response_id, error_type=type(error).__name__,
            ))

    async def _observe_model_request(
        self, model_request: ModelRequest,
    ) -> _ModelRequestReady | _ModelRequestRebuild:
        history_revision = self.state.history.surface_revision
        estimated_input_tokens = estimate_request_tokens(
            model_request.messages, model_request.tools,
        )
        await self._dispatch(
            Events.MODEL_REQUEST_READY,
            ModelRequestReady(model_request, self.session, estimated_input_tokens),
            short_circuit=False,
        )
        # MODEL_REQUEST_READY observers inspect the fully transformed request.
        # An observer may compact durable history; if so, this candidate is no
        # longer valid and the outer loop must rebuild it before invocation.
        if self.state.history.surface_revision != history_revision:
            return _ModelRequestRebuild()
        self._log.debug(
            "llm.tools.bound",
            names=[schema.name for schema in model_request.tools],
        )
        self._log.info(
            "llm.request.ready",
            provider=model_request.selection.route.provider,
            model=model_request.selection.route.model,
            messages=len(model_request.messages),
            tools=len(model_request.tools),
            estimated_input_tokens=estimated_input_tokens,
            context_window=model_request.selection.context_window,
            max_output_tokens=model_request.selection.generation.max_output_tokens,
        )
        return _ModelRequestReady(model_request, estimated_input_tokens)

    async def _finish_turn(self, stop_reason: str) -> LoopEvent:
        self._log.info(
            "turn.stop",
            turn=self.turn_count,
            reason=stop_reason,
        )
        turn_event = TurnEnded(tuple(self.messages), stop_reason)
        await self._dispatch(
            Events.TURN_END,
            turn_event,
            short_circuit=False,
        )
        try:
            await self._dispatch(
                Events.ON_STOP,
                turn_event,
                short_circuit=False,
            )
        except BaseException as exc:
            failure_ctx = LoopFailure(tuple(self.messages), exc)
            await self._dispatch(
                Events.ON_STOP_FAILURE,
                failure_ctx,
                short_circuit=False,
            )
            raise
        return LoopTurnEnded(
            turn=self.turn_count,
            outcome=TurnFinished(stop_reason=stop_reason),
        )

    def _limit_notice(self, reason: str) -> str:
        name, limit = (
            ("Tool call", self.max_tool_calls)
            if reason == "max_tool_calls"
            else ("Iteration", self.max_iterations)
        )
        return (
            f"{name} limit reached ({limit}). Do not call more tools. Give the human a concise "
            "status, clearly identify unfinished work, and state the next required action."
        )

    async def _stream_model_response(
        self,
        request: ModelRequest,
        message_id: MessageId,
    ) -> AsyncIterator[LoopEvent | _ModelResponseEvent]:
        """Stream canonical provider events and return the completed response."""
        aggregate: ModelResponse | None = None
        started = time.perf_counter()
        first_delta_at: float | None = None
        chunk_count = 0
        terminal_seen = False
        text_offset = reasoning_offset = 0
        async for chunk in self.model_client.astream(request):
            chunk_count += 1
            if terminal_seen:
                raise RuntimeError("Model stream produced an event after its terminal event")
            if isinstance(chunk, (TextDelta, ReasoningDelta, ToolCallDelta)):
                if first_delta_at is None:
                    first_delta_at = time.perf_counter()
                if isinstance(chunk, TextDelta):
                    yield AssistantTextDelta(
                        text=chunk.text, message_id=message_id, offset=text_offset
                    )
                    text_offset += len(chunk.text.encode())
                elif isinstance(chunk, ReasoningDelta):
                    yield AssistantReasoningDelta(
                        text=chunk.text, message_id=message_id, offset=reasoning_offset
                    )
                    reasoning_offset += len(chunk.text.encode())
                else:
                    yield ToolCallArgumentsDelta(
                        call_id=chunk.call_id,
                        name_delta=chunk.name_delta or "",
                        arguments_delta=chunk.arguments_delta,
                    )
                continue
            if isinstance(chunk, ModelCompleted):
                aggregate = chunk.response
                terminal_seen = True
                continue
            if isinstance(chunk, ModelFailed):
                raise ProviderFailure(chunk.error)
            if isinstance(chunk, ModelCancelled):
                raise asyncio.CancelledError(chunk.reason)
            raise TypeError(f"Unsupported model stream event: {type(chunk).__name__}")
        if aggregate is None:
            raise RuntimeError("Model stream ended without a terminal event")
        finished = time.perf_counter()
        if text_offset == 0:
            for part in aggregate.parts:
                if isinstance(part, TextPart) and part.text:
                    yield AssistantTextDelta(
                        text=part.text, message_id=message_id, offset=text_offset
                    )
                    text_offset += len(part.text.encode())
        if reasoning_offset == 0:
            for part in aggregate.parts:
                if isinstance(part, ReasoningPart) and part.text:
                    yield AssistantReasoningDelta(
                        text=part.text, message_id=message_id, offset=reasoning_offset
                    )
                    reasoning_offset += len(part.text.encode())
        llm_ms = (finished - started) * 1000
        ttft_ms = (first_delta_at - started) * 1000 if first_delta_at is not None else None
        timing = ModelTiming(
            total_ms=round(llm_ms, 3),
            first_delta_ms=round(ttft_ms, 3) if ttft_ms is not None else None,
        )
        usage = aggregate.usage.counters
        self._log.info(
            "llm.response",
            provider=request.selection.route.provider,
            model=request.selection.route.model,
            chunks=chunk_count,
            content_chars=sum(
                len(part.text) for part in aggregate.parts if isinstance(part, TextPart)
            ),
            reasoning_chars=sum(
                len(part.text)
                for part in aggregate.parts
                if isinstance(part, ReasoningPart)
            ),
            tool_calls=sum(1 for part in aggregate.parts if isinstance(part, ToolCall)),
            input_tokens=usage.input,
            output_tokens=usage.output,
            stop_reason=aggregate.stop.kind,
            duration_ms=round(llm_ms, 3),
        )
        yield _ModelResponseEvent(aggregate, timing)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    async def _publish_state_change(self) -> None:
        """Announce a mutation of the loop-owned state projection."""
        await self._dispatch(Events.STATE_CHANGED, StateChanged(), short_circuit=False)

    async def _close_interrupted_tool_calls(
        self,
        outcome: ToolOutcome,
    ) -> list[tuple[ToolMessage, str]]:
        """Close unanswered calls with the terminal outcome of their turn."""
        await self.messages.synchronize()
        assistant_index = next(
            (
                index
                for index in range(len(self.messages) - 1, -1, -1)
                if isinstance(self.messages[index], AssistantMessage)
                and any(
                    isinstance(part, ToolCall) for part in self.messages[index].parts
                )
            ),
            None,
        )
        if assistant_index is None:
            return []

        tail = self.messages[assistant_index + 1 :]
        if any(not isinstance(message, ToolMessage) for message in tail):
            return []
        answered = {str(message.call.id) for message in tail}
        calls = tuple(
            part
            for part in self.messages[assistant_index].parts
            if isinstance(part, ToolCall)
        )
        missing = [call for call in calls if str(call.id) not in answered]
        closed: list[tuple[ToolMessage, str]] = []
        for call in missing:
            message = ToolMessage(
                id=f"tool-{uuid.uuid4().hex}",
                call=ToolCallRef(id=call.id, name=call.name),
                outcome=outcome,
                timing=ToolTiming(duration_ms=0),
            )
            await self.messages.append(message)
            closed.append((message, call.name))
        return closed

    async def _accept_user_message(
        self,
        item: InboxItem,
        *,
        new_turn: bool = False,
    ) -> _TurnStartResult:
        user_input = item.input.content
        accept_result = await self._dispatch(
            Events.ON_TURN_INPUT,
            OnTurnInput(item, tuple(self.messages)),
            short_circuit=True,
        )
        events: list[LoopEvent] = []
        if isinstance(accept_result, AcceptInput):
            accepted_input = accept_result.input
            if accepted_input.model_copy(update={"input": item.input}) != item:
                raise ValueError("ON_TURN_INPUT cannot change input identity or target")
            if type(accepted_input.input) is not type(item.input):
                raise ValueError("ON_TURN_INPUT cannot change input kind")
        elif isinstance(accept_result, RejectInput):
            events.append(
                LoopError(
                    code="user_message_rejected",
                    message=accept_result.error,
                )
            )
            return _TurnStartResult(user_input, events, False)
        elif isinstance(accept_result, HookCompleteTurn):
            if not is_loop_event(accept_result.result):
                raise TypeError("CompleteTurn result must be a LoopEvent")
            events.append(accept_result.result)
            return _TurnStartResult(user_input, events, False)
        elif accept_result is not None:
            raise TypeError(
                "OnTurnInput must return AcceptInput, RejectInput, "
                "CompleteTurn, or None"
            )
        else:
            accepted_input = item

        payload = accepted_input.input
        user_input = payload.content

        parts = (
            TextPart(text=user_input),
            *tuple(MediaPart(artifact=ref) for ref in payload.media),
        )
        if isinstance(payload, HumanInput):
            message = HumanInputMessage(
                id=accepted_input.id,
                parts=parts,
                artifacts=payload.artifacts,
                steering=accepted_input.target is InboxTarget.NEXT_STEP,
            )
        elif isinstance(payload, RuntimeInput):
            message = RuntimeNoticeMessage(
                id=accepted_input.id,
                source=payload.source,
                event=payload.event,
                parts=parts,
                artifacts=payload.artifacts,
            )
        else:  # pragma: no cover - InputPayload is a closed discriminated union
            raise TypeError(f"Unsupported inbox payload: {payload!r}")

        accepted_event = InputAccepted(accepted_input, message, item)
        accepted_result = await self._dispatch(
            Events.INPUT_ACCEPTED,
            accepted_event,
            short_circuit=True,
        )
        if accepted_result is not None:
            if not isinstance(accepted_result, InputAccepted):
                raise TypeError("INPUT_ACCEPTED must return InputAccepted or None")
            if accepted_result.input != accepted_input or accepted_result.source != item:
                raise ValueError("INPUT_ACCEPTED cannot change the accepted input")
            replacement = accepted_result.message
            # Canonicalization owns content, not identity or provenance. Compare
            # the entire envelope so all input kinds obey the same constraint.
            if (
                replacement.model_copy(
                    update={
                        "parts": message.parts,
                        "artifacts": message.artifacts,
                    }
                )
                != message
            ):
                raise ValueError(
                    "INPUT_ACCEPTED may only change parts and artifacts; "
                    "message identity and provenance must be preserved"
                )
            message = replacement

        durable_count = await self.messages.append(message, starts_turn=new_turn)
        if new_turn:
            self.turn_count = (
                durable_count if durable_count is not None else self.turn_count + 1
            )
        return _TurnStartResult(user_input, events, True)
