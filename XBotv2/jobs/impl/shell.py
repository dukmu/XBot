"""Background shell jobs and their inspection tools."""

from __future__ import annotations

import json
import math
import sys
from dataclasses import asdict, dataclass, replace
from functools import partial
from typing import Literal

from pydantic import JsonValue
from XBotv2.core.api.artifacts import ArtifactRef, ArtifactStorePort
from XBotv2.core.api.parts import TextPart
from XBotv2.core.api.tools import Tool, ToolError, ToolFailed, ToolOutput, ToolSucceeded
from XBotv2.core.api.process import (
    ESCALATION_JUSTIFICATION,
    ShellExecutor,
    adopt_shell_output,
    capture_shell_command,
    sandbox_escape,
    shell_cwd,
)
from XBotv2.jobs.api.contracts import (
    Job,
    JobExecutionError,
    JobNotFound,
    JobRegistryClosed,
    JobsPort,
    JobToolResult,
    OutputPage,
    WaitResult,
    parse_job_status,
)


def _success(text: str) -> ToolSucceeded:
    return ToolSucceeded(output=ToolOutput(parts=(TextPart(text=text),)))


def _failure(code: str, message: str) -> ToolFailed:
    return ToolFailed(error=ToolError(code=code, message=message), output=ToolOutput())


class ShellCommandError(JobExecutionError):
    """Shell failure carrying the process exit code."""

    def __init__(
        self,
        message: str,
        *,
        exit_code: int | None = None,
        result=None,
    ) -> None:
        super().__init__(message, result=result)
        self.code = "command_failed"
        self.detail = f"exit_code={exit_code}" if exit_code is not None else None


class ShellTimeoutError(JobExecutionError, TimeoutError):
    code = "tool_timeout"

    def __init__(self, seconds: float, *, result=None) -> None:
        super().__init__(f"Shell command timed out after {seconds}s", result=result)


@dataclass(frozen=True, slots=True)
class ShellJobSpec:
    command: str
    cwd: str | None
    escalated: bool
    label: str
    timeout_seconds: float = 0
    kind: str = "shell"


@dataclass(frozen=True, slots=True)
class ShellJobResult:
    output_ref: ArtifactRef
    exit_code: int

    def tool_result(self) -> JobToolResult:
        return JobToolResult(
            {"exit_code": self.exit_code, "output_bytes": self.output_ref.size},
            (self.output_ref,),
        )

    def retained_bytes(self) -> int:
        ref = self.output_ref
        return (
            sys.getsizeof(self)
            + sys.getsizeof(self.exit_code)
            + sys.getsizeof(ref)
            + sys.getsizeof(ref.__dict__)
            + sum(
                sys.getsizeof("") + 4 * len(value)
                for value in (
                    ref.id,
                    ref.media_type,
                    ref.name,
                    ref.sha256,
                )
            )
            + sys.getsizeof(ref.kind)
            + sys.getsizeof(ref.size)
        )


class ShellRunner:
    """Runs one background SHELL job through the shared shell executor."""

    def __init__(
        self,
        spec: ShellJobSpec,
        *,
        artifacts: ArtifactStorePort,
        sandbox: ShellExecutor | None = None,
    ) -> None:
        self.sandbox = sandbox
        self.spec = spec
        self.artifacts = artifacts

    async def run(self, job: Job) -> ShellJobResult:
        result = await run_shell_command(
            self.spec.command,
            cwd=self.spec.cwd,
            sandbox=None if self.spec.escalated else self.sandbox,
            timeout_seconds=self.spec.timeout_seconds,
            artifacts=self.artifacts,
        )
        if result.exit_code:
            raise ShellCommandError(
                f"Command failed with exit code {result.exit_code}; output: {result.output_ref.id}",
                exit_code=result.exit_code,
                result=result,
            )
        return result

    async def cancel(self, job: Job) -> None:
        # Job cancellation cancels run(), which reaps the process.
        return None


