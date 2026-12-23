"""Render the job panel from runtime snapshots."""

from __future__ import annotations

from typing import Sequence

from XBotv2.jobs.api.contracts import ACTIVE_JOB_STATES, JobView
from XBotv2.tui.impl.view.display import clip_cells, terminal_label
from XBotv2.tui.impl.view.rows import KeyedRows


# A glyph marks the state visually; the state *word* is the server's own, so the
# panel cannot drift from the vocabulary the protocol uses.
_GLYPHS: dict[str, str] = {
    "queued": "·",
    "running": "▶",
    "succeeded": "✔",
    "failed_before_start": "✖",
    "failed_running": "✖",
    "cancelled_before_start": "■",
    "cancelled_running": "■",
}

JOB_PANEL_CSS = """
JobPanel {
    height: 1fr;
    width: 1fr;
}
JobPanel .job-row {
    height: auto;
    width: 1fr;
}
"""


def order_jobs(jobs: Sequence[JobView]) -> tuple[JobView, ...]:
    """Unfinished work first, then finished work most-recent-first.

    The user cares about what is still running; a stable sort keeps equal keys in
    the order the server reported them.
    """
    unfinished = [job for job in jobs if job.state in ACTIVE_JOB_STATES]
    finished = [job for job in jobs if job.state not in ACTIVE_JOB_STATES]
    finished.sort(key=lambda job: job.elapsed_ms, reverse=True)
    return tuple(unfinished) + tuple(finished)


def job_row(job: JobView, *, width: int = 80) -> str:
    """One job as text: state, identity, command, and a detail line when useful.

    Every line is clipped to ``width``: a job row that overflows would push the
    panel's layout out of shape.
    """
    glyph = _GLYPHS.get(job.state, "?")
    kind = job.kind
    elapsed = _elapsed(job)
    state = job.state.replace("_", " ")
    head = f"{glyph}  {job.label or kind} · {state}"
    if job.label:
        head += f" · {kind}"
    head += f" · {job.id}"
    if elapsed:
        head = f"{head}  {elapsed}"
    lines = [clip_cells(terminal_label(head), width)]
    detail = terminal_label(job.summary).strip() if job.summary else ""
    if detail:
        lines.append(clip_cells(f"      {detail}", width))
    return "\n".join(lines)


def _elapsed(job: JobView) -> str:
    if job.state in ACTIVE_JOB_STATES:
        return ""
    return f"{job.elapsed_ms / 1000:.1f}s"


class JobPanel(KeyedRows):
    DEFAULT_CSS = JOB_PANEL_CSS
    row_class = "job-row"

    def show(self, jobs: Sequence[JobView], *, width: int) -> None:
        self.update_rows(
            (job.id, job_row(job, width=width)) for job in order_jobs(jobs)
        )


__all__ = ["JOB_PANEL_CSS", "JobPanel", "job_row", "order_jobs"]
