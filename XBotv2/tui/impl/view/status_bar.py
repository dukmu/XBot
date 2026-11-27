"""Compact terminal context derived from session facts."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import PurePath
from typing import Iterator, Mapping
from rich.cells import cell_len
from rich.style import Style
from rich.text import Text
from textual.events import Resize
from textual.widgets import Static
from XBotv2.core.api.domain import ProviderMeasured, UsageSnapshot
from XBotv2.tui.impl.config import DEFAULT_STATUS_LINE, StatusLineItem
from XBotv2.tui.impl.state import SUBAGENT_THREAD_KIND, SessionState
from XBotv2.tui.impl.status import Status, StatusFacts, derive, status_label
from XBotv2.tui.impl.view.display import clip_cells, terminal_label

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
    height: 1;
    width: 1fr;
    background: ansi_default;
    color: ansi_default;
    text-style: dim;
}
"""


@dataclass(frozen=True)
class StatusLine:
    """Everything the status line may show.

    Urgent state comes from ``facts``; context is dropped as the terminal narrows.
    """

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
        workspace=state.thread.workspace_root if state.thread and state.thread.workspace_root else workspace,
        thread_id=state.thread_id,
        thread_kind=state.thread_kind,
    )


def render_status_line(
    model: StatusLine, *, width: int, items: tuple[StatusLineItem, ...] = DEFAULT_STATUS_LINE
) -> Text:
    """Render one row of at most ``width`` columns."""
    width = max(1, width)
    status = derive(model.facts)
    label = status_label(status, model.facts, include_jobs=False)
    segments: list[tuple[str, str | Style, str]] = []
    if status not in {Status.READY, Status.RUNNING}:
        style = Style.parse(_BADGE_STYLE[status])
        if status in _PENDING_STATUSES:
            style += Style(meta={"@click": "app.pending_interaction"})
        segments.append((label, style, ""))
    if model.thread_kind == SUBAGENT_THREAD_KIND:
        segments.append((f"subagent:{model.thread_id}", "bold", ""))
    if model.queue_depth:
        segments.append((f"queued:{model.queue_depth}", "dim", ""))
    for name, value in model.status_slots.items():
        if name.startswith("warning("):
            segments.append((f"{name} {value}", "yellow", name))
    segments.extend(_optional_segments(model, items))
    rendered = Text()
    for text, style, compact in segments:
        text, compact = terminal_label(text), terminal_label(compact)
        remaining = width - cell_len(rendered.plain)
        separator = 3 if rendered.plain else 0
        if cell_len(text) + separator > remaining:
            if compact and cell_len(compact) + separator <= remaining:
                text = compact
            elif not rendered.plain:
                rendered.append(clip_cells(compact or text, remaining), style=style)
                break
            else:
                continue
        if separator:
            rendered.append(" · ", style="dim")
        rendered.append(text, style=style)
    return rendered


def _optional_segments(
    model: StatusLine, items: tuple[StatusLineItem, ...]
) -> Iterator[tuple[str, str, str]]:
    for item in dict.fromkeys(items):
        match item:
            case "model" if model.provider or model.model:
                name = "/".join(part for part in (model.provider, model.model) if part)
                short = model.model or name
                if model.model_mode:
                    name = f"{name} ({model.model_mode})"
                    short = f"{short} ({model.model_mode})"
                yield name, "dim", short
            case "context":
                if context := _context_segment(model):
                    yield context
            case "workspace" if model.workspace:
                yield PurePath(model.workspace).name or model.workspace, "dim", ""
            case "session" if model.session_label:
                yield f"session:{model.session_label}", "dim", ""
            case "tokens":
                tokens = model.usage.total_counters
                if tokens.input or tokens.output:
                    yield (
                        f"in:{_compact_count(tokens.input)} out:{_compact_count(tokens.output)}",
                        "dim",
                        "",
                    )
            case "plugin":
                for name, value in model.status_slots.items():
                    if not name.startswith("warning("):
                        yield f"{name}:{value}", "dim", ""


def _context_segment(model: StatusLine) -> tuple[str, str, str] | None:
    if model.context_window > 0 and model.context_input_tokens > 0:
        marker = "~" if model.context_input_estimated else ""
        overflow = model.context_input_tokens > model.context_window
        if overflow:
            return f"ctx {marker}over limit", "red", "ctx limit"
        remaining = (model.context_window - model.context_input_tokens) * 100 // model.context_window
        return f"ctx {marker}{remaining}% left", "dim", f"{marker}{remaining}% left"
    return None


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
    """One row showing the derived status and the detail that fits."""

    DEFAULT_CSS = STATUS_BAR_CSS

    def __init__(
        self, *, items: tuple[StatusLineItem, ...] = DEFAULT_STATUS_LINE, id: str | None = None
    ):
        super().__init__(id=id)
        self.items = items
        self._model: StatusLine | None = None

    def show(self, model: StatusLine) -> None:
        self._model = model
        self.tooltip = "Click pending status or press Alt+P to reopen" if derive(model.facts) in _PENDING_STATUSES else None
        self._show_at_width(self.size.width)

    def on_resize(self, event: Resize) -> None:
        self._show_at_width(event.size.width)

    def _show_at_width(self, width: int) -> None:
        if self._model is None:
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
    "STATUS_BAR_CSS", "StatusBar", "StatusLine", "expand_hint",
    "render_status_line", "status_line_for"]
