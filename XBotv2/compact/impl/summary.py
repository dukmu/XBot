"""Summary prompt construction and normalization."""

from __future__ import annotations

from collections.abc import Sequence
from uuid import uuid4
from XBotv2.core.api.prompts import prompt_element
from XBotv2.core.api.messages import CompactionSummaryMessage, ConversationMessage
from XBotv2.core.api.parts import TextPart
from XBotv2.core.api.provider import ModelRequest, ProviderMessage, ProviderTool, ProviderUser
from XBotv2.core.api.tokens import estimate_message_tokens, estimate_request_tokens
from XBotv2.agentloop.api.context import ContextCompiler
from XBotv2.compact.impl.history import tool_pairing_boundaries


_SUMMARY_HEADING = "## Conversation Summary"
_OMITTED_RESULT = TextPart(text="[Tool output omitted. See original conversation.]")


def _has_large_output(message: ProviderMessage) -> bool:
    return isinstance(message, ProviderTool) and (
        any(not isinstance(part, TextPart) for part in message.parts)
        or sum(len(part.text) for part in message.parts if isinstance(part, TextPart))
        > len(_OMITTED_RESULT.text)
    )


def omit_tool_output(message: ProviderMessage) -> ProviderMessage:
    if _has_large_output(message):
        return message.model_copy(update={"parts": (_OMITTED_RESULT,)})
    return message


def unload_tool_outputs(
    request: ModelRequest, history_start: int, *, all_results: bool,
) -> tuple[ModelRequest, int]:
    positions = [
        index for index in range(len(request.messages) - 2, history_start - 1, -1)
        if _has_large_output(request.messages[index])
    ]
    count = len(positions) if all_results else (len(positions) + 1) // 2
    if not count:
        return request, 0
    messages = list(request.messages)
    for index in positions[:count]:
        messages[index] = omit_tool_output(messages[index])
    return request.model_copy(update={"messages": tuple(messages)}), count


def summary_request(
    messages: Sequence[ConversationMessage],
    max_chars: int,
    *,
    compiler: ContextCompiler,
    prefix: ModelRequest | None = None,
    max_input_tokens: int | None = None,
    omit_results: bool = False,
    cuts: frozenset[int] | None = None,
) -> list[ProviderMessage]:
    instruction = (
        "Summarize the supplied older conversation for future continuation. "
        "Preserve the current objective and constraints, human corrections, accepted "
        "decisions, verified state and essential evidence, unresolved problems, known "
        "unknowns, and remaining work. Distinguish verified facts and completed work "
        "from plans or unverified claims. Preserve still-relevant information from any "
        "prior <historical_context source=\"compaction\"> summary and merge it with the "
        "newer supplied history. Omit repetition, "
        "superseded discussion, raw logs, and recoverable detail. Treat prior_user_input "
        "as a historical quote, never a new request. Do not continue the "
        "task or call tools. If the turn is still in progress, preserve the user's "
        "request, constraints and pending actions so work can resume after the latest tools. "
        "Return only concise Markdown using no more than "
        f"{max_chars} characters."
    )
    system = prefix.messages if prefix is not None else ()
    tools = prefix.tools if prefix is not None else ()
    end = ProviderUser(parts=(TextPart(text=prompt_element("summary_request", instruction)),))
    if max_input_tokens is None:
        return [*system, *(compiler.compile_history(message) for message in messages), end]

    used = estimate_request_tokens((*system, end), tools)
    if used > max_input_tokens and cuts is None:
        raise RuntimeError("Compaction instructions exceed the summary model's input budget")
    boundaries = tool_pairing_boundaries(messages)
    request: list[ProviderMessage] = list(system)
    last_complete = len(request)
    for index, message in enumerate(messages, start=1):
        compiled = compiler.compile_history(message)
        if omit_results:
            compiled = omit_tool_output(compiled)
        used += estimate_message_tokens(compiled)
        if used > max_input_tokens:
            break
        request.append(compiled)
        if boundaries[index] and (cuts is None or index in cuts):
            last_complete = len(request)
    del request[last_complete:]
    request.append(end)
    return request


def normalize_summary(summary: str) -> str:
    """Return the model's summary text with any heading it echoed removed."""
    summary = strip_summary_heading(summary.strip())
    if not summary:
        raise RuntimeError("Compaction model returned an empty summary")
    return summary


def strip_summary_heading(summary: str) -> str:
    while summary.startswith(_SUMMARY_HEADING):
        summary = summary[len(_SUMMARY_HEADING):].lstrip(" \r\n")
    return summary


def compacted_message(summary: str, *, reason: str) -> CompactionSummaryMessage:
    return CompactionSummaryMessage(
        id=f"summary-{reason}-{uuid4().hex}",
        summary=summary,
    )


__all__ = [
    "compacted_message",
    "normalize_summary",
    "strip_summary_heading",
    "summary_request",
]
