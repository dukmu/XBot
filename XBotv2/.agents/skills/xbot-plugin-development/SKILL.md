---
name: xbot-plugin-development
description: Explain, operate, diagnose, or extend the XBot Python Agent runtime. Use for XBot commands and settings, Agent roles and delegation, tools and approvals, session recovery, or XBot and XCore plugin development.
metadata:
  short-description: Use, diagnose, and extend XBot
---

# XBot product and development handbook

This is the handbook bundled with XBot Python. Read it when the user asks about
XBot itself, when a task requires understanding a runtime boundary, or when
developing a plugin or client. The skill is available to the Agent and through
the `/xbot-plugin-development` prompt command when Skills is enabled.

## Choose the reference for the task

| Task | Start here |
|---|---|
| Use the terminal, choose a provider, configure roles, delegate work, or recover a session | [Using XBot](references/using-xbot.md) |
| Explain who owns a capability, why a plugin loads, or where a change belongs | [Runtime architecture](references/xbot-architecture.md) and [owner contracts](../../../docs/plugins.md#bundled-plugin-contracts) |
| Build or review a plugin | [Installed example](references/first-plugin.md), [extension patterns](references/extension-patterns.md), and [design template](../../../docs/plugin-template.md) |
| Publish or consume an event | [Event publication](references/extension-patterns.md#publish-a-fact-or-intercept-a-hook) and [XCore dispatch](references/xcore-api.md#register-and-dispatch-events) |
| Add context, bound token use, or evaluate cache changes | [Context and cache](references/context-and-cache.md) |
| Locate a service, event, or public type | [XBot API](references/xbot-api.md) or [XCore API](references/xcore-api.md) |
| Inspect conversation history, recovery, artifacts, or plugin data | [Session and storage](references/session-trace.md) |
| Integrate a client, follow a stream, or answer approval requests | [Client/runtime](references/client-runtime.md) |
| Verify a change or a wheel install | [Development and usage guidance](references/usage-guidance.md) |

Read the relevant references on demand, relative to the skill directory
reported when the Skill loads. A slash invocation includes its source path.
This handbook ships with the installed
Python runtime. An existing source checkout is optional. When one is available,
use the matching `XBotv2/<owner>/api/`, `doc/`, and `tests/` to confirm exact
contracts. An installed runtime exposes its package and documentation through
`importlib.resources.files("XBotv2")`.

## Runtime facts that affect decisions

- Inspect the current thread and its available Tools. A tool or command listed
  in this handbook depends on its owner being mounted and on the active role
  and policy. Use `discover_tools` for grouped Tools and `/help` for human
  commands. Ask the user to invoke human commands when their action is needed.
- A subagent has its own thread, model context, live runtime, and pending
  approvals. Its ancestor chain limits available Tools, authorization, and
  Sandbox access. TUI displays child approvals and routes the response to the
  requesting thread. A user's approval can satisfy a request within that
  boundary.
- Session history and the model's working set serve different purposes.
  Compaction replaces the working set and preserves the stored transcript.
  Read older records or artifact ranges only when the task needs them.
- Each plugin owns its Tools, prompt contributions, settings, and data. Use
  its public API and the standard registry, event, interaction, and storage
  services. Retain source attribution for request-time notes and keep
  per-turn state out of stable system prompt components.
- Locate the interpreter and data directory that actually run XBot. In this
  repository use `.venv` and `uv`. An installed plugin uses the environment
  that owns `xbot`. Use a separate data directory for smoke tests and keep
  credentials in environment variables.
