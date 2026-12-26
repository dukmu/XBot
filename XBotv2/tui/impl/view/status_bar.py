"""Compact terminal context derived from session facts."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import PurePath
from typing import Mapping
from rich.cells import cell_len
from rich.console import Console
from rich.style import Style
from rich.text import Text
from textual.events import Resize
from textual.widgets import Static
from XBotv2.core.api.domain import ProviderMeasured, UsageSnapshot
from XBotv2.tui.impl.config import DEFAULT_STATUS_LINE, StatusLineItem
from XBotv2.tui.impl.events import LocalNotice
from XBotv2.tui.impl.state import SUBAGENT_THREAD_KIND, SessionState
from XBotv2.tui.impl.status import ServerTurn, Status, StatusFacts, derive, status_label
from XBotv2.tui.impl.turn_metrics import TurnMetrics, cache_hit_rate, elapsed_label, input_total
from XBotv2.tui.impl.view.display import terminal_label

_BADGE_STYLE: dict[Status, str] = {
    Status.CONNECTING: "dim",
    Status.DISCONNECTED: "red",
    Status.READY: "dim",
    Status.RUNNING: "dim",
    Status.WAITING_USER: "cyan",
    Status.APPROVAL_REQUIRED: "yellow",
    Status.COMPACTING: "dim",
    Status.INTERRUPTING: "dim",
    Status.ERROR: "red",
}
_PENDING_STATUSES = {Status.APPROVAL_REQUIRED, Status.WAITING_USER}
_GOAL_SLOT_NAMES = frozenset({
    "goal", "goal_activation", "goal_objective",
    "goal_round", "goal_reason", "goal_stats",
})

STATUS_BAR_CSS = """
StatusBar {
    height: auto;
    min-height: 1;
    width: 1fr;
    background: ansi_default;
    color: ansi_default;
    text-style: dim;
}
"""


@dataclass(frozen=True)
class StatusLine:
    """Facts shared by the footer, preview, and status report."""

    facts: StatusFacts
    session_label: str = ""
    agent_name: str = ""
    provider: str = ""
    model: str = ""
    model_mode: str = ""
    status_slots: Mapping[str, str] = field(default_factory=dict, hash=False)
    context_window: int = 0
    usage: UsageSnapshot = field(default_factory=UsageSnapshot)
    context_input_tokens: int | None = None
    context_input_estimated: bool = False
    queue_depth: int = 0
    workspace: str = ""
    thread_id: str = ""
    thread_kind: str = ""
    session_id: str = ""
    thread_name: str = ""
    last_turn: TurnMetrics | None = None
    git_branch: str = ""


def status_line_for(
    state: SessionState,
    *,
    session_label: str = "",
    workspace: str = "",
) -> StatusLine:
    """Build the model from the session state; the view adds no facts of its own."""
    context_input_tokens, context_input_estimated = _context_usage(state)
    return StatusLine(
        facts=state.facts,
        session_label=session_label or state.title or state.session_id,
        agent_name=state.agent_name,
        provider=state.provider,
        model=state.model,
        model_mode=state.model_mode,
        status_slots=dict(state.status_slots),
        context_window=state.context_window,
        usage=state.usage,
        context_input_tokens=context_input_tokens,
        context_input_estimated=context_input_estimated,
        queue_depth=len(state.human_queue),
        workspace=state.thread.workspace_root
        if state.thread and state.thread.workspace_root
        else workspace,
        thread_id=state.thread_id,
        thread_kind=state.thread_kind,
        session_id=state.session_id,
        thread_name=state.title,
        last_turn=state.last_turn_metrics,
    )


def render_status_line(
    model: StatusLine, *, width: int, items: tuple[StatusLineItem, ...] = DEFAULT_STATUS_LINE
) -> Text:
    """Wrap between selected items and preserve every value."""
    width = max(1, width)
    status = derive(model.facts)
    segments: list[tuple[str, str | Style]] = []
    if status not in {Status.READY, Status.RUNNING}:
        style = Style.parse(_BADGE_STYLE[status])
        if status in _PENDING_STATUSES:
            style += Style(meta={"@click": "app.pending_interaction"})
        segments.append((status_label(status, model.facts, include_jobs=False), style))
    if model.thread_kind == SUBAGENT_THREAD_KIND:
        segments.append((f"subagent:{model.thread_id}", "bold"))
    if model.queue_depth and "queue" not in items:
        segments.append((f"queued:{model.queue_depth}", "dim"))
    if goal := _goal_status(model.status_slots):
        segments.append((goal, "dim"))
    segments.extend(
        (f"{name} {value}", "yellow")
        for name, value in model.status_slots.items()
        if name.startswith("warning(")
    )
    values = _item_values(model)
    for item in dict.fromkeys(items):
        if item == "run-state" and status not in {Status.READY, Status.RUNNING}:
            continue
        if value := values.get(item):
            segments.append((value, "dim"))

    rendered = Text()
    column = 0
    for value, style in segments:
        piece = Text(terminal_label(value), style=style)
        count = cell_len(piece.plain)
        if column and column + 3 + count <= width:
            rendered.append(" · ", style="dim")
            column += 3
        elif column:
            rendered.append("\n")
            column = 0
        if count > width:
            lines = piece.wrap(_CONSOLE, width, overflow="fold")
            rendered.append(Text("\n").join(lines))
            column = cell_len(lines[-1].plain)
        else:
            rendered.append(piece)
            column += count
    return rendered


_CONSOLE = Console()


def _item_values(model: StatusLine) -> dict[str, str]:
    tokens = model.usage.total_counters
    total_input = input_total(tokens)
    hit = cache_hit_rate(tokens)
    window, used = model.context_window, model.context_input_tokens
    remaining = max(0, window - used) if used is not None else None
    marker = "~" if model.context_input_estimated else ""
    context = "ctx —" if window else ""
    if window and remaining is not None:
        context = f"ctx {marker}{remaining * 100 // window}% left"
    if window and used is not None and used > window:
        context = f"ctx {marker}over limit"
    name = "/".join(part for part in (model.provider, model.model) if part)
    model_and_reasoning = f"{name} ({model.model_mode})" if name and model.model_mode else name
    turn = model.last_turn
    return {
        "model": name,
        "model-with-reasoning": model_and_reasoning,
        "reasoning": model.model_mode,
        "provider": model.provider,
        "agent": f"agent {model.agent_name}" if model.agent_name else "",
        "workspace": PurePath(model.workspace).name or model.workspace,
        "current-dir": model.workspace,
        "project-name": PurePath(model.workspace).name,
        "git-branch": model.git_branch,
        "permissions": model.status_slots.get("sandbox", "")
        or model.status_slots.get("permissions", ""),
        "context": context,
        "context-remaining": context,
        "context-used": f"ctx {marker}{used * 100 // window}% used" if window and used is not None else context,
        "context-window-size": f"{_compact_count(window)} ctx" if window else "",
        "tokens": f"{_compact_count(total_input)} in / {_compact_count(tokens.output)} out",
        "used-tokens": f"{marker}{_compact_count(used)} ctx tokens" if window and used is not None else context,
        "total-input-tokens": f"{_compact_count(total_input)} in",
        "total-output-tokens": f"{_compact_count(tokens.output)} out",
        "cache-hit-rate": f"{hit:.0%} cache hit" if hit is not None else "",
        "input-rate": f"{turn.input_rate:,.1f} in t/s"
        if turn and turn.input_rate is not None
        else "",
        "output-rate": f"{turn.output_rate:,.1f} out t/s"
        if turn and turn.output_rate is not None
        else "",
        "session": f"session:{model.session_label}" if model.session_label else "",
        "session-id": model.session_id,
        "thread-id": model.thread_id,
        "thread-name": model.thread_name,
        "run-state": status_label(derive(model.facts), model.facts),
        "queue": f"{model.queue_depth} queued",
        "plugin": " · ".join(
            f"{name} {value}"
            for name, value in model.status_slots.items()
            if name not in _GOAL_SLOT_NAMES and not name.startswith("warning(")
        ),
    }


def _goal_status(slots: Mapping[str, str]) -> str:
    kind = slots.get("goal", "")
    if not kind:
        return ""
    phase = "paused" if kind == "active" and slots.get("goal_activation") == "disarmed" else kind
    parts = [f"goal {phase}"]
    objective = " ".join(slots.get("goal_objective", "").split())
    if objective:
        parts.append(objective if len(objective) <= 40 else f"{objective[:39]}…")
    rounds = slots.get("goal_round", "").strip()
    if rounds and rounds != "0":
        parts.append(rounds)
    return " · ".join(parts)


def status_report(model: StatusLine, state: SessionState) -> LocalNotice:
    """Describe the attached thread and label the measurement boundaries."""
    sections: list[tuple[str, str]] = []
    values = _item_values(model)
    counters = model.usage.total_counters
    turn = model.last_turn
    stats = state.thread.session_stats if state.thread else None
    request = state.latest_context
    snapshot = state.thread.latest_context if state.thread and state.compacted_tokens is None else None
    if snapshot is not None and (
        request is None or (snapshot.turn, snapshot.step) > (request.turn, request.step)
    ):
        request = snapshot
    running = state.facts.server_turn is ServerTurn.RUNNING or state.facts.turn_open
    current_step = request.step if request is not None and request.turn == state.turn else None

    def group(title: str, rows: tuple[tuple[str, str], ...]) -> None:
        body = "\n".join(f"{name:<17} {terminal_label(value)}" for name, value in rows if value)
        if body:
            sections.append((title, body))

    summary = []

    def row(label: str, *parts: str) -> None:
        value = " · ".join(terminal_label(part) for part in parts if part)
        if value:
            summary.append(f"{label:<12} {value}")

    row("Model", values["model-with-reasoning"], model.agent_name)
    row("Workspace", model.workspace, model.git_branch)
    row("Permissions", values["permissions"])
    row("Session", *dict.fromkeys((model.session_label, model.session_id)))
    row("Thread", *dict.fromkeys((model.thread_id, model.thread_kind)),
        f"Turn {state.turn}" if state.turn else "", f"Step {current_step}" if current_step else "",
        "running" if running else values["run-state"])
    if goal := _goal_status(model.status_slots):
        row("Goal", goal.removeprefix("goal "))
    row("Pending", *(f"{count} {label}" for count, label in (
        (model.queue_depth, "queued"), (len(state.pending_interactions), "interactions"),
        (len(state.delegated_approvals), "delegated approvals"),
    ) if count))
    if model.context_window and model.context_input_tokens is None:
        row("Context", f"Unknown / {model.context_window:,} tokens")
    elif model.context_window:
        used, limit = model.context_input_tokens, model.context_window
        filled = min(10, max(0, round(10 * used / limit)))
        meter = "█" * filled + "░" * (10 - filled)
        marker = "≈" if model.context_input_estimated else ""
        ratio = f"{marker}{used / limit:.0%} used" if used <= limit else f"{marker}{used - limit:,} over limit"
        row("Context", f"{meter} {ratio}", f"{used:,} / {limit:,} tokens")
    if turn:
        row("Last turn", elapsed_label(turn.elapsed) if turn.elapsed is not None else "",
            f"{input_total(turn.tokens):,} in · {turn.tokens.output:,} out" if turn.usage_observed else "")
        hit = cache_hit_rate(turn.tokens) if turn.usage_observed else None
        if hit is not None:
            row("Cache hit", f"{hit:.1%}", f"{turn.tokens.cache_read:,} tokens read")
        row("Throughput", values["input-rate"], values["output-rate"])

    if request is not None:
        labels = (
            ("instructions", "Instructions"), ("injections", "Context injections"),
            ("conversation", "Conversation"), ("tool_results", "Tool results"),
            ("compaction", "Compaction summary"), ("tool_schemas", "Tool schemas"),
        )
        group("Latest model request", (
            ("Request", f"Turn {request.turn} · Step {request.step} · {request.provider}/{request.model}"),
            ("Estimated input", f"~{request.estimated_tokens:,} tokens"),
            *((label, f"~{count:,} tokens") for key, label in labels
              if (count := request.token_breakdown.get(key))),
            ("Output budget", f"{request.output_reservation:,} tokens"),
            ("Prompt sources", ", ".join(request.prompt_sources or ())),
            ("Tools in request", str(len(request.tools))),
        ))
    total = input_total(counters)
    hit = cache_hit_rate(counters)
    group("Thread usage", (
        ("Input", f"{total:,} tokens" if total else ""),
        ("Uncached input", f"{counters.input:,}" if total else ""),
        ("Cache reads", f"{counters.cache_read:,}" if counters.cache_read else ""),
        ("Cache creation", f"{counters.cache_create:,}" if counters.cache_create else ""),
        ("Cache writes", f"{counters.prompt_cache_write:,}" if counters.prompt_cache_write else ""),
        ("Cache hit rate", f"{hit:.1%}" if hit is not None else ""),
        ("Output", f"{counters.output:,} tokens" if counters.output else ""),
        ("Last turn calls", str(turn.model_requests) if turn and turn.model_requests else ""),
        ("Last uncached", f"{turn.tokens.input:,}" if turn and turn.usage_observed else ""),
        ("Input rate", f"{values['input-rate']} · time to first delta" if values["input-rate"] else ""),
        ("Output rate", f"{values['output-rate']} · decode time" if values["output-rate"] else ""),
    ))
    if stats and stats.steps:
        group(
            "Thread timing",
            (
                ("Model steps", f"{stats.steps:,}"),
                (
                    "Model / tool time",
                    f"{stats.llm_ms / 1000:,.2f}s model · {stats.tool_ms / 1000:,.2f}s tools",
                ),
                (
                    "Mean first delta",
                    f"{stats.ttft_ms / stats.ttft_steps:,.0f} ms" if stats.ttft_steps else "",
                ),
                (
                    "Output rate",
                    f"{1000 * stats.decode_tokens / stats.decode_ms:,.1f} out t/s"
                    if stats.decode_ms
                    else "",
                ),
            ),
        )
    return LocalNotice(notice_kind="status", text="\n".join(summary), sections=tuple(sections))


def _compact_count(value: int) -> str:
    if value < 1_000:
        return str(value)
    if value < 1_000_000:
        return f"{value / 1_000:.1f}k"
    return f"{value / 1_000_000:.1f}M"


def _context_usage(state: SessionState) -> tuple[int | None, bool]:
    if state.compacted_tokens is not None:
        return state.compacted_tokens, True
    observation = state.usage.latest_turn_observation
    if observation is None:
        if state.latest_context is not None:
            return state.latest_context.estimated_tokens, True
        return None, False
    if isinstance(observation.observed_context, ProviderMeasured):
        return observation.observed_context.tokens, False
    return observation.estimated_input_tokens, True


class StatusBar(Static):
    """Ordered status items in the available terminal width."""

    DEFAULT_CSS = STATUS_BAR_CSS

    def __init__(
        self, *, items: tuple[StatusLineItem, ...] = DEFAULT_STATUS_LINE, id: str | None = None
    ):
        super().__init__(id=id)
        self.items = items
        self._model: StatusLine | None = None

    def show(self, model: StatusLine) -> None:
        if self._model == model:
            return
        self._model = model
        self._show_at_width(self.size.width)

    def set_items(self, items: tuple[StatusLineItem, ...]) -> None:
        self.items = items
        self._show_at_width(self.size.width)

    def on_resize(self, event: Resize) -> None:
        self._show_at_width(event.size.width)

    def _show_at_width(self, width: int) -> None:
        if self._model is None or width <= 0:
            return
        content = render_status_line(self._model, width=width, items=self.items)
        if self.content != content:
            self.update(content)


def shortcut_hint() -> Text:
    return Text("? Shortcuts", style=Style(dim=True, meta={"@click": "app.shortcuts"}))


__all__ = [
    "STATUS_BAR_CSS",
    "StatusBar",
    "StatusLine",
    "shortcut_hint",
    "render_status_line",
    "status_line_for",
]
