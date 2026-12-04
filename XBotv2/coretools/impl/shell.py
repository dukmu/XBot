"""The foreground shell tool."""

from __future__ import annotations

import math
from dataclasses import replace
from typing import Literal

from XBotv2.core.api.parts import TextPart
from XBotv2.core.api.tools import (
    Tool,
    ToolError,
    ToolFailed,
    ToolOutput,
    ToolSucceeded,
    failed_text,
)
from XBotv2.core.api.file_io import run_file_io
from XBotv2.core.api.process import (
    ESCALATION_JUSTIFICATION,
    adopt_shell_output,
    capture_shell_command,
    preview_shell_output,
    sandbox_escape,
    shell_cwd,
)


def shell_tool(*, default_cwd, artifacts, select_executor, max_timeout_seconds) -> Tool:
    async def shell(
        command: str,
        cwd: str | None = None,
        sandbox_permissions: Literal["use_default", "require_escalated"] = "use_default",
        justification: str | None = None,
        timeout_seconds: float | None = None,
    ) -> ToolSucceeded | ToolFailed:
        """Run a non-interactive shell command and return its output.

        Long output includes a preview and a complete artifact. The result
        contains the exit code when the command fails.

        Args:
            command: Complete shell command. Use real line breaks and put a heredoc terminator on its own line.
            cwd: Working directory. Relative paths are resolved from the workspace.
            sandbox_permissions: Use the default executor. Select ``require_escalated`` only when
                this command needs host execution and a sandbox is active.
            justification: For escalation, explain why this command needs host execution.
            timeout_seconds: A positive timeout no higher than the configured maximum.
        """
        if not command.strip():
            return failed_text("invalid_command", "Command cannot be empty")
        timeout = max_timeout_seconds if timeout_seconds is None else timeout_seconds
        if not math.isfinite(timeout) or not 0 < timeout <= max_timeout_seconds:
            return failed_text(
                "invalid_arguments", f"timeout_seconds must be > 0 and <= {max_timeout_seconds}s"
            )
        if sandbox_permissions == "require_escalated" and not (justification or "").strip():
            return failed_text("invalid_sandbox_request", ESCALATION_JUSTIFICATION)
        executor = await select_executor() if sandbox_permissions == "use_default" else None
        try:
            async with capture_shell_command(
                command,
                artifacts=artifacts,
                cwd=shell_cwd(default_cwd, cwd),
                sandbox=executor,
                timeout_seconds=timeout,
            ) as (path, exit_code, timed_out):
                size = (await run_file_io(path.stat)).st_size
                if size <= 8000:
                    data = await run_file_io(path.read_bytes)
                    preview = data.decode("utf-8", errors="replace") or "(no output)"
                    output = ToolOutput(parts=(TextPart(text=preview),))
                else:
                    ref = await adopt_shell_output(artifacts, path)
                    preview = await preview_shell_output(artifacts, ref)
                    output = ToolOutput(parts=(TextPart(text=preview),), artifacts=(ref,))
        except Exception as error:
            return failed_text("command_failed", str(error))
        if timed_out:
            return ToolFailed(
                error=ToolError(
                    code="tool_timeout", message=f"Shell command timed out after {timeout}s"
                ),
                output=output,
            )
        if exit_code:
            return ToolFailed(
                error=ToolError(
                    code="command_failed",
                    message=f"Command failed with exit code {exit_code}",
                    details={"exit_code": exit_code},
                ),
                output=output,
            )
        return ToolSucceeded(output=output)

    return replace(
        Tool.from_function(shell),
        kind="execute",
        sandbox_escape=sandbox_escape,
        grant_selectors=("command", "cwd", "sandbox_permissions"),
    )
