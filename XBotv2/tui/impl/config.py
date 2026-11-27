"""Validated settings owned by the Textual client plugin."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

DEFAULT_HISTORY_WINDOW = 50
DEFAULT_HISTORY_RETENTION = 2000
DEFAULT_EXPANDED_BLOCK_LINES = 12
StatusLineItem = Literal["model", "context", "workspace", "session", "tokens", "plugin"]
DEFAULT_STATUS_LINE: tuple[StatusLineItem, ...] = ("model", "context", "workspace", "plugin")


class TextualTuiConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    render_interval: float = Field(default=0.1, gt=0)
    transcript_limit: int = Field(default=100, gt=0)
    expanded_block_lines: int = Field(
        default=DEFAULT_EXPANDED_BLOCK_LINES, ge=1,
        description="Maximum rows in an expanded tool block, including its heading.",
    )
    workspace: str | None = None
    session_id: str = ""
    thread_id: str = "main"
    agent: str | None = None
    history_window: int = Field(default=DEFAULT_HISTORY_WINDOW, gt=0)
    history_retention: int = Field(default=DEFAULT_HISTORY_RETENTION, gt=0)
    fullscreen: bool = True
    startup_notice: str = ""
    model_warning: str = ""
    status_line: tuple[StatusLineItem, ...] = DEFAULT_STATUS_LINE


__all__ = ["TextualTuiConfig"]
