"""Human commands for execution status and the active working set."""
from XBotv2.commands.api.contracts import Command, CommandResult, command_usage, guard_command, split_command_args

def build_loop_commands(loop):
    async def context(raw_args):
        args = split_command_args(raw_args)
        if args not in ([], ["tools"]):
            return command_usage("/context [tools]")
        snapshot = loop.latest_context
        if snapshot is None:
            return CommandResult("Run a turn in this thread to inspect its model request.")
        if args:
            return CommandResult(
                f"Tools ({len(snapshot.tools)}): " + (", ".join(snapshot.tools) or "none")
            )
        roles = ", ".join(
            f"{role} {snapshot.roles.get(role, 0)}"
            for role in ("system", "user", "assistant", "tool")
        )
        lines = [
            f"Latest model request · turn {snapshot.turn} · step {snapshot.step}",
            f"Model: {snapshot.provider}/{snapshot.model}",
            f"Messages: {sum(snapshot.roles.values())} ({roles})",
            f"Context: ~{snapshot.estimated_tokens} input tokens / {snapshot.context_window}",
        ]
        if snapshot.prompt_sources is None:
            lines.append("Prompt sources and compaction summaries: request modified by a hook")
        else:
            lines.append("Prompt sources: " + (", ".join(snapshot.prompt_sources) or "none"))
            lines.append(f"Compaction summaries: {snapshot.compaction_summaries}")
        lines.append(f"Tools: {len(snapshot.tools)} · /context tools")
        return CommandResult("\n".join(lines))

    async def status(raw_args):
        if raw_args.strip():
            return command_usage("/status")
        value = loop.status()
        return CommandResult("\n".join(("Session", f"  Title: {value.title}", f"  ID: {value.session_id}", f"  Thread: {value.thread_id}", f"  Workspace: {value.workspace_root}", f"  Agent: {value.agent}", "Runtime", f"  State: {value.status} ({'resumed' if value.resumed else 'new'})", f"  History: {value.turn_count} turns, {value.message_count} messages", f"  Queued inputs: {value.pending_inputs}", "Model", f"  Provider: {value.provider}", f"  Model: {value.model}", f"  Mode: {value.model_mode or 'default'}", f"  Context window: {value.context_window}")))
    async def clear(raw_args):
        if raw_args.strip():
            return command_usage("/clear")
        result = await loop.clear_history()
        return CommandResult(f"Cleared {result.removed_turns} conversation turns.", effects=("history", "thread", "sessions"))
    async def undo(raw_args):
        parts = split_command_args(raw_args)
        if len(parts) > 1:
            return command_usage("/undo [count]")
        try:
            count = int(parts[0]) if parts else 1
        except ValueError:
            return CommandResult("Undo count must be a positive integer.", status="error")
        if count < 1:
            return CommandResult("Undo count must be a positive integer.", status="error")
        await loop.undo_history(count)
        return CommandResult(f"Removed {count} conversation turn(s).", effects=("history", "thread", "sessions"))

    return (
        Command(
            "context",
            "Inspect the latest model request",
            handler=guard_command(context),
            usage="/context [tools]",
            exclusive=False,
        ),
        Command(
            "status",
            "Show current session and thread status",
            handler=guard_command(status),
            usage="/status",
        ),
        Command(
            "clear",
            "Clear conversation history",
            handler=guard_command(clear),
            usage="/clear",
            effects=("history", "thread", "sessions"),
        ),
        Command(
            "undo",
            "Remove recent conversation turns",
            handler=guard_command(undo),
            usage="/undo [count]",
            effects=("history", "thread", "sessions"),
        ),
    )
