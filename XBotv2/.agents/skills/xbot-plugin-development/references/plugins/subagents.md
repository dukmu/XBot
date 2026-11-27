# Subagents

Use `subagent` for spawning, listing and role discovery. `interact`
sends work, waits, interrupts, closes and resumes a direct child. HTTP clients
can invoke `subagent.spawn`, `subagent.list`, and `subagent.interact` via
the operation catalog. `SUBAGENT_CONTROL` is the mounted API.

Each child owns a live thread and its pending interactions. Closing releases
that runtime while keeping its archived history. The parent's effective Tools,
permissions and Sandbox define the boundary. TUI retrieves child approvals and
responds to the originating thread. See [product delegation](../using-xbot.md#delegate-and-approve-work)
and [client interactions](../client-runtime.md#typed-interactions).