async def start_shell(
    command: str,
    cwd: str | None = None,
    name: str | None = None,
    sandbox_permissions: Literal["use_default", "require_escalated"] = "use_default",
    justification: str | None = None,
    timeout_seconds: float = 0,
    *,
    sandbox: ShellExecutor | None = None,
    job_registry: JobsPort,
    artifacts: ArtifactStorePort,
    default_cwd: str | None = None,
) -> ToolSucceeded | ToolFailed:
    """Start a shell command in the background and return its job ID.

    The command runs independently of the current turn. Use ``wait_shell``
    when later work depends on completion, ``list_shells`` to inspect it
    without waiting, and ``read_shell`` to read captured output. Starting a
    background shell does not mean its command succeeded; check the returned
    status and exit code.
    For verification, preserve the check's exit code through any output
    pipeline or final summary command.

    Writes outside the sandbox fail read-only. When completing the user's
    request genuinely requires writing outside it, request
    ``sandbox_permissions=require_escalated`` with a justification.

    Args:
        command: Complete shell command to execute.
        cwd: Working directory. Defaults to the session workspace root.
        name: Optional short label for listing and debugging.
        sandbox_permissions: ``use_default`` runs inside the configured
            sandbox; ``require_escalated`` requests execution outside it.
        justification: Required explanation when requesting escalation.
        timeout_seconds: Runtime limit in seconds; 0 is unlimited.
    """
    if not command.strip():
        return _failure("invalid_command", "Command cannot be empty")
    if not math.isfinite(timeout_seconds) or timeout_seconds < 0:
        return _failure("invalid_arguments", "timeout_seconds must be finite and non-negative")
    if sandbox_permissions == "require_escalated":
        if not justification or not justification.strip():
            return _failure(
                "invalid_sandbox_request",
                ESCALATION_JUSTIFICATION,
            )
    try:
        spec = ShellJobSpec(
            command=command,
            cwd=shell_cwd(default_cwd, cwd) if default_cwd is not None else cwd,
            escalated=sandbox_permissions == "require_escalated",
            label=name or command,
            timeout_seconds=timeout_seconds,
        )
        job = await job_registry.create(
            spec=spec,
            owner="jobs.shell",
            name=name,
        )
    except JobRegistryClosed:
        return _failure("session_closing", "Session is closing")
    runner_sandbox = None if sandbox_permissions == "require_escalated" else sandbox
    job_registry.start(job.id, ShellRunner(spec, artifacts=artifacts, sandbox=runner_sandbox))
    return _success(f"Started {job.id}")


async def list_shells(
    status: str | None = None,
    *,
    job_registry: JobsPort,
) -> ToolSucceeded | ToolFailed:
    """List session-owned background shells with lightweight metadata.

    Never includes command output; use ``read_shell`` for text. Jobs are
    runtime state and do not survive session shutdown.

    Args:
        status: Optional filter: pending, running, completed, failed, cancelled.
    """
    status_filter = parse_job_status(status)
    summaries = job_registry.list(kind="shell", status=status_filter)
    payload = {
        "shells": [summary.model_dump(mode="json", exclude_none=True) for summary in summaries]
    }
    return _success(json.dumps(payload, ensure_ascii=False))


async def wait_shell(
    ids: list[str] | None = None,
    mode: Literal["all", "any"] = "any",
    timeout_ms: int | None = None,
    *,
    job_registry: JobsPort,
) -> ToolSucceeded | ToolFailed:
    """Wait for background shells to reach a terminal state.

    Returns only IDs, statuses, and exit codes — never command output. Use
    ``read_shell`` to inspect captured output after waiting.

    Args:
        ids: Shell job IDs to wait for. Omit to wait for any shell owned by
            this session.
        mode: ``all`` waits for every listed job; ``any`` returns on the first.
        timeout_ms: Maximum wait in milliseconds. Omit to wait indefinitely, or use 0 to poll.
    """
    if timeout_ms is not None and timeout_ms < 0:
        return _failure("invalid_wait", "timeout_ms must be non-negative")
    try:
        result = await job_registry.wait(
            ids or [],
            mode=mode,
            timeout=(timeout_ms / 1000) if timeout_ms is not None else None,
            kind="shell",
        )
    except JobNotFound:
        return _failure("shell_not_found", "Unknown shell job id")
    payload = _wait_payload(result)
    artifacts = tuple(
        output.output_ref for _, output in result.results if isinstance(output, ShellJobResult)
    )
    return ToolSucceeded(
        output=ToolOutput(
            parts=(TextPart(text=json.dumps(payload, ensure_ascii=False)),),
            artifacts=artifacts,
        )
    )


