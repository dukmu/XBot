"""Tools owned by the interactions plugin."""

from __future__ import annotations

import inspect
import json
from dataclasses import replace
from typing import Literal
from XBotv2.core.api.parts import TextPart
from XBotv2.core.api.tools import (
    Tool,
    ToolCall,
    ToolError,
    ToolFailed,
    ToolOutput,
    ToolSucceeded,
)
from XBotv2.interactions.api.contracts import InteractionsPort
from XBotv2.interactions.api.models import Answered, UserInputOption


_ASK_USER_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "question": {"type": "string", "minLength": 1},
        "options": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "label": {"type": "string", "minLength": 1},
                    "description": {"type": "string", "minLength": 1},
                },
                "required": ["label", "description"],
            },
        },
        "timeout_seconds": {"type": "number", "exclusiveMinimum": 0},
    },
    "required": ["question"],
}


def send_message_to_user(
    message: str,
    level: Literal["info", "warning", "error"] = "info",
) -> ToolSucceeded:
    """Send a non-blocking progress update to the client.

    Never use this tool for the final answer in the main conversation. Return
    the final answer as the assistant response so it remains the canonical
    reply in the transcript.
    """
    return ToolSucceeded(output=ToolOutput(parts=(TextPart(text=f"Message sent to user: {message}"),)))


async def ask_user_for_input(
    question: str,
    options: tuple[UserInputOption, ...] = (),
    timeout_seconds: float | None = None,
    *,
    interactions: InteractionsPort,
    tool_call_id: str = "",
) -> ToolSucceeded | ToolFailed:
    """Pause for one necessary question. Options are suggestions and may be omitted.

    The user can enter their own answer or skip. Continue with the available
    information if the question is skipped.
    """
    result = await interactions.request_user_input(
        question,
        options=options,
        source="ask_user",
        timeout_seconds=timeout_seconds,
        tool_call_id=tool_call_id,
    )
    if not isinstance(result, Answered):
        return ToolFailed(
            error=ToolError(
                code="interaction_not_answered",
                message=f"User input was not answered ({result.kind}).",
            ),
            output=ToolOutput(),
        )
    answer = result.answer
    content = (
        answer
        if isinstance(answer, str)
        else json.dumps(answer, ensure_ascii=False, default=str)
    )
    return ToolSucceeded(output=ToolOutput(parts=(TextPart(text=content),)))


def build_ask_user_tool(interactions: InteractionsPort) -> Tool:
    """Bind one session's interaction service to its Agent-facing Tool."""

    async def invoke(
        question: str,
        options: list[dict[str, str]] | None = None,
        timeout_seconds: float | None = None,
        *,
        tool_call: ToolCall,
    ) -> ToolSucceeded | ToolFailed:
        return await ask_user_for_input(
            question,
            tuple(UserInputOption.model_validate(option) for option in (options or ())),
            timeout_seconds,
            interactions=interactions,
            tool_call_id=tool_call.id,
        )

    return Tool(
        name="ask_user",
        description=inspect.getdoc(ask_user_for_input) or "",
        function=invoke,
        parameters=_ASK_USER_SCHEMA,
        tool_call_parameter="tool_call",
    )


notify_user = replace(
    Tool.from_function(send_message_to_user, name="notify_user"), disclosure_group="interactions"
)
