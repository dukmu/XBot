"""Record the context that actually reaches a model request."""

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass

from XBotv2.agentloop.api.context import CompiledContext, RequestContext
from XBotv2.agentloop.api.rollout import (
    HistorySpan, LiteralContext, RequestComponent, RequestHeaderChanged, RequestStarted,
    SystemPromptChanged,
)
from XBotv2.core.api.messages import CompactionSummaryMessage, ConversationMessage, RuntimeNoticeMessage
from XBotv2.core.api.provider import ModelRequest, ProviderMessage, ProviderSystem


@dataclass(frozen=True, slots=True)
class RequestTrace:
    header: RequestHeaderChanged
    system: SystemPromptChanged
    request: RequestStarted


def describe_request(
    request: ModelRequest, provenance: CompiledContext | None,
    history: Sequence[ConversationMessage], costs: Sequence[int], total: int, *,
    turn: int, step: int,
) -> RequestContext:
    roles: Counter[str] = Counter()
    buckets: Counter[str] = Counter()
    first = int(bool(request.messages) and request.messages[0].role == "system")
    history_count = provenance.canonical_history_count if provenance else 0
    for index, (message, cost) in enumerate(zip(request.messages, costs, strict=True)):
        roles[message.role] += 1
        if message.role == "system":
            bucket = "instructions"
        elif message.role == "tool":
            bucket = "tool_results"
        elif history_count and first <= index < first + history_count:
            original = history[index - first]
            if isinstance(original, CompactionSummaryMessage):
                bucket = "compaction"
            elif isinstance(original, RuntimeNoticeMessage):
                bucket = "injections"
            else:
                bucket = "conversation"
        elif provenance and index >= first + history_count and message.role == "user":
            bucket = "injections" if history_count else "conversation"
        else:
            bucket = "conversation"
        buckets[bucket] += cost
    buckets["tool_schemas"] = total - sum(costs)
    selection = request.selection
    return RequestContext(
        provider=selection.route.provider, model=selection.route.model, turn=turn, step=step,
        roles=dict(roles), tools=tuple(tool.name for tool in request.tools), estimated_tokens=total,
        context_window=selection.context_window, output_reservation=selection.generation.max_output_tokens,
        prompt_sources=provenance.prompt_sources if provenance else None,
        compaction_summaries=provenance.compaction_summaries if provenance else None,
        token_breakdown=dict(buckets),
    )


def trace_request(
    request: ModelRequest,
    provenance: CompiledContext | None,
    history: tuple[ConversationMessage, ...],
    revision: int | None,
    *,
    turn: int,
    step: int,
    response_id: str,
    turn_id: str,
    estimated_input_tokens: int,
) -> RequestTrace:
    system = request.messages[0] if request.messages else None
    if not isinstance(system, ProviderSystem):
        system = None
    body = request.messages[1:] if system is not None else request.messages
    sources = provenance if revision is not None else None
    return RequestTrace(
        RequestHeaderChanged(selection=request.selection, tools=request.tools),
        SystemPromptChanged(message=system),
        RequestStarted(
            turn=turn,
            step=step,
            response_id=response_id,
            turn_id=turn_id,
            history_revision=revision,
            context=tuple(_context_components(body, sources, history)),
            estimated_input_tokens=estimated_input_tokens,
        ),
    )


def _context_components(
    body: tuple[ProviderMessage, ...],
    provenance: CompiledContext | None,
    history: tuple[ConversationMessage, ...],
) -> Sequence[RequestComponent]:
    if provenance is None or not provenance.history_sources:
        return [LiteralContext(message=message) for message in body]

    sources = provenance.history_sources
    first = int(provenance.messages[0].role == "system")
    compiled = provenance.messages[first : first + len(sources)]
    if sources == history and body[: len(compiled)] == compiled:
        return [
            HistorySpan(start=0, stop=len(compiled)),
            *(LiteralContext(message=message) for message in body[len(compiled) :]),
        ]

    # Hooks may insert, filter, reorder or copy context. A surviving message
    # still refers to the durable body even when the full prefix has changed.
    durable = {message.id: (index, message) for index, message in enumerate(history)}
    positions = {}
    originals = {}
    for source, message in zip(sources, compiled, strict=True):
        entry = durable.get(source.id)
        if entry is not None and source == entry[1]:
            positions[id(message)] = entry[0]
            originals[entry[0]] = message
    copied: dict[str, int] | None = None
    components: list[RequestComponent] = []
    start = stop = 0
    next_position = 0
    for message in body:
        position = positions.get(id(message))
        if position is None and message == originals.get(next_position):
            position = next_position
        if position is None and positions and not isinstance(message, ProviderSystem):
            if copied is None:
                copied = {original.model_dump_json(): index for index, original in originals.items()}
            position = copied.get(message.model_dump_json())
        if position is not None:
            next_position = position + 1
        if start < stop and position == stop:
            stop += 1
            continue
        if start < stop:
            components.append(HistorySpan(start=start, stop=stop))
        if position is None:
            components.append(LiteralContext(message=message))
            start = stop = 0
        else:
            start, stop = position, position + 1
    if start < stop:
        components.append(HistorySpan(start=start, stop=stop))
    return components
