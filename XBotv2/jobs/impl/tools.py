"""Model tools for inspecting and controlling jobs in the calling thread."""

import json
import math
from dataclasses import asdict
from typing import Literal

from pydantic import JsonValue

from XBotv2.core.api.artifacts import ArtifactRef
from XBotv2.core.api.parts import TextPart
from XBotv2.core.api.tools import Tool, ToolOutcome, ToolOutput, ToolSucceeded, failed_text
from XBotv2.jobs.api.contracts import Job, JobNotFound, JobToolResult, JobsPort, WaitMode


def _job_view(
    job: Job, include_result: bool
) -> tuple[dict[str, JsonValue], tuple[ArtifactRef, ...]]:
    describe = getattr(job.result, "tool_result", None) if include_result else None
    result: JobToolResult | None = describe() if describe is not None else None
    return {
        "id": job.id,
        "kind": job.kind,
        "label": job.spec.label,
        "state": job.status,
        "started_at": job.started_at,
        "finished_at": job.finished_at,
        "error": asdict(job.error) if job.error is not None else None,
        "result": result.fields if result is not None else None,
    }, result.artifacts if result is not None else ()


def build_job_tool(registry: JobsPort) -> Tool:
    async def job(
        action: Literal["list", "get", "wait", "cancel"] = "wait",
        id: str = "",
        timeout_seconds: float = 0,
        ids: list[str] | None = None,
        mode: WaitMode = "any",
    ) -> ToolOutcome:
        """Inspect or control background work owned by the current thread.

        `list` returns metadata. `get` uses one job ID and includes saved
        output when available. `wait` observes the given IDs or the jobs
        currently in progress, with `mode` any/all and a wait deadline in
        seconds (0 means unlimited). A steer ends the wait without cancelling
        the job. `cancel` requests actual cancellation by ID.
        """
        artifacts: list[ArtifactRef] = []

        def view(item: Job, include_result: bool = True) -> dict[str, JsonValue]:
            state, refs = _job_view(item, include_result)
            artifacts.extend(refs)
            return state

        try:
            if action == "list":
                result = [view(item, False) for item in registry.all()]
            elif action == "wait":
                if id:
                    return failed_text("invalid_wait", "Use ids for wait targets")
                if not math.isfinite(timeout_seconds) or timeout_seconds < 0:
                    return failed_text(
                        "invalid_timeout", "Wait timeout must be finite and nonnegative"
                    )
                available = {item.id: item for item in registry.all()}
                targets = sorted(
                    set(ids)
                    if ids
                    else {item.id for item in available.values() if not item.terminal}
                )
                if any(key not in available for key in targets):
                    raise JobNotFound
                items = [available[key] for key in targets]
                waited = await registry.wait(targets, mode=mode, timeout=timeout_seconds or None)
                result = {"reason": waited.reason, "jobs": [view(item) for item in items]}
            else:
                if not id:
                    return failed_text("invalid_arguments", f"{action} requires a job ID")
                item = registry.get_or_none(id)
                if item is None:
                    raise JobNotFound(id)
                if action == "cancel":
                    await registry.cancel(id)
                result = view(item)
        except JobNotFound:
            return failed_text("unknown_job", "No such job in the current thread")
        return ToolSucceeded(
            output=ToolOutput(
                parts=(TextPart(text=json.dumps(result, ensure_ascii=False)),),
                artifacts=tuple(artifacts),
            )
        )

    return Tool.from_function(job)