async def read_shell(
    id: str,
    stream: Literal["stdout", "stderr", "combined"] = "combined",
    cursor: int | None = None,
    max_bytes: int = 8000,
    *,
    job_registry: JobsPort,
    artifacts: ArtifactStorePort,
) -> ToolSucceeded | ToolFailed:
    """Read captured output from one background shell job.

    The shell runner captures combined stdout/stderr; ``stream`` selects the
    requested view (only ``combined`` differs from the raw capture today).
    Continue reading by passing the returned ``next_cursor``.

    Args:
        id: Shell job ID returned by start_shell.
        stream: Output stream to read. Defaults to combined output.
        cursor: Byte offset to start reading from.
        max_bytes: Maximum raw bytes to read (1..65536; default 8000).
    """
    del stream
    job = job_registry.get_or_none(id)
    if job is None or job.kind != "shell":
        return _failure("shell_not_found", f"Unknown shell job: {id}")
    result = job.result
    if not isinstance(result, ShellJobResult):
        if job.status in {"queued", "running"}:
            return _failure("shell_not_complete", "Shell output is not available yet")
        return _failure("shell_output_unavailable", "Shell job has no captured output")
    if not 1 <= max_bytes <= 65536 or (cursor is not None and cursor < 0):
        return _failure(
            "invalid_arguments",
            "cursor must be non-negative; max_bytes must be 1..65536",
        )
    start = min(cursor or 0, result.output_ref.size)
    data = b"".join(
        [
            chunk
            async for chunk in artifacts.read_chunks(
                result.output_ref,
                offset=start,
                limit=max_bytes,
            )
        ]
    )
    end = start + len(data)
    page = OutputPage(
        data=data.decode("utf-8", errors="replace"),
        next_cursor=end if end < result.output_ref.size else None,
        eof=end >= result.output_ref.size,
        truncated=end < result.output_ref.size,
    )
    return _success(json.dumps(asdict(page), ensure_ascii=False))


async def cancel_shell(
    id: str,
    *,
    job_registry: JobsPort,
) -> ToolSucceeded | ToolFailed:
    """Cancel one background shell job (idempotent).

    Args:
        id: Shell job ID returned by start_shell.
    """
    job = job_registry.get_or_none(id)
    if job is None or job.kind != "shell":
        return _failure("shell_not_found", f"Unknown shell job: {id}")
    result = await job_registry.cancel(id)
    return _success(f"Shell {id} {result.status}")


def _wait_payload(result: WaitResult) -> dict[str, JsonValue]:
    ready: list[dict[str, JsonValue]] = []
    results = dict(result.results)
    for summary in result.ready:
        item = summary.model_dump(mode="json", exclude_none=True)
        if summary.kind == "shell":
            output = results.get(summary.id)
            if isinstance(output, ShellJobResult):
                item["exit_code"] = output.exit_code
                item["output_artifact_id"] = output.output_ref.id
        ready.append(item)
    return {
        "ready": ready,
        "pending": list(result.pending),
        "timed_out": result.timed_out,
        "reason": result.reason,
    }


async def run_shell_command(
    command: str,
    *,
    artifacts: ArtifactStorePort,
    cwd: str | None = None,
    sandbox: ShellExecutor | None = None,
    timeout_seconds: float | None = 0,
) -> ShellJobResult:
    """Run a background command and retain its complete output."""
    async with capture_shell_command(
        command,
        artifacts=artifacts,
        cwd=cwd,
        sandbox=sandbox,
        timeout_seconds=timeout_seconds,
    ) as (output, exit_code, timed_out):
        ref = await adopt_shell_output(artifacts, output)
        result = ShellJobResult(output_ref=ref, exit_code=exit_code)
        if timed_out:
            raise ShellTimeoutError(timeout_seconds, result=result)
        return result


def shell_job_tools(job_registry, default_cwd, artifacts, select_executor) -> tuple[Tool, ...]:
    async def launch(**args):
        sandbox = (
            await select_executor()
            if args.get("sandbox_permissions") != "require_escalated"
            else None
        )
        return await start_shell(
            **args,
            sandbox=sandbox,
            job_registry=job_registry,
            default_cwd=default_cwd,
            artifacts=artifacts,
        )

    start = replace(
        Tool.from_function(
            start_shell,
            excluded_parameters=frozenset({"sandbox", "job_registry", "default_cwd", "artifacts"}),
        ),
        function=launch,
        sandbox_escape=sandbox_escape,
        kind="execute",
        disclosure_group="shell_jobs",
        grant_selectors=("command", "cwd", "sandbox_permissions"),
    )
    inspection = tuple(
        replace(
            Tool.from_function(function, excluded_parameters=frozenset(dependencies)),
            function=partial(function, **dependencies),
            kind="read",
            disclosure_group="shell_jobs",
        )
        for function, dependencies in (
            (list_shells, {"job_registry": job_registry}),
            (wait_shell, {"job_registry": job_registry}),
            (read_shell, {"job_registry": job_registry, "artifacts": artifacts}),
            (cancel_shell, {"job_registry": job_registry}),
        )
    )
    return (start, *inspection)
