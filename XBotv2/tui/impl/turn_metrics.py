"""Bounded measurements for the current and most recently finished turn."""

from dataclasses import dataclass, field

from XBotv2.core.api.domain import ModelTiming, TokenCounters


def input_total(tokens: TokenCounters) -> int:
    return tokens.input + tokens.cache_read + tokens.cache_create


def cache_hit_rate(tokens: TokenCounters) -> float | None:
    total = input_total(tokens)
    return tokens.cache_read / total if total else None


def elapsed_label(seconds: float) -> str:
    if 0 < seconds < 1:
        return f"{seconds:.2f}s"
    elapsed = max(0, round(seconds))
    minutes, remaining = divmod(elapsed, 60)
    return f"{minutes}m {remaining}s" if minutes else f"{remaining}s"


@dataclass(slots=True)
class TurnMetrics:
    turn: int
    started_at: float
    elapsed: float | None = None
    tokens: TokenCounters = field(default_factory=TokenCounters)
    usage_observed: bool = False
    model_requests: int = 0
    last_timing: ModelTiming | None = None
    prefill_tokens: int = 0
    prefill_ms: float = 0
    decode_tokens: int = 0
    decode_ms: float = 0

    def add_usage(self, tokens: TokenCounters) -> None:
        self.usage_observed = True
        self.tokens = self.tokens.add(tokens)
        timing, self.last_timing = self.last_timing, None
        if timing is not None:
            total_input = input_total(tokens)
            if timing.first_delta_ms and total_input:
                self.prefill_tokens += total_input
                self.prefill_ms += timing.first_delta_ms
            if timing.decode_ms and tokens.output:
                self.decode_tokens += tokens.output
                self.decode_ms += timing.decode_ms

    def finish(self, elapsed: float, tokens: TokenCounters | None, model_requests: int) -> None:
        self.elapsed = elapsed
        self.model_requests = model_requests
        if tokens is None:
            return
        if tokens != self.tokens:
            # Timings from a partial event stream cannot describe the whole turn.
            self.prefill_tokens = self.decode_tokens = 0
            self.prefill_ms = self.decode_ms = 0
        self.tokens = tokens
        self.usage_observed = True

    @property
    def input_rate(self) -> float | None:
        return 1000 * self.prefill_tokens / self.prefill_ms if self.prefill_ms else None

    @property
    def output_rate(self) -> float | None:
        return 1000 * self.decode_tokens / self.decode_ms if self.decode_ms else None

    def summary(self, *, verb: str = "Worked for") -> str:
        elapsed = elapsed_label(self.elapsed) if self.elapsed is not None else ""
        tokens = self.tokens
        details = [f"{verb} {elapsed}".strip()]
        details.append(
            f"{input_total(tokens):,} in / {tokens.output:,} out"
            if self.usage_observed
            else "token usage unavailable"
        )
        if (hit := cache_hit_rate(tokens)) is not None:
            details.append(f"{hit:.0%} cache hit")
            details.append(f"{input_total(tokens) - tokens.cache_read:,} cache-miss in")
        if self.model_requests:
            noun = "request" if self.model_requests == 1 else "requests"
            details.append(f"{self.model_requests} model {noun}")
        return " · ".join(details)
