"""Session captioning service: auto-title and the agent-facing tool."""

from __future__ import annotations

import logging
from uuid import uuid4
from xcore.api.context import Context
from XBotv2.agentloop.api.events import BeforeContextBuild
from XBotv2.caption.api.models import (
    CaptionConfig,
    CaptionRequest,
    CaptionResult,
    CaptionTitleError,
)
from XBotv2.core.api.messages import HumanInputMessage
from XBotv2.core.api.parts import TextPart
from XBotv2.core.api.provider import (
    ModelRequest,
    ProviderMessage,
    ProviderSystem,
    ProviderUser,
)
from XBotv2.core.api.metadata import Metadata
from XBotv2.core.api.domain import AuxiliaryRequest, ReasoningGenerationMode, RequestObservation
from XBotv2.core.api.tokens import estimate_request_tokens
from XBotv2.llm.api.invoke import auxiliary_model, invoke_llm
from XBotv2.llm.api.contracts import (
    AUXILIARY_USAGE_OBSERVED, AuxiliaryUsageObserved, LlmServicePort, ModelPort,
)

logger = logging.getLogger("xbotv2.caption")

_EFFORT_ORDER = ("none", "minimal", "low", "medium", "high", "xhigh", "max")

_SYSTEM = (
    "You derive one short, human-readable title for a chat session. "
    "Return only the title text on a single line: no quotes, no explanation, "
    "and no reasoning or thinking output."
)


def caption_request(
    request: CaptionRequest,
    max_chars: int,
) -> tuple[ProviderMessage, ...]:
    latest = " ".join(
        "".join(part.text for part in message.parts if isinstance(part, TextPart))
        for message in request.messages
        if isinstance(message, HumanInputMessage)
    ).strip()
    preview = latest or "a new conversation"
    if len(preview) > 2400:
        preview = preview[:2400] + "…"
    user = (
        "Title this conversation in at most "
        f"{max_chars} characters. Current title: {request.current_title!r}. "
        f"Conversation: {preview!r}"
    )
    return (
        ProviderSystem(parts=(TextPart(text=_SYSTEM),)),
        ProviderUser(parts=(TextPart(text=user),)),
    )


def _local_title(request: CaptionRequest, max_chars: int) -> str:
    for message in request.messages:
        if isinstance(message, HumanInputMessage):
            text = "".join(part.text for part in message.parts if isinstance(part, TextPart))
            if text.strip():
                return _clean_title(text, max_chars)
    return ""


def _clean_title(raw: str, max_chars: int) -> str:
    title = " ".join(raw.split()).strip(" \n\"'")
    title = title.replace("\n", " ").strip()
    if len(title) > max_chars:
        title = title[: max_chars - 1].rstrip() + "…"
    return title


class CaptionService:
    """Owns the caption lifecycle for one session runtime."""

    def __init__(
        self,
        *,
        events: Context,
        model: ModelPort,
        providers: LlmServicePort,
        state: Metadata,
        sessions,
        session_id: str,
        config: CaptionConfig,
    ) -> None:
        self._events = events
        self.model = model
        self._providers = providers
        self.state = state
        self._sessions = sessions
        self._session_id = session_id
        self.config = config
        self._captioned = False
        self._last_attempted_turn: int | None = None

    @property
    def title(self) -> str:
        return self.state.value.title

    def _needs_caption(self, event: BeforeContextBuild) -> bool:
        if self._captioned:
            return False
        if self._last_attempted_turn == event.request.turn:
            return False
        # A session starts with its id as the provisional title. Keep retrying
        # after a transient provider failure until a title is actually applied.
        if self.state.value.title != self._session_id:
            return False
        return any(
            isinstance(message, HumanInputMessage) for message in event.request.history
        )

    async def _on_before_context(self, event: BeforeContextBuild) -> None:
        """Name a new conversation before its first normal model request."""
        if not self.config.auto or not self._needs_caption(event):
            return
        self._last_attempted_turn = event.request.turn
        caption = CaptionRequest(
            messages=tuple(event.request.history),
            current_title=self.title,
        )
        if not self.config.model_caption:
            title = _local_title(caption, self.config.max_chars)
            if title:
                await self._apply_title(CaptionResult(title=title))
            return
        request = caption_request(
            caption,
            self.config.max_chars,
        )
        try:
            async with auxiliary_model(
                self._providers, self.model, self.state.value.runtime_selection.model,
                self.config.model_route,
            ) as (client, selection):
                generation = selection.generation
                mode = generation.mode
                if isinstance(mode, ReasoningGenerationMode):
                    route = selection.route
                    model = self._providers.provider_config(route.provider).resolve(route.model)
                    effort = next(
                        (tier for tier in _EFFORT_ORDER if model.supports_effort(tier)),
                        mode.effort,
                    )
                    mode = ReasoningGenerationMode(effort=effort)
                selection = selection.model_copy(update={
                    "generation": generation.model_copy(update={
                        "mode": mode,
                        "max_output_tokens": min(self.config.output_tokens, generation.max_output_tokens),
                    }),
                })
                model_request = ModelRequest(messages=request, tools=(), selection=selection)
                response = await invoke_llm(client, model_request)
        except Exception:  # noqa: BLE001 — a caption must never break the turn
            logger.exception("caption.request.failed")
            return
        await self._events.emit(
            AUXILIARY_USAGE_OBSERVED,
            AuxiliaryUsageObserved(
                observation=RequestObservation(
                    selection=selection,
                    purpose=AuxiliaryRequest(owner="caption", operation_id=uuid4().hex),
                    estimated_input_tokens=estimate_request_tokens(
                        model_request.messages, model_request.tools,
                    ),
                    observed_context=response.observed_context,
                ),
                usage=response.usage,
            ),
        )
        text = "".join(
            part.text for part in response.parts if isinstance(part, TextPart)
        )
        title = _clean_title(text, self.config.max_chars)
        if not title:
            title = _local_title(
                caption,
                self.config.max_chars,
            )
        if title:
            # Only a successfully applied title disables future attempts; a
            # transient provider failure leaves _captioned False so the next
            # turn retries instead of permanently disabling auto-title.
            await self._apply_title(CaptionResult(title=title))

    async def _apply_title(self, result: CaptionResult) -> CaptionResult:
        await self._sessions.rename_session(self._session_id, result.title)
        self._captioned = True
        logger.info("caption.applied")
        return result

    async def caption_get(self) -> CaptionResult:
        return CaptionResult(title=self.title)

    async def caption_set(self, title: str) -> CaptionResult:
        cleaned = _clean_title(title, self.config.max_chars)
        if not cleaned:
            raise CaptionTitleError("Caption title must contain visible text.")
        return await self._apply_title(CaptionResult(title=cleaned))
