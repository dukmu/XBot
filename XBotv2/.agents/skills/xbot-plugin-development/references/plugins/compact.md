# Compact

Compact replaces the model working-set prefix with an attributed summary
and retains recent complete turns. The previous transcript stays available.
The summary preserves the goal, constraints, corrections, verified facts, and
unfinished work needed for the next turn. It uses AgentLoop's context compiler.

The `compact` Tool schedules the next build. The human `/compact` command
runs while the thread is idle. The automatic trigger uses the prepared request
and may retry once after a provider-classified context overflow. A selection
captures the history revision and source IDs before the atomic replacement.
See `XBotv2/compact/api/` for the owner types and metrics, and
[Session storage](../session-trace.md) for read surfaces.
