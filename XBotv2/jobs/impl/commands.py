"""Human job command declarations and service binding factory."""

from __future__ import annotations

from XBotv2.jobs.api.contracts import JobsCommandPort

from XBotv2.commands.api.contracts import Command, CommandResult, command_usage, guard_command, split_command_args


_USAGE = "/jobs [ps] | /jobs stop <id> | /jobs stopall | /jobs history [id [offset]]"


def build_jobs_commands(jobs: JobsCommandPort, history=None) -> tuple[Command, ...]:
    async def jobs_command(raw_args: str) -> CommandResult:
        parts = split_command_args(raw_args)
        journal = history() if history is not None else None
        if parts[:1] == ["history"]:
            if journal is None:
                return CommandResult(
                    "Job history is available in upgraded shared sessions.", status="error"
                )
            result = await journal.review(tuple(parts[1:]))
            return CommandResult(result.message, status="ok" if result.ok else "error")
        if parts in ([], ["ps"]):
            views = jobs.views()
            message = (
                "No background jobs."
                if not views
                else "\n".join(f"{job.kind}  {job.id}  {job.state}  {job.label}" for job in views)
            )
            if journal is not None:
                message += "\n/jobs history to review saved jobs."
            return CommandResult(message)
        if len(parts) == 2 and parts[0] == "stop":
            if jobs.get_or_none(parts[1]) is None:
                return CommandResult(f"Unknown job: {parts[1]}", status="error")
            await jobs.cancel(parts[1])
            return CommandResult(
                f"Stopped background job {parts[1]}.",
                effects=("jobs",),
            )
        if parts == ["stopall"]:
            stopped = await jobs.stop_all()
            return CommandResult(
                f"Stopped {len(stopped)} background job(s).",
                effects=("jobs",),
            )
        return command_usage(_USAGE)

    return (
        Command(
            name="jobs",
            description="List or stop background jobs",
            handler=guard_command(jobs_command),
            effects=("jobs",),
            usage=_USAGE,
            examples=("/jobs", "/jobs stop job-3", "/jobs stopall"),
        ),
    )


__all__ = ["JobsCommandPort", "build_jobs_commands"]
