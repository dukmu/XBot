"""Validated settings owned by the Textual client plugin."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

DEFAULT_HISTORY_WINDOW = 50
DEFAULT_HISTORY_RETENTION = 2000
DEFAULT_EXPANDED_BLOCK_LINES = 12
DEFAULT_RENDER_INTERVAL = 0.25
StatusLineItem = Literal[
    "model",
    "model-with-reasoning",
    "reasoning",
    "provider",
    "agent",
    "workspace",
    "current-dir",
    "project-name",
    "git-branch",
    "permissions",
    "context",
    "context-remaining",
    "context-used",
    "context-window-size",
    "tokens",
    "used-tokens",
    "total-input-tokens",
    "total-output-tokens",
    "cache-hit-rate",
    "input-rate",
    "output-rate",
    "session",
    "session-id",
    "thread-id",
    "thread-name",
    "run-state",
    "queue",
    "plugin",
]
DEFAULT_STATUS_LINE: tuple[StatusLineItem, ...] = (
    "model-with-reasoning",
    "workspace",
    "context-remaining",
)


class TextualTuiConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    render_interval: float = Field(
        default=DEFAULT_RENDER_INTERVAL, gt=0,
        description="Minimum seconds between consecutive streamed text updates.",
    )
    transcript_limit: int = Field(default=100, gt=0)
    expanded_block_lines: int = Field(
        default=DEFAULT_EXPANDED_BLOCK_LINES,
        ge=1,
        description="Maximum rows in an expanded transcript block, including its heading.",
    )
    workspace: str | None = None
    session_id: str = ""
    thread_id: str = "main"
    agent: str | None = None
    history_window: int = Field(default=DEFAULT_HISTORY_WINDOW, ge=1, le=500)
    history_retention: int = Field(default=DEFAULT_HISTORY_RETENTION, gt=0)
    fullscreen: bool = True
    startup_notice: str = ""
    model_warning: str = ""
    status_line: tuple[StatusLineItem, ...] = DEFAULT_STATUS_LINE


__all__ = ["TextualTuiConfig"]
