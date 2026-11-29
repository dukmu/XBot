"""Record the context that actually reaches a model request."""

from collections import Counter
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from hashlib import blake2b
from itertools import islice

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
    costs: Sequence[int], total: int, *,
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
        elif provenance and first <= index < first + history_count:
            original = provenance.history_sources[index - first]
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
    buckets["tool_schemas"] = total - sum(buckets.values())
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
    history: Sequence[ConversationMessage],
    revision: int | None,
    *,
    canonical: bool,
    turn: int,
    step: int,
    response_id: str,
    turn_id: str,
    estimated_input_tokens: int,
) -> RequestTrace:
    system = request.messages[0] if request.messages else None
    if not isinstance(system, ProviderSystem):
        system = None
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
            context=tuple(_context_components(
                request.messages, int(system is not None), sources, history, canonical,
            )),
            estimated_input_tokens=estimated_input_tokens,
        ),
    )


def _context_components(
    messages: tuple[ProviderMessage, ...],
    body_start: int,
    provenance: CompiledContext | None,
    history: Sequence[ConversationMessage],
    canonical: bool,
) -> Iterator[RequestComponent]:
    if provenance is None or not provenance.history_sources:
        for message in islice(messages, body_start, None):
            yield LiteralContext(message=message)
        return

    sources = provenance.history_sources
    first = int(provenance.messages[0].role == "system")
    count = len(sources)
    if canonical or (
        count == len(history)
        and body_start + count <= len(messages)
        and all(
            (source is original or source == original)
            and (actual is compiled or actual == compiled)
            for source, original, actual, compiled in zip(
                sources, history, islice(messages, body_start, body_start + count),
                islice(provenance.messages, first, first + count), strict=True,
            )
        )
    ):
        yield HistorySpan(start=0, stop=count)
        for message in messages[body_start + count :]:
            yield LiteralContext(message=message)
        return

    # Hooks may insert, filter, reorder or copy context. A surviving message
    # still refers to the durable body even when the full prefix has changed.
    durable = {message.id: (index, message) for index, message in enumerate(history)}
    positions: dict[int, int] = {}
    originals: dict[int, ProviderMessage] = {}
    for source, message in zip(
        sources, islice(provenance.messages, first, first + count), strict=True,
    ):
        entry = durable.get(source.id)
        if entry is not None and source == entry[1]:
            positions[id(message)] = entry[0]
            originals[entry[0]] = message
    copied: dict[bytes, list[int]] | None = None
    start = stop = 0
    next_position = 0
    for message in islice(messages, body_start, None):
        position = positions.get(id(message))
        if position is None and message == originals.get(next_position):
            position = next_position
        if position is None and positions and not isinstance(message, ProviderSystem):
            if copied is None:
                copied = {}
                for index, original in originals.items():
                    copied.setdefault(_message_digest(original), []).append(index)
            position = next((
                index for index in reversed(copied.get(_message_digest(message), ()))
                if message == originals[index]
            ), None)
        if position is not None:
            next_position = position + 1
        if start < stop and position == stop:
            stop += 1
            continue
        if start < stop:
            yield HistorySpan(start=start, stop=stop)
        if position is None:
            yield LiteralContext(message=message)
            start = stop = 0
        else:
            start, stop = position, position + 1
    if start < stop:
        yield HistorySpan(start=start, stop=stop)


def _message_digest(message: ProviderMessage) -> bytes:
    return blake2b(message.model_dump_json().encode(), digest_size=16).digest()
