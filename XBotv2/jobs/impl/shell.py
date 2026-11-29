"""Launch background shell jobs and retain their output."""

from __future__ import annotations

import math
import sys
from dataclasses import dataclass, replace
from typing import Literal

from XBotv2.core.api.artifacts import ArtifactRef, ArtifactStorePort
from XBotv2.core.api.tools import Tool, ToolFailed, ToolSucceeded, failed_text, succeeded_text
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
    JobRegistryClosed,
    JobsPort,
    JobToolResult,
    OutputPage,
)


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
            {
                "exit_code": self.exit_code,
                "output_bytes": self.output_ref.size,
                "output_artifact_id": self.output_ref.id,
            },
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

    The command runs independently of the current turn. Use job with
    action wait to observe completion, get to check immediately, and read
    to page through output. Check the terminal state and exit code.
    For verification, preserve the check's exit code through any output
    pipeline or final summary command.

    Args:
        command: Complete shell command to execute.
        cwd: Working directory. Defaults to the session workspace root.
        name: Optional short label for listing and debugging.
        sandbox_permissions: Use the default executor. Select ``require_escalated`` only when
            this command needs host execution and a sandbox is active.
        justification: For escalation, explain why this command needs host execution.
        timeout_seconds: Runtime limit in seconds; 0 is unlimited.
    """
    if not command.strip():
        return failed_text("invalid_command", "Command cannot be empty")
    if not math.isfinite(timeout_seconds) or timeout_seconds < 0:
        return failed_text("invalid_arguments", "timeout_seconds must be finite and non-negative")
    if sandbox_permissions == "require_escalated":
        if not justification or not justification.strip():
            return failed_text(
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
        return failed_text("session_closing", "Session is closing")
    runner_sandbox = None if sandbox_permissions == "require_escalated" else sandbox
    job_registry.start(job.id, ShellRunner(spec, artifacts=artifacts, sandbox=runner_sandbox))
    return succeeded_text(f"Started {job.id}")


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


async def read_output_page(
    artifacts: ArtifactStorePort, ref: ArtifactRef, cursor: int, max_bytes: int
) -> OutputPage:
    start = min(cursor, ref.size)
    data = b"".join([
        chunk async for chunk in artifacts.read_chunks(ref, offset=start, limit=max_bytes)
    ])
    end = start + len(data)
    more = end < ref.size
    return OutputPage(
        data=data.decode("utf-8", errors="replace"),
        next_cursor=end if more else None,
        eof=not more,
        truncated=more,
    )


def shell_job_tool(job_registry, default_cwd, artifacts, select_executor) -> Tool:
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

    return replace(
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
