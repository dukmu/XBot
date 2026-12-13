"""Command execution, cancellation, and bounded output capture."""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from tempfile import TemporaryFile
from typing import Protocol

from XBotv2.core.api.artifacts import ArtifactKind
from XBotv2.core.api.tools import SandboxEscape


class ShellExecutor(Protocol):
    enabled: bool

    async def run_shell_to_file(
        self, command: str, output: Path, *, shell: str | None = None, cwd: str | None = None
    ) -> int: ...


ESCALATION_JUSTIFICATION = (
    "sandbox_permissions=require_escalated requires a non-empty explanation "
    "of why the command must run outside the sandbox."
)


def sandbox_escape(args) -> SandboxEscape | None:
    if args.get("sandbox_permissions") != "require_escalated":
        return None
    justification = str(args.get("justification") or "").strip()
    reason = "Sandbox escape requires approval."
    if justification:
        reason = f"Sandbox escape requires approval: {justification}"
    return SandboxEscape(argument="sandbox_permissions", reason=reason)


def shell_cwd(workspace: str, cwd: str | None) -> str:
    return str(Path(workspace) / Path(cwd or ".").expanduser())


def shell_invocation(shell: str, command: str) -> tuple[list[str], str | None]:
    if os.name == "nt":
        return [shell, "/c", command], None
    # Linux limits the size of each argv element. Large scripts can carry a
    # heredoc through stdin while the executed command still sees EOF on stdin.
    if len(command.encode("utf-8")) >= 128 * 1024:
        return [shell, "-lc", 'script=$(command cat && printf .) && eval "${script%.}"'], command
    return [shell, "-lc", command], None


@contextmanager
def process_input(content: str | None):
    if content is None:
        yield subprocess.DEVNULL
    else:
        with TemporaryFile() as stream:
            stream.write(content.encode("utf-8"))
            stream.seek(0)
            yield stream


@asynccontextmanager
async def capture_shell_command(command, *, artifacts, cwd, sandbox, timeout_seconds):
    """Keep the spool alive until its reaped output has been consumed."""
    deadline = timeout_seconds if timeout_seconds and timeout_seconds > 0 else None
    async with artifacts.spool_file() as output:
        timed_out = False
        try:
            async with asyncio.timeout(deadline):
                exit_code = await _run_shell_process(command, output, cwd=cwd, sandbox=sandbox)
        except TimeoutError:
            timed_out = True
            exit_code = -signal.SIGKILL
        yield output, exit_code, timed_out


async def adopt_shell_output(artifacts, output):
    return await artifacts.adopt_file(
        ArtifactKind.TOOL_RESULT,
        output,
        media_type="text/plain; charset=utf-8",
        name="Shell output",
        suffix=".txt",
    )


async def preview_shell_output(artifacts, ref):
    head_size, tail_size = 6000, 2000
    head = b"".join([chunk async for chunk in artifacts.read_chunks(ref, limit=head_size)])
    if ref.size <= head_size:
        return head.decode("utf-8", errors="replace") or "(no output)"
    tail = b"".join(
        [
            chunk
            async for chunk in artifacts.read_chunks(
                ref,
                offset=max(head_size, ref.size - tail_size),
                limit=tail_size,
            )
        ]
    )
    omitted = ref.size - len(head) - len(tail)
    marker = f"\n[… {omitted} bytes omitted; complete output: {ref.id} …]\n" if omitted else ""
    return head.decode("utf-8", errors="replace") + marker + tail.decode("utf-8", errors="replace")


async def _run_shell_process(command, output, *, cwd, sandbox) -> int:
    shell = _default_shell()
    if sandbox is not None and sandbox.enabled:
        return await sandbox.run_shell_to_file(command, output, shell=shell, cwd=cwd)
    args, content = shell_invocation(shell, command)
    with output.open("wb") as writer, process_input(content) as stdin:
        proc = subprocess.Popen(
            args,
            cwd=cwd,
            stdin=stdin,
            stdout=writer,
            stderr=subprocess.STDOUT,
            start_new_session=os.name == "posix",
        )
        try:
            await wait_process(proc)
        except BaseException:
            if proc.poll() is None:
                _signal_process(proc)
            await wait_process(proc)
            raise
    return proc.returncode


def _default_shell() -> str:
    variable = "COMSPEC" if os.name == "nt" else "SHELL"
    return os.environ.get(variable) or ("cmd.exe" if os.name == "nt" else "/bin/sh")


def _signal_process(proc: subprocess.Popen[bytes]) -> None:
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except ProcessLookupError:
        pass


async def wait_process(proc: subprocess.Popen[bytes]) -> None:
    while proc.poll() is None:
        await asyncio.sleep(0.05)
