"""Typed provider-catalog operations owned by the LLM capability."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from xcore.api.events import EventKey
from xcore.api.services import ServiceKey
from typing import Literal, Protocol
from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator, model_validator
from XBotv2.core.api.provider import ModelRequest
from XBotv2.core.api.stream import ModelStreamEvent
from XBotv2.core.api.operations import EmptyRequest, Operation
from XBotv2.core.api.providers import CacheControl, Provider, ProviderCapabilities, ToolDiscovery
from XBotv2.core.api.domain import (
    GenerationSettings, ModelRoute, ReasoningGenerationMode, RequestObservation,
    ResolvedModelSelection, StandardGenerationMode, UsageDelta,
)


@dataclass(frozen=True, slots=True)
class AuxiliaryUsageObserved:
    observation: RequestObservation
    usage: UsageDelta


AUXILIARY_USAGE_OBSERVED = EventKey[AuxiliaryUsageObserved]("llm/auxiliary-usage-observed")


class ModelConfig(BaseModel):
    """Sampling, capacity, and capability settings for one model."""

    model_config = ConfigDict(extra="forbid")

    model: str = Field(min_length=1)
    temperature: float | None = None
    max_context_tokens: int = Field(default=32_000, ge=1)
    max_output_tokens: int | None = Field(default=None, ge=1)
    output_token_parameter: Literal["max_tokens", "max_completion_tokens"] = "max_tokens"
    reasoning_effort: str | None = None
    effort: list[str] | None = None
    thinking: str | None = Field(default=None, min_length=1)
    extra_body: dict[str, JsonValue] = Field(default_factory=dict)
    tool_discovery: ToolDiscovery = "portable"
    cache_control: CacheControl = "automatic"
    input_modalities: list[Literal["text", "image", "audio", "video"]] = Field(
        default_factory=lambda: ["text"]
    )
    mock_responses: list[dict[str, JsonValue]] = Field(default_factory=list)

    @field_validator("input_modalities")
    @classmethod
    def _validate_input_modalities(cls, value: list[str]) -> list[str]:
        if "text" not in value:
            raise ValueError("input_modalities must include text")
        return list(dict.fromkeys(value))

    @model_validator(mode="after")
    def _validate_effort_tiers(self) -> "ModelConfig":
        if (
            self.effort
            and self.reasoning_effort is not None
            and self.reasoning_effort not in self.effort
        ):
            raise ValueError(
                f"reasoning_effort {self.reasoning_effort!r} must be one of "
                f"the advertised effort tiers: {', '.join(self.effort)}"
            )
        return self

    @property
    def model_mode(self) -> str:
        return self.reasoning_effort or ""

    def selection(self, provider: str) -> ResolvedModelSelection:
        if self.max_output_tokens is None:
            raise InvalidProviderConfig(
                f"Model {provider}/{self.model} must declare max_output_tokens before it can be selected"
            )
        mode = (ReasoningGenerationMode(effort=self.reasoning_effort)
                if self.reasoning_effort else StandardGenerationMode())
        return ResolvedModelSelection(
            route=ModelRoute(provider=provider, model=self.model),
            generation=GenerationSettings(
                mode=mode, temperature=self.temperature, max_output_tokens=self.max_output_tokens,
            ),
            context_window=self.max_context_tokens,
        )

    def supports_effort(self, effort: str) -> bool:
        return effort in (self.effort or ()) or effort == self.reasoning_effort


class ChatCompatibility(BaseModel):
    """Optional wire behavior for providers implementing Chat Completions."""

    model_config = ConfigDict(extra="forbid")
    replay_reasoning: bool = False


class ProviderConfig(BaseModel):
    """One provider endpoint and its model catalog."""

    model_config = ConfigDict(extra="forbid")

    protocol: str = "openai"
    base_url: str | None = None
    api_key: str | None = Field(default=None, json_schema_extra={"writeOnly": True})
    api_key_env: str | None = Field(
        default=None, pattern=r"^[A-Za-z_][A-Za-z0-9_]*$",
        description="Read this environment variable when the provider is used",
    )
    default_model: str = ""
    models: list[ModelConfig] = Field(default_factory=list)
    request_timeout_seconds: float | None = Field(
        default=60.0, gt=0,
        description="Transport inactivity timeout, not a total stream deadline; null disables it",
    )
    # Extra request headers appended to every call, e.g.
    # ``x-opencode-session: "$${session_id}"`` (expanded automatically with the
    # session's runtime variables by the config-load boundary).
    headers: dict[str, str] = Field(default_factory=dict)
    compatibility: ChatCompatibility = Field(default_factory=ChatCompatibility)

    @model_validator(mode="after")
    def _validate_catalog(self) -> "ProviderConfig":
        if self.protocol == "llama-server":
            if not self.base_url:
                raise ValueError("llama-server requires a base_url")
            if not self.models:
                return self
            if not self.default_model:
                self.default_model = self.models[0].model
        if not self.models:
            raise ValueError("models must list at least one model")
        names = {model.model for model in self.models}
        if self.default_model not in names:
            raise ValueError(
                f"default_model {self.default_model!r} is not listed in models: "
                + ", ".join(sorted(names))
            )
        return self

    def resolve(self, model: str | None = None) -> ModelConfig:
        name = model or self.default_model
        for candidate in self.models:
            if candidate.model == name:
                return candidate
        raise UnknownModelError(
            f"Unknown model {name!r} for protocol {self.protocol!r}; "
            "configured models: " + ", ".join(m.model for m in self.models)
        )


class LlmSelectionError(ValueError):
    """A provider/model selection failed for a stated, typed reason.

    The wire layer maps ``code`` instead of pattern-matching message text.
    """

    code = "provider_not_found"


class UnknownModelError(LlmSelectionError):
    code = "model_not_found"


class UnknownProviderError(LlmSelectionError):
    code = "provider_not_found"


class InvalidProviderConfig(LlmSelectionError):
    code = "provider_config_invalid"


MODEL_SELECTION_ERROR_CODES = frozenset(
    (UnknownProviderError.code, UnknownModelError.code, InvalidProviderConfig.code)
)


def model_selection_failure(error: BaseException) -> LlmSelectionError | None:
    cause: BaseException | None = error
    seen: set[int] = set()
    while cause is not None and id(cause) not in seen:
        if isinstance(cause, LlmSelectionError):
            return cause
        seen.add(id(cause))
        cause = cause.__cause__
    return None


class LlmConfig(BaseModel):
    """Tree configuration owned by the LLM plugin."""

    model_config = ConfigDict(extra="forbid")

    default_provider: str = Field(default="default", description="Provider name used when starting a session without a selection.")
    providers: dict[str, ProviderConfig] = Field(default_factory=dict)


class ModelDescription(BaseModel):
    model: str = Field(min_length=1)
    max_context_tokens: int = Field(ge=1)
    max_output_tokens: int | None = Field(default=None, ge=1)
    reasoning_effort: str = ""
    effort: tuple[str, ...] = ()
    thinking: str = ""
    tool_discovery: ToolDiscovery = "portable"
    cache_control: CacheControl = "automatic"
    input_modalities: tuple[Literal["text", "image", "audio", "video"], ...] = ("text",)
    model_config = ConfigDict(extra="forbid", frozen=True)


class ProviderDescription(BaseModel):
    name: str = Field(min_length=1)
    provider: str = Field(min_length=1)
    default_model: str = Field(min_length=1)
    models: tuple[ModelDescription, ...] = ()
    unavailable_reason: str = Field(default="", exclude_if=lambda reason: not reason)
    model_config = ConfigDict(extra="forbid", frozen=True)


class ProviderCatalog(BaseModel):
    default: str
    providers: tuple[ProviderDescription, ...] = ()
    warnings: tuple[str, ...] = ()
    model_config = ConfigDict(extra="forbid", frozen=True)


class LlmCatalogPort(Protocol):
    """Read-only provider catalog consumed by commands and transports."""

    def catalog(self) -> ProviderCatalog: ...


class ProviderUse(Protocol):
    """A client use owned by the caller; streams retain it until completion."""

    @property
    def capabilities(self) -> ProviderCapabilities: ...
    async def close(self) -> None: ...
    def astream(self, request: ModelRequest) -> AsyncIterator[ModelStreamEvent]: ...


class ModelPort(Protocol):
    """Mutable thread model binding consumed by the Agent loop."""

    @property
    def capabilities(self) -> ProviderCapabilities: ...

    async def replace(self, provider: ProviderUse) -> None: ...
    async def replace_override(self, provider: Provider) -> None: ...

    def astream(
        self,
        request: ModelRequest,
    ) -> AsyncIterator[ModelStreamEvent]: ...




class LlmServicePort(LlmCatalogPort, Protocol):
    """Provider directory service mounted as ``ctx.llm``."""

    def register(self, provider: str, factory: Callable[..., Provider]) -> None: ...
    def unregister(self, provider: str) -> bool: ...
    def providers(self) -> tuple[str, ...]: ...
    def has(self, provider: str) -> bool: ...
    def default_name(self) -> str: ...
    def names(self) -> tuple[str, ...]: ...
    def provider_config(self, name: str) -> ProviderConfig: ...
    def acquire(
        self, provider_config: ProviderConfig, model_config: ModelConfig | None = None,
    ) -> ProviderUse: ...


@dataclass(frozen=True, slots=True)
class SelectProvider:
    name: str
    model: str | None = None


@dataclass(frozen=True, slots=True)
class ModelSelectionOverride:
    """A route selected for a new thread, with an optional reasoning override."""

    route: ModelRoute
    reasoning_effort: str | None = None


@dataclass(frozen=True, slots=True)
class ProviderSelection:
    provider: str
    model: str
    model_mode: str


@dataclass(frozen=True, slots=True)
class SelectEffort:
    effort: str


@dataclass(frozen=True, slots=True)
class EffortSelection:
    provider: str
    model: str
    reasoning_effort: str
    model_mode: str
    available: tuple[str, ...]


LIST_PROVIDERS = Operation(
    "llm/providers/list",
    EmptyRequest,
    ProviderCatalog,
)
SELECT_PROVIDER = Operation(
    "llm/provider/select",
    SelectProvider,
    ProviderSelection,
    exclusive=True,
)
SELECT_EFFORT = Operation(
    "llm/effort/select",
    SelectEffort,
    EffortSelection,
    exclusive=True,
)


__all__ = [
    "LlmConfig",
    "LlmSelectionError",
    "UnknownModelError",
    "UnknownProviderError",
    "InvalidProviderConfig",
    "MODEL_SELECTION_ERROR_CODES",
    "model_selection_failure",
    "EffortSelection",
    "LIST_PROVIDERS",
    "LlmCatalogPort",
    "LlmServicePort",
    "ModelDescription",
    "ModelPort",
    "ModelSelectionOverride",
    "ProviderCatalog",
    "ProviderDescription",
    "ProviderSelection",
    "SELECT_EFFORT",
    "SELECT_PROVIDER",
    "SelectEffort",
    "SelectProvider",
]

LLM = ServiceKey[LlmServicePort]("llm")
MODEL = ServiceKey[ModelPort]("model")
