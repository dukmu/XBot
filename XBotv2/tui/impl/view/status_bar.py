"""Compact terminal context derived from session facts."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import PurePath
from typing import Mapping
from rich.cells import cell_len
from rich.console import Console, Group
from rich.style import Style
from rich.table import Table
from rich.text import Text
from textual.app import ComposeResult
from textual.containers import VerticalScroll
from textual.events import Resize
from textual.widgets import Static
from XBotv2.core.api.domain import ProviderMeasured, UsageSnapshot
from XBotv2.tui.impl.config import DEFAULT_STATUS_LINE, StatusLineItem
from XBotv2.tui.impl.state import SUBAGENT_THREAD_KIND, SessionState
from XBotv2.tui.impl.status import ServerTurn, Status, StatusFacts, derive, status_label
from XBotv2.tui.impl.turn_metrics import TurnMetrics, cache_hit_rate, elapsed_label, input_total
from XBotv2.tui.impl.view.display import terminal_body, terminal_label
from XBotv2.tui.impl.view.panel import Panel, panel_heading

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
    context_input_tokens: int = 0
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
    context_input_tokens, context_input_estimated = _context_usage(state.usage)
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
    remaining = max(0, window - used)
    marker = "~" if model.context_input_estimated else ""
    context = f"ctx {marker}{remaining * 100 // window}% left" if window else ""
    if window and used > window:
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
        "context-used": f"ctx {marker}{used * 100 // window}% used" if window else "",
        "context-window-size": f"{_compact_count(window)} ctx" if window else "",
        "tokens": f"{_compact_count(total_input)} in / {_compact_count(tokens.output)} out",
        "used-tokens": f"{marker}{_compact_count(used)} ctx tokens" if window else "",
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
            if not name.startswith("warning(")
        ),
    }


def status_report(model: StatusLine, state: SessionState, *, problem: str = "") -> Group:
    """Describe the attached thread and label the measurement boundaries."""
    sections: list[Text | Table] = []
    values = _item_values(model)
    counters = model.usage.total_counters
    turn = model.last_turn
    stats = state.thread.session_stats if state.thread else None
    request = state.latest_context
    snapshot = state.thread.latest_context if state.thread else None
    if snapshot is not None and (
        request is None or (snapshot.turn, snapshot.step) > (request.turn, request.step)
    ):
        request = snapshot
    running = state.facts.server_turn is ServerTurn.RUNNING or state.facts.turn_open
    current_step = request.step if request is not None and request.turn == state.turn else None

    def group(title: str, rows: tuple[tuple[str, str], ...]) -> None:
        if sections:
            sections.append(Text(""))
        sections.append(Text(title, style="bold"))
        table = Table.grid(padding=(0, 1))
        table.add_column()
        table.add_column(width=17, style="dim")
        table.add_column()
        for name, value in rows:
            if value:
                table.add_row("", name, Text(terminal_label(value)))
        sections.append(table)

    group(
        "Runtime",
        (
            ("Model", values["model-with-reasoning"] or "Unavailable"),
            ("Agent", model.agent_name),
            ("Workspace", model.workspace),
            ("Branch", model.git_branch),
            ("Permissions", values["permissions"]),
            (
                "Session",
                " · ".join(
                    dict.fromkeys(part for part in (model.session_label, model.session_id) if part)
                ),
            ),
            ("Thread", " · ".join(part for part in (model.thread_id, model.thread_kind) if part)),
            ("State", values["run-state"]),
            ("Turn", f"{state.turn} · {'running' if running else 'latest'}" if state.turn else "—"),
            ("Step", str(current_step) if current_step is not None else "—"),
            (
                "Pending",
                " · ".join(
                    f"{count} {label}"
                    for count, label in (
                        (model.queue_depth, "queued"),
                        (len(state.pending_interactions), "interactions"),
                        (len(state.delegated_approvals), "delegated approvals"),
                    )
                    if count
                ),
            ),
        ),
    )
    total = input_total(counters)
    hit = cache_hit_rate(counters)
    context = "Unavailable"
    if model.context_window:
        used = model.context_input_tokens
        basis = "estimate" if model.context_input_estimated else "provider"
        context = f"{used:,} / {model.context_window:,} tokens · {max(0, model.context_window - used):,} remaining"
        if model.usage.latest_turn_observation is not None:
            context += f" · {basis}"
    group(
        "Context and thread usage",
        (
            ("Context", context),
            (
                "Input",
                f"{total:,} tokens · {counters.input:,} uncached · {counters.cache_read:,} cache read · {counters.cache_create:,} cache creation",
            ),
            ("Output", f"{counters.output:,} tokens"),
            ("Cache hit rate", f"{hit:.1%} of input tokens" if hit is not None else "Unavailable"),
            (
                "Cache writes",
                f"{counters.prompt_cache_write:,} provider-reported tokens"
                if counters.prompt_cache_write
                else "",
            ),
        ),
    )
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
    group(
        "Last turn",
        (
            (
                "Elapsed",
                elapsed_label(turn.elapsed) if turn and turn.elapsed is not None else "Unavailable",
            ),
            (
                "Tokens",
                f"{input_total(turn.tokens):,} input · {turn.tokens.output:,} output"
                if turn and turn.usage_observed
                else "Unavailable",
            ),
            (
                "Cache hit rate",
                f"{rate:.1%} of input tokens"
                if turn and (rate := cache_hit_rate(turn.tokens)) is not None
                else "Unavailable",
            ),
            (
                "Input rate",
                f"{values['input-rate']} · time to first delta"
                if values["input-rate"]
                else "Unavailable",
            ),
            (
                "Output rate",
                f"{values['output-rate']} · decode time"
                if values["output-rate"]
                else "Unavailable",
            ),
        ),
    )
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
    if problem:
        sections.append(Text(terminal_body(problem), style="yellow"))
    return Group(*sections)


class StatusPanel(Panel[None]):
    DEFAULT_CSS = """
    StatusPanel { height: 24; }
    StatusPanel > .panel-heading { margin-bottom: 1; }
    #status-report-scroll { height: 1fr; }
    """

    def __init__(self, model: StatusLine, state: SessionState) -> None:
        super().__init__()
        self.details = Static()
        self._facts = None
        self._problem = ""
        self.show_report(model, state)

    def compose(self) -> ComposeResult:
        yield panel_heading("Status", title_id="status-title", close_id="status-close")
        with VerticalScroll(id="status-report-scroll"):
            yield self.details

    def on_mount(self) -> None:
        self.query_one("#status-report-scroll", VerticalScroll).focus(scroll_visible=False)

    def show_report(self, model: StatusLine, state: SessionState, *, problem: str | None = None) -> None:
        if problem is not None:
            self._problem = problem
        facts = (
            model, state.turn, state.latest_context, state.thread,
            len(state.pending_interactions), len(state.delegated_approvals), self._problem,
        )
        if facts != self._facts:
            self._facts = facts
            self.details.update(status_report(model, state, problem=self._problem))


def _compact_count(value: int) -> str:
    if value < 1_000:
        return str(value)
    if value < 1_000_000:
        return f"{value / 1_000:.1f}k"
    return f"{value / 1_000_000:.1f}M"


def _context_usage(snapshot: UsageSnapshot) -> tuple[int, bool]:
    observation = snapshot.latest_turn_observation
    if observation is None:
        return 0, False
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


def expand_hint() -> Text:
    hint = Text("Ctrl+O details", style=Style(meta={"@click": "app.expand_blocks"}))
    hint.stylize("bold", 0, len("Ctrl+O"))
    hint.stylize("dim", len("Ctrl+O"))
    return hint


__all__ = [
    "STATUS_BAR_CSS",
    "StatusBar",
    "StatusLine",
    "expand_hint",
    "render_status_line",
    "status_line_for",
]
