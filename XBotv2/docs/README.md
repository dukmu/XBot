# XBotv2 documentation

XBotv2 is a plugin-composed client/server Agent runtime. The bundled
[XBot product and development handbook](../.agents/skills/xbot-plugin-development/SKILL.md)
is also available as `/xbot-plugin-development` in the terminal. It gives
the Agent version-matched product guidance, runtime architecture, owner
and API references, and plugin development examples.

- [Using XBot](../.agents/skills/xbot-plugin-development/references/using-xbot.md)
  covers day-to-day use, recovery, delegation, and approvals.
- [Getting started](getting-start.md) covers installation and a minimal plugin.
- [Plugins](plugins.md) — tree and ownership map; details live in the skill.
- [Security](security.md) — sandbox and permission boundaries.
- [Persistence](persistence.md) — history, state, and artifacts.
- [HTTP API](http-api.md) — endpoint and wire contract reference.
- [Clients and runtime behavior](clients.md) — Textual TUI, command discovery,
  streaming, interactions, read-only thread views, and status/usage.
- [Compatibility and platforms](compatibility.md) covers versioning and support.
- [Releases and upgrades](releases.md) covers packaging, migrations and recovery.
- [Development](development.md) — repository workflow and verification.
- [`project/`](project/) — engineering behavior, backlog, and recorded findings.

Public contracts and owner docs live with their packages. The handbook links
to the relevant references so Agents can load them on demand.
