# Compatibility and supported environments

The Python release line starts with the 0.0.2 candidate. Each interface has
its own version. An application version alone cannot select a wire format.

| Surface | Supported contract | Verification |
| --- | --- | --- |
| Installation | CPython 3.11 or later, XCore bundled in the wheel | Build from the sdist, install outside the checkout, run the CLI and plugin example |
| Configuration | YAML declaration list in `xcore.yaml` and overlays keyed by plugin ID | `tests/core/test_plugin_config_catalog.py` checks coverage, templates and revision conflicts |
| HTTP and SSE | `xbot.v4` for shared operations and `xbotv2.v3` for Python resources | Negotiate through `POST /hello`. See [HTTP API](http-api.md) for routes and stream envelopes |
| ACP | Protocol 1 over stdio | Inspect the capabilities in the initialization response. [ACP](../acp_plugin/doc/design.md) and `tests/acp` cover the editor flow |
| Persistence | SQLite user version 4, thread Rollout batch version 2 | [Upgrade and recovery](releases.md) and `scripts.verify_upgrade` |
| Extensions | `xbot.plugins.v1` package entry points, public owner APIs and XCore declarations | Build and run the [independent sample](../.agents/skills/xbot-plugin-development/references/first-plugin.md) |

## Compatibility rules

Within a supported protocol version, preserve existing field meanings, error
codes and event ordering. Introduce optional fields with defined defaults.
A client must tolerate new optional capabilities and unknown plugin events.
A change that invalidates an existing request or reply needs a new negotiated
version and a conformance case for both affected clients. An expired SSE
cursor requires a fresh snapshot and a subscription from its new cursor.
The client must not resubmit the last input merely to reconnect.

A plugin imports from its owners' `api` packages. The `v1` entry point covers
discovery and facet declarations. Select a tested host range separately in
the plugin's package metadata. Changes to a public hook must specify its
scope, trigger, payload and ordering, and how it affects the model prefix.
A breaking discovery or mount contract requires a new entry-point group.
Internal `impl` modules, database tables and Textual widget classes can change.

Built-in data and configuration changes run in the release migration before
plugin mount. Each step starts at the preceding released format. The upgrade
test uses the last stable tag and reopens both the upgraded installation and
a copy restored with the previous executable. Running an older executable
on a newer data directory is unsupported. See [storage](persistence.md).

Third-party packages own their data evolution. A plugin can keep a stable
record layout, store a document revision with its payload and convert the
document in a scoped write transaction before publishing the new state.
Check the old revision in that transaction, reject a newer unsupported
revision, and commit payload and revision together. Test an interrupted
conversion, a repeated open and an existing fork. Changing the SQL shape
under an already registered owner raises `schema_conflict`. The current
public store has no in-place DDL migration interface for external plugins.

## Platform boundary

The tested release environment is Linux x86-64 with CPython 3.13. File
storage requires POSIX locking, atomic replacement, directory synchronization
and a local filesystem suitable for SQLite WAL. The sandbox also requires
a functioning bubblewrap installation. Browser tools require the optional
Playwright package and a matching Chromium. The built Web client ships in
the wheel. Node and npm are needed only to rebuild it.

Termux, macOS and native Windows have no release certification for this
candidate. Native Windows lacks the current POSIX locking implementation.
Test the server, TUI, restart, migration and sandbox on each target before
adding it to the supported matrix. A mobile browser viewport test exercises
the Web client and says nothing about an Android terminal installation.
