"""Model tools for inspecting and controlling jobs in the calling thread."""

import json
import math
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from typing import Literal

from pydantic import JsonValue

from XBotv2.core.api.artifacts import ArtifactRef, ArtifactStorePort
from XBotv2.core.api.tools import Tool, ToolOutcome, ToolSucceeded, failed_text, succeeded_text
from XBotv2.jobs.api.contracts import (
    Job,
    JobNotFound,
    JobResult,
    JobStateName,
    JobToolResult,
    JobsPort,
    ToolReadableJobResult,
    WaitMode,
)
from XBotv2.jobs.impl.shell import ShellJobResult, read_output_page


def build_job_tool(
    registry: JobsPort,
    artifacts: ArtifactStorePort,
    review: Callable[[str, int], Awaitable[tuple[str, bool]]],
) -> Tool:
    async def job(
        action: Literal["list", "get", "wait", "cancel", "read", "history"] = "wait",
        id: str = "",
        timeout_seconds: float = 0,
        ids: list[str] | None = None,
        mode: WaitMode = "any",
        kind: str | None = None,
        status: JobStateName | None = None,
        poll: bool = False,
        cursor: int = 0,
        max_bytes: int = 8000,
    ) -> ToolOutcome:
        """Inspect or control background work owned by the current thread.

        List shows metadata, optionally filtered by kind and status. Get
        checks one ID immediately. Wait observes the given IDs or active
        jobs, optionally filtered by kind. Use mode any/all, timeout_seconds
        (0 means unlimited), or poll=true to return immediately. Timeout or
        steer ends the wait only; cancel stops the job by ID.
        Read pages through completed shell output (combined stdout/stderr)
        with cursor and max_bytes (1–65536). Follow next_cursor for more.
        History lists saved jobs; pass id and cursor for saved output across
        restarts. Check workspace evidence before retrying interrupted jobs.
        """
        if action == "list":
            return _json_result([
                _job_view(item)
                for item in registry.all()
                if (kind is None or item.kind == kind)
                and (status is None or item.status == status)
            ])
        if action == "history":
            if not 0 <= cursor < 2**63 or (cursor and not id):
                return failed_text(
                    "invalid_arguments",
                    "Use a non-negative byte cursor; cursors above zero require a job ID",
                )
            message, ok = await review(id, cursor)
            return succeeded_text(message) if ok else failed_text("job_not_found", message)
        if action == "wait":
            if id:
                return failed_text("invalid_wait", "Use ids for wait targets")
            if not math.isfinite(timeout_seconds) or timeout_seconds < 0:
                return failed_text("invalid_timeout", "Wait timeout must be finite and nonnegative")
            try:
                waited = await registry.wait(
                    ids, mode=mode, timeout=0 if poll else (timeout_seconds or None), kind=kind
                )
            except JobNotFound:
                return _unknown_job()
            ready = []
            refs = []
            for item, (_, output) in zip(waited.ready, waited.results, strict=True):
                result = _describe(output)
                ready.append({
                    **item.model_dump(mode="json", exclude_none=True),
                    "result": result.fields if result else None,
                })
                if result:
                    refs.extend(result.artifacts)
            return _json_result({
                "reason": waited.reason,
                "ready": ready,
                "pending": list(waited.pending),
                "timed_out": waited.timed_out,
            }, tuple(refs))

        if not id:
            return failed_text("invalid_arguments", f"{action} requires a job ID")
        item = registry.get_or_none(id)
        if item is None:
            return _unknown_job()
        if action == "read":
            return await _read_output(item, artifacts, cursor, max_bytes)
        if action == "cancel":
            try:
                await registry.cancel(id)
            except JobNotFound:
                return _unknown_job()
        result = _describe(item.result)
        return _json_result(
            {**_job_view(item), "result": result.fields if result else None},
            result.artifacts if result else (),
        )

    return Tool.from_function(job)


def _describe(output: JobResult | None) -> JobToolResult | None:
    return output.tool_result() if isinstance(output, ToolReadableJobResult) else None


def _job_view(job: Job) -> dict[str, JsonValue]:
    return {
        "id": job.id,
        "kind": job.kind,
        "label": job.spec.label,
        "state": job.status,
        "started_at": job.started_at,
        "finished_at": job.finished_at,
        "error": asdict(job.error) if job.error is not None else None,
    }


async def _read_output(
    job: Job, artifacts: ArtifactStorePort, cursor: int, max_bytes: int
) -> ToolOutcome:
    if job.kind != "shell":
        return failed_text("shell_output_unavailable", "Only shell jobs have captured command output")
    result = job.result
    if not isinstance(result, ShellJobResult):
        if not job.terminal:
            return failed_text("shell_not_complete", "Shell output is not available yet")
        return failed_text("shell_output_unavailable", "Shell job has no captured output")
    if not 1 <= max_bytes <= 65536 or cursor < 0:
        return failed_text("invalid_arguments", "cursor must be non-negative; max_bytes must be 1..65536")
    page = await read_output_page(artifacts, result.output_ref, cursor, max_bytes)
    return _json_result(asdict(page))


def _unknown_job() -> ToolOutcome:
    return failed_text("unknown_job", "No such job in the current thread")


def _json_result(value: JsonValue, refs: tuple[ArtifactRef, ...] = ()) -> ToolSucceeded:
    return succeeded_text(json.dumps(value, ensure_ascii=False), artifacts=refs)
