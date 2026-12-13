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
from contextlib import AsyncExitStack, aclosing
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, replace
from io import StringIO
from XBotv2.agentloop.impl.inbox import AgentInbox, message_from_input
from XBotv2.agentloop.api.rollout import ModelRequestFailed
from XBotv2.agentloop.impl.request_trace import RequestTrace, describe_request, trace_request
from XBotv2.agentloop.api.outputs import (
    AssistantCompleted,
    AssistantReasoningDelta,
    AssistantTextDelta,
    LoopError,
    LoopEvent,
    LoopTurnEnded,
    LoopTurnStarted,
    ModelStepStarted,
    StartedToolCall,
    ToolCallArgumentsDelta,
    ToolCallsStarted,
    ToolCompleted,
    TurnCancelled,
    TurnFinished,
    UsageObserved,
    is_loop_event,
)
from xcore.api.events import EventDispatch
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
)
from XBotv2.agentloop.api.contracts import (
    InboxItem,
    ToolsPort,
)
from XBotv2.agentloop.api.state import LoopState, ThreadExecution
from XBotv2.core.api.domain import (
    InboxTarget,
    InterruptedStop,
    MeasurementUnavailable,
    MessageId,
    ModelExchange,
    ModelTiming,
    ProviderExtensions,
    RequestObservation,
    TurnRequest,
    ToolTiming,
    TokenCounters,
    UsageDelta,
)
from XBotv2.agentloop.impl.history import ConversationHistory
from XBotv2.core.api.errors import OperationError
from XBotv2.core.api.messages import (
    AssistantMessage,
    ConversationMessage,
    ToolMessage,
)
from XBotv2.core.api.parts import ReasoningPart, TextPart
from XBotv2.core.api.provider import (
    ModelRequest,
    ProviderMessage,
    ToolSchema,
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
from XBotv2.agentloop.api.context import CompiledContext, RequestContext, RequestNote
from XBotv2.core.api.tokens import estimate_request_tokens
from XBotv2.llm.api.contracts import ModelPort
from XBotv2.core.api.tools import (
    ToolCall,
    ToolCallRef,
    CompleteTurn as CompleteTurnDirective,
    ToolCancelled,
    ToolExecution,
    ContinueTurn,
    ToolError,
    ToolFailed,
    ToolOutput,
    ToolOutcome,
    ToolSucceeded,
)


class _Unchanged:
    """Sentinel distinguishing an omitted model replacement from ``None``."""


_UNCHANGED = _Unchanged()
_STEER_MODEL = object()


@dataclass(frozen=True, slots=True)
class _ContextReady:
    messages: tuple[ProviderMessage, ...]
    provenance: CompiledContext
    history_revision: str


@dataclass(frozen=True, slots=True)
class _ModelRequestReady:
    request: ModelRequest
    estimated_input_tokens: int
    message_costs: list[int]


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
        record_step: Callable[[RequestTrace | ModelRequestFailed], Awaitable[object]] | None = None,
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
        self._model_reader: asyncio.Task | None = None
        self._record_step = record_step
        self.latest_context: RequestContext | None = None
        self._request_token_costs: dict[int, tuple[object, int]] = {}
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

    async def start_session(self) -> None:
        """Dispatch lifecycle for the already-prepared loop state."""
        if self.state.resumed:
            await self._resume_loaded_state()
            return
        await self._events.emit(
            Events.SESSION_START, SessionLifecycle()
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
        await self._events.emit(
            Events.SESSION_RESUME, SessionLifecycle()
        )
        await self._publish_state_change()

    async def close_session(self) -> None:
        """Dispatch the loop lifecycle close boundary."""
        await self._events.emit(
            Events.SESSION_CLOSE, SessionLifecycle()
        )
        await self._publish_state_change()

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
        async with aclosing(self.run_pending(
            request_id=request_id, on_claimed=on_claimed, interactive=interactive,
        )) as events:
            async for event in events:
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
        turn_usage: UsageDelta | None = None
        model_requests = 0
        outcome = "completed"
        self._log.info(
            "turn.start",
            inputs=len(claimed),
            input_chars=sum(len(item.input.content) for item in claimed),
        )
        try:
            if on_claimed is not None:
                await on_claimed(claimed)
            async with (
                AsyncExitStack() as resources,
                aclosing(self._run_react(claimed, resources, interactive)) as events,
            ):
                async for event in events:
                    if event.kind == "turn_started":
                        turn_started = True
                    elif isinstance(event, AssistantCompleted):
                        model_requests += 1
                    elif isinstance(event, UsageObserved):
                        counters = event.usage.counters
                        if turn_usage is not None:
                            counters = turn_usage.counters.add(counters)
                        turn_usage = UsageDelta(counters=counters)
                    elif event.kind == "turn_ended":
                        turn_ended = True
                        event = event.model_copy(update={
                            "duration_ms": round((time.perf_counter() - turn_started_at) * 1000, 3),
                            "usage": turn_usage,
                            "model_requests": model_requests,
                        })
                    yield event
        except asyncio.CancelledError:
            outcome = "cancelled"
            self._log.info("turn.interrupted", turn=self.turn_count)
            interrupted = await self._close_interrupted_tool_calls(
                ToolCancelled(reason="client_interrupt")
            )
            for message in interrupted:
                yield ToolCompleted(
                    execution=ToolExecution(
                        message=message,
                        directive=ContinueTurn(),
                    )
                )
            if turn_started and not turn_ended:
                await self._events.emit(
                    Events.TURN_END,
                    TurnEnded(tuple(self.messages), "client_interrupt")
                )
                yield LoopTurnEnded(
                    turn=self.turn_count,
                    outcome=TurnCancelled(reason="client_interrupt"),
                    duration_ms=round((time.perf_counter() - turn_started_at) * 1000, 3),
                    usage=turn_usage,
                    model_requests=model_requests,
                )
            raise
        except Exception as exc:
            outcome = "error"
            self._log.exception(
                "turn.failed",
                turn=self.turn_count,
                error_type=type(exc).__name__,
            )
            failure_ctx = LoopFailure(tuple(self.messages), exc)
            await self._events.emit(
                Events.ON_STOP_FAILURE, failure_ctx
            )
            await self._events.emit(Events.ON_ERROR, failure_ctx)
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
                    usage=turn_usage,
                    model_requests=model_requests,
                )
        finally:
            try:
                await self.inbox.reconcile(self.messages.get)
                await self._publish_state_change()
            except Exception:
                outcome = "state_error"
                raise
            finally:
                self._request_id.reset(request_token)
                self._request_token_costs = {
                    identity: entry for identity, entry in self._request_token_costs.items()
                    if isinstance(entry[0], ToolSchema)
                }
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

    async def _run_react(
        self, claimed: list[InboxItem], resources: AsyncExitStack, interactive: bool,
    ) -> AsyncIterator[LoopEvent]:
        stopped = await self._start_claimed_turn(claimed, interactive)
        if stopped is not None:
            yield stopped
            return
        yield LoopTurnStarted(turn=self.turn_count)

        iteration = 0
        step = 0
        turn_complete = False
        finishing_for: str | None = None
        remaining_calls = self.max_tool_calls
        budget_reminded = False
        retrying_iteration = False
        retry_request: ModelRequest | None = None
        prepared: _ModelRequestReady | None = None
        context: _ContextReady | None = None

        while not turn_complete:
            same_step, retrying_iteration = retrying_iteration, False
            if not same_step:
                if remaining_calls == 0:
                    finishing_for = "max_tool_calls"
                elif self.max_iterations is not None and iteration >= self.max_iterations:
                    finishing_for = "max_iterations"
                else:
                    iteration += 1
                notice = None
                if finishing_for:
                    notice = self._limit_notice(finishing_for)
                elif not budget_reminded:
                    notice = self._budget_reminder(iteration, remaining_calls)
                    budget_reminded = notice is not None

            finalizing = finishing_for is not None
            if retry_request is not None:
                request, retry_request = retry_request, None
                if finalizing and request.tools:
                    request = request.model_copy(update={"tools": ()})
                if prepared is None or request is not prepared.request:
                    candidate = await self._observe_model_request(request)
                    if candidate is None:
                        retrying_iteration = True
                        continue
                    prepared = candidate
            else:
                while True:
                    await resources.aclose()
                    built = await self._build_turn_context(resources)
                    if not isinstance(built, _ContextReady):
                        candidate = built
                        break
                    context = built
                    context_messages = context.messages
                    if notice:
                        note = RequestNote("execution_limit", notice)
                        context_messages = (*context_messages, note.as_message())
                    candidate = await self._prepare_model_request(
                        context_messages, finalizing=finalizing
                    )
                    if candidate is not None:
                        break
                if not isinstance(candidate, _ModelRequestReady):
                    yield candidate
                    break
                prepared = candidate
            model_request = prepared.request
            estimated_input_tokens = prepared.estimated_input_tokens
            provenance = context.provenance
            request_provenance = None
            if (
                context.messages is provenance.messages
                and len(model_request.messages) == len(context_messages)
                and all(
                    actual is expected
                    for actual, expected in zip(model_request.messages, context_messages)
                )
            ):
                request_provenance = provenance
            if not same_step:
                step += 1
            self.latest_context = describe_request(
                model_request, request_provenance, prepared.message_costs,
                estimated_input_tokens, turn=self.turn_count, step=step,
            )
            response_id = MessageId(f"assistant-{self.turn_count}-{step}-{uuid.uuid4().hex}")
            if self._record_step is not None:
                await self._record_step(trace_request(
                    model_request, provenance, self.messages, self.messages.committed_version,
                    canonical=bool(
                        request_provenance and request_provenance.canonical_history_count
                        and context.history_revision == self.messages.surface_revision
                    ),
                    turn=self.turn_count,
                    step=step,
                    response_id=response_id,
                    turn_id=self._request_id.get(),
                    estimated_input_tokens=estimated_input_tokens,
                ))
            yield ModelStepStarted(context=self.latest_context)
            output_started = False
            try:
                completed = None
                async with aclosing(self._stream_model_response(model_request, response_id)) as stream:
                    async for model_event in stream:
                        if isinstance(model_event, _ModelResponseEvent):
                            completed = model_event
                        else:
                            output_started = True
                            yield model_event
                if completed is None:
                    raise RuntimeError("LLM stream completed without a response")
                response = completed.response
            except Exception as exc:
                if self._record_step is not None:
                    await self._record_step(ModelRequestFailed(
                        response_id=response_id, error_type=type(exc).__name__,
                    ))
                timed_out = isinstance(exc, asyncio.TimeoutError)
                if timed_out:
                    self._log.error("llm.request.timeout", turn=self.turn_count)
                else:
                    self._log.exception(
                        "llm.request.error",
                        provider=model_request.selection.route.provider,
                        model=model_request.selection.route.model,
                        error_type=type(exc).__name__,
                    )
                failure_revision = self.state.history.surface_revision
                recovery = await self._events.serial(
                    Events.MODEL_REQUEST_ERROR,
                    OnModelFailure(model_request, exc, estimated_input_tokens, output_started)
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
                    break
                if recovery is not None and not isinstance(recovery, PropagateFailure):
                    raise TypeError(
                        "OnModelFailure must return PropagateFailure, "
                        "RetryRequest, CompleteTurn, or None"
                    )
                if timed_out:
                    raise asyncio.TimeoutError("LLM call timed out") from None
                raise
            interrupted = isinstance(response.stop, InterruptedStop)
            if not interrupted:
                response_result = await self._events.serial(
                    Events.AFTER_MODEL_RESPONSE,
                    AfterModelResponse(model_request, response)
                )
                if isinstance(response_result, ReplaceResponse):
                    response = response_result.response
                elif isinstance(response_result, HookCompleteTurn):
                    if not is_loop_event(response_result.result):
                        raise TypeError("CompleteTurn result must be a LoopEvent")
                    yield response_result.result
                    break
                elif response_result is not None and not isinstance(response_result, KeepResponse):
                    raise TypeError(
                        "AfterModelResponse must return KeepResponse, "
                        "ReplaceResponse, CompleteTurn, or None"
                    )
            tool_calls = [part for part in response.parts if isinstance(part, ToolCall)]
            if finalizing and tool_calls:
                names = ", ".join(call.name for call in tool_calls)
                raise RuntimeError(
                    f"LLM requested tools after the execution budget was exhausted: {names}"
                )
            if not interrupted and not tool_calls and not any(
                isinstance(part, TextPart) and part.text.strip() for part in response.parts
            ):
                reasoning_chars = sum(len(part.text) for part in response.parts if isinstance(part, ReasoningPart))
                after_tool = bool(
                    self.messages and isinstance(self.messages[-1], ToolMessage)
                )
                stop_reason = response.stop.kind
                suffix = " after ToolResult" if after_tool else ""
                self._log.debug(
                    "llm.response.invalid",
                    after_tool=after_tool,
                    stop_reason=stop_reason,
                    reasoning_chars=reasoning_chars,
                )
                raise RuntimeError(
                    f"LLM returned no assistant content or ToolUse{suffix} "
                    f"(stop_reason={stop_reason}, reasoning_chars={reasoning_chars})"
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
                timing=completed.timing,
                stop=response.stop,
                provider_extensions=response.provider_extensions,
            )
            response_msg = AssistantMessage(
                id=response_id,
                parts=response.parts,
                exchange=exchange,
            )
            await self._events.emit(
                Events.MODEL_RESPONSE_OBSERVED,
                ModelResponseObserved(exchange)
            )
            await self.messages.append(response_msg)
            yield AssistantCompleted(message=response_msg)
            counters = response.usage.counters
            if any((counters.input, counters.output, counters.cache_read, counters.cache_create, counters.prompt_cache_write)):
                yield UsageObserved(usage=response.usage)

            if tool_calls:
                async with aclosing(self._run_tool_batch(
                    tool_calls, response_msg.id, remaining_calls,
                )) as batch:
                    async for tool_event in batch:
                        if isinstance(tool_event, CompleteTurnDirective):
                            turn_complete = True
                        else:
                            yield tool_event
                if turn_complete:
                    break
                if remaining_calls is not None:
                    remaining_calls = max(0, remaining_calls - len(tool_calls))

            await resources.aclose()
            if finalizing and not (interrupted or self.inbox.has_steer):
                break

            # Both response paths share the same input boundary. A hook may
            # end the turn; only the processed prefix may then be consumed.
            items = await self.inbox.claim_step()
            for index, item in enumerate(items):
                stopped = await self._accept_user_message(item)
                if stopped is not None:
                    await self.inbox.commit([item.id for item in items[: index + 1]])
                    yield stopped
                    turn_complete = True
                    break
            else:
                if items:
                    await self.inbox.commit([item.id for item in items])
                    retrying_iteration = interrupted or finalizing
                elif interrupted:
                    retrying_iteration = True
                elif not tool_calls:
                    turn_complete = True

        yield await self._finish_turn(finishing_for or "completed")

    async def _run_tool_batch(
        self,
        tool_calls: list[ToolCall],
        assistant_message_id: MessageId,
        max_calls: int | None,
    ) -> AsyncIterator[LoopEvent | CompleteTurnDirective]:
        await self._events.emit(Events.TOOL_CALLS_OBSERVED, ToolCallsObserved(tuple(tool_calls)))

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
        completion = None

        async with aclosing(self.tools.execute_each(
            tool_calls,
            assistant_message_id=assistant_message_id,
            max_calls=max_calls,
        )) as executions:
            async for execution in executions:
                message = execution.message
                if isinstance(execution.directive, CompleteTurnDirective):
                    completion = execution.directive
                tool_messages.append(message)
                await self.messages.append(message)
                await self._publish_state_change()
                await self._events.emit(Events.TOOL_MESSAGE_OBSERVED, ToolMessageObserved(message))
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
                sum(len(part.text) for part in message.outcome.output.parts if isinstance(part, TextPart))
                if isinstance(message.outcome, (ToolSucceeded, ToolFailed))
                else 0
                for message in tool_messages
            ),
        )
        if completion is not None:
            yield completion

    async def _start_claimed_turn(self, claimed: list[InboxItem], interactive: bool) -> LoopEvent | None:
        """Start a turn from one atomic inbox claim."""
        first = len(self.messages)
        primary_index = next(
            (index for index, item in enumerate(claimed) if item.target is InboxTarget.NEXT_TURN),
            len(claimed) - 1,
        )
        for index, item in enumerate(claimed[:primary_index]):
            stopped = await self._accept_user_message(item)
            if stopped is not None:
                await self.inbox.commit([item.id for item in claimed[: index + 1]])
                return stopped

        stopped = await self._accept_user_message(claimed[primary_index], new_turn=True)
        if stopped is None:
            self.messages.start_turn_at(first)
            await self._events.emit(Events.TURN_START, TurnStarted(tuple(self.messages), interactive=interactive))
        await self.inbox.commit([item.id for item in claimed])
        return stopped

    async def _build_turn_context(self, resources) -> _ContextReady | LoopEvent:
        await self.messages.synchronize()
        revision = self.messages.surface_revision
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
        before_context_result = await self._events.serial(
            Events.BEFORE_CONTEXT_BUILD,
            BeforeContextBuild(build_request)
        )
        if isinstance(before_context_result, ReplaceContextRequest):
            build_request = before_context_result.request
        elif isinstance(before_context_result, HookCompleteTurn):
            if not is_loop_event(before_context_result.result):
                raise TypeError("CompleteTurn result must be a LoopEvent")
            return before_context_result.result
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

        after_result = await self._events.serial(
            Events.AFTER_CONTEXT_BUILD,
            AfterContextBuild(context_messages)
        )
        if isinstance(after_result, ReplaceContext):
            context_messages = after_result.context
        elif isinstance(after_result, HookCompleteTurn):
            if not is_loop_event(after_result.result):
                raise TypeError("CompleteTurn result must be a LoopEvent")
            return after_result.result
        elif after_result is not None and not isinstance(after_result, KeepContext):
            raise TypeError(
                "AfterContextBuild must return KeepContext, ReplaceContext, "
                "CompleteTurn, or None"
            )

        return _ContextReady(context_messages, compiled, revision)

    async def _prepare_model_request(
        self,
        context_messages: Sequence[ProviderMessage],
        *,
        finalizing: bool,
    ) -> _ModelRequestReady | LoopEvent | None:
        model_request = ModelRequest(
            messages=tuple(context_messages),
            tools=self.tools.schemas(),
            selection=self.state.metadata.value.runtime_selection.model,
        )
        history_revision = self.state.history.surface_revision
        request_result = await self._events.serial(
            Events.BEFORE_MODEL_REQUEST,
            BeforeModelRequest(model_request)
        )
        if isinstance(request_result, ReplaceRequest):
            model_request = request_result.request
        elif isinstance(request_result, HookCompleteTurn):
            if not is_loop_event(request_result.result):
                raise TypeError("CompleteTurn result must be a LoopEvent")
            return request_result.result
        elif request_result is not None and not isinstance(request_result, KeepRequest):
            raise TypeError(
                "BeforeModelRequest must return KeepRequest, ReplaceRequest, "
                "CompleteTurn, or None"
            )
        if self.state.history.surface_revision != history_revision:
            return None
        if finalizing:
            model_request = model_request.model_copy(update={"tools": ()})
        return await self._observe_model_request(model_request)

    async def _observe_model_request(
        self, model_request: ModelRequest,
    ) -> _ModelRequestReady | None:
        history_revision = self.state.history.surface_revision
        message_costs: list[int] = []
        estimated_input_tokens = estimate_request_tokens(
            model_request.messages, model_request.tools,
            message_costs=message_costs, cost_cache=self._request_token_costs,
        )
        await self._events.emit(
            Events.MODEL_REQUEST_READY,
            ModelRequestReady(model_request, self.session, estimated_input_tokens)
        )
        # MODEL_REQUEST_READY observers inspect the fully transformed request.
        # An observer may compact durable history; if so, this candidate is no
        # longer valid and the outer loop must rebuild it before invocation.
        if self.state.history.surface_revision != history_revision:
            return None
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
        return _ModelRequestReady(model_request, estimated_input_tokens, message_costs)

    async def _finish_turn(self, stop_reason: str) -> LoopEvent:
        self._log.info(
            "turn.stop",
            turn=self.turn_count,
            reason=stop_reason,
        )
        turn_event = TurnEnded(tuple(self.messages), stop_reason)
        await self._events.emit(
            Events.TURN_END,
            turn_event
        )
        try:
            await self._events.emit(
                Events.ON_STOP,
                turn_event
            )
        except BaseException as exc:
            failure_ctx = LoopFailure(tuple(self.messages), exc)
            await self._events.emit(
                Events.ON_STOP_FAILURE,
                failure_ctx
            )
            raise
        return LoopTurnEnded(
            turn=self.turn_count,
            outcome=TurnFinished(stop_reason=stop_reason),
        )

    def _budget_reminder(self, iteration: int, remaining_calls: int | None) -> str | None:
        """Give one heads-up in the last quarter, before tools are disabled."""
        limits = []
        if self.max_iterations is not None:
            limits.append((self.max_iterations + 1 - iteration, self.max_iterations, "model steps"))
        if remaining_calls is not None and self.max_tool_calls is not None:
            limits.append((remaining_calls, self.max_tool_calls, "tool calls"))
        if not any(left * 4 <= total for left, total, _ in limits):
            return None
        available = ", ".join(f"{left} {unit}" for left, _, unit in limits)
        return (
            f"Remaining this turn, including this step: {available}. "
            "Prioritize completing and checking the requested work. "
            "If blocked, describe the blocker and what remains."
        )

    def _limit_notice(self, reason: str) -> str:
        name, limit = (
            ("Tool call", self.max_tool_calls)
            if reason == "max_tool_calls"
            else ("Iteration", self.max_iterations)
        )
        return (
            f"{name} limit reached ({limit}). Tools are disabled. In at most three sentences, "
            "report what you completed, what remains unverified and the next action. Do not resume analysis."
        )

    def interrupt_model_step(self) -> None:
        reader = self._model_reader
        if reader is not None and not reader.cancelling():
            reader.cancel(_STEER_MODEL)

    async def _model_chunks(self, request: ModelRequest):
        async with aclosing(self.model_client.astream(request)) as chunks:
            while not self.inbox.has_steer:
                reader = asyncio.current_task()
                self._model_reader = reader
                try:
                    chunk = await anext(chunks)
                except StopAsyncIteration:
                    return
                except asyncio.CancelledError as error:
                    # Esc and shutdown must retain ownership of turn cancellation.
                    if error.args != (_STEER_MODEL,) or reader.cancelling() != 1:
                        raise
                    reader.uncancel()
                    break
                finally:
                    self._model_reader = None
                yield chunk
        yield _STEER_MODEL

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
        interrupted = False
        text_offset = reasoning_offset = 0
        text, reasoning = StringIO(), StringIO()
        async with aclosing(self._model_chunks(request)) as chunks:
            async for chunk in chunks:
                if chunk is _STEER_MODEL:
                    interrupted = True
                    break
                chunk_count += 1
                if terminal_seen:
                    raise RuntimeError("Model stream produced an event after its terminal event")
                if isinstance(chunk, (TextDelta, ReasoningDelta, ToolCallDelta)):
                    if first_delta_at is None:
                        first_delta_at = time.perf_counter()
                    if isinstance(chunk, TextDelta):
                        text.write(chunk.text)
                        yield AssistantTextDelta(
                            text=chunk.text, message_id=message_id, offset=text_offset
                        )
                        text_offset += len(chunk.text.encode())
                    elif isinstance(chunk, ReasoningDelta):
                        reasoning.write(chunk.text)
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
        if interrupted:
            parts = tuple(
                part for part in (ReasoningPart(text=reasoning.getvalue()), TextPart(text=text.getvalue()))
                if part.text
            )
            if aggregate is not None:
                aggregate = aggregate.model_copy(update={"parts": parts, "stop": InterruptedStop()})
            else:
                aggregate = ModelResponse(
                    parts=parts,
                    stop=InterruptedStop(),
                    usage=UsageDelta(counters=TokenCounters()),
                    observed_context=MeasurementUnavailable(reason="interrupted"),
                    provider_extensions=ProviderExtensions(provider=request.selection.route.provider),
                )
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
        await self._events.emit(Events.STATE_CHANGED, StateChanged())

    async def _close_interrupted_tool_calls(self, outcome: ToolOutcome) -> list[ToolMessage]:
        """Close unanswered calls in the last assistant batch."""
        await self.messages.synchronize()
        answered = set()
        for message in reversed(self.messages):
            if not isinstance(message, ToolMessage):
                break
            answered.add(message.call.id)
        else:
            return []
        if not isinstance(message, AssistantMessage):
            return []
        closed = [
            ToolMessage(
                id=f"tool-{uuid.uuid4().hex}",
                call=ToolCallRef(id=part.id, name=part.name),
                outcome=outcome,
                timing=ToolTiming(duration_ms=0),
            )
            for part in message.parts
            if isinstance(part, ToolCall) and part.id not in answered
        ]
        await self.messages.extend(closed)
        return closed

    async def _accept_user_message(
        self,
        item: InboxItem,
        *,
        new_turn: bool = False,
    ) -> LoopEvent | None:
        accept_result = await self._events.serial(
            Events.ON_TURN_INPUT,
            OnTurnInput(item, tuple(self.messages))
        )
        if isinstance(accept_result, AcceptInput):
            accepted_input = accept_result.input
            if accepted_input.model_copy(update={"input": item.input}) != item:
                raise ValueError("ON_TURN_INPUT cannot change input identity or target")
            if type(accepted_input.input) is not type(item.input):
                raise ValueError("ON_TURN_INPUT cannot change input kind")
        elif isinstance(accept_result, RejectInput):
            return LoopError(code="user_message_rejected", message=accept_result.error)
        elif isinstance(accept_result, HookCompleteTurn):
            if not is_loop_event(accept_result.result):
                raise TypeError("CompleteTurn result must be a LoopEvent")
            return accept_result.result
        elif accept_result is not None:
            raise TypeError(
                "OnTurnInput must return AcceptInput, RejectInput, "
                "CompleteTurn, or None"
            )
        else:
            accepted_input = item

        message: ConversationMessage = message_from_input(accepted_input)

        accepted_event = InputAccepted(accepted_input, message, item)
        accepted_result = await self._events.serial(
            Events.INPUT_ACCEPTED,
            accepted_event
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
