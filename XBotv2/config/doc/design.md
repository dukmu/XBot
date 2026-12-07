# Configuration

## Plugin contract

### Loading and configuration

Tree `config` mounts process and thread facets in the Agent and server profiles. The process needs `runtime_paths`. The thread publishes `SETTINGS`. `ConfigPluginConfig` includes `instructions` and `user`. Raw overlay edits apply at the next startup.

### Public surfaces and ownership

`SETTINGS` resolves a plugin by tree ID. `CONFIG_RESOURCES` registers owner configuration resources for the generic HTTP/TUI editor. A revision mismatch returns 409.

### Events and failure behavior

After a structured session settings write, Config emits `PLUGIN_CONFIG_CHANGED(PluginConfigChanged(plugin_id))` in each live thread. Owners decide how to reload. `COPY_SESSION` stages the session overlay and `SESSION_DISCARDING` removes it.

### Model context and cache

Effective user identity and instructions reach the context builder through `SETTINGS`. Changing those values or expanding a different runtime variable can change the system message. Editing an unrelated owner document contributes no model text.

### State and lifecycle

The raw YAML overlay is the persisted source. The write barrier and revision check serialize updates. Plugin forms write block-style YAML with four spaces per nesting level and retain the file's opening comments. The YAML source editor preserves text as entered, including other comments and manual formatting. JSON schema and Runtime variables are projections of the mounted owner and thread.

### Verification

Use `tests/integration/test_http_transport.py` to exercise session configuration revisions and resume. Compare an untouched session's request to one with a changed user name or instruction.

The Config plugin resolves built-in, global, workspace, and session overlays, expands runtime variables, and exposes the thread's settings through `SETTINGS`. Each mounted plugin validates and interprets its own configuration.

A plugin can read its effective settings, raw session overrides, and the revision of the session document. Its structured commands can replace those overrides with a revision check. Config serializes the update with other YAML writes, then emits `PLUGIN_CONFIG_CHANGED` in each live thread of that session. Each subscriber resolves the updated configuration with its own thread variables. Newly opened threads read the saved overlay during loading. Raw YAML editing follows the next-start application boundary.

The AgentLoop reads the shared user identity and memory through `SETTINGS.user_context()` and `SETTINGS.memory()`.

The process-level `CONFIG_RESOURCES` service lets owning plugins register a
namespace and contribute editable configuration resources. Clients enumerate
`GET /sessions/{session_id}/threads/{thread_id}/configuration`, then read or
save a resource at the same path followed by `/{resource_id}?scope=...`.
Documents carry the resource id, scope, revision, content, and optional JSON
schema. A stale revision is rejected with 409; unknown resources return 404.
Owners declare supported scopes, presentation format and when changes apply.
Config contributes schema-backed settings, the raw overlay, and the read-only Runtime variables resource. Plugin forms show the selected scope's overrides and the lower-layer values. The settings catalog preserves variable references in source configuration. The Runtime variables resource reads the active thread's `$${name}` values from the session. Agents contributes Agent definition documents. Other plugins register their own configuration resources with the same service.

Programmatic runtime overrides apply after file and per-launch overlays. The
process, session, and thread share these overrides through the scope loader.

## Complete configuration example

Paste this overlay into the applicable [configuration file](../../loader/doc/design.md#configuration-files).

Use `instructions` for standing instructions sent in the system context. An empty
string adds no instructions. `user` supplies the four identity fields used by
clients and thread startup. Keep a stable `user_id` when changing the visible
`user_name`.

```yaml
plugins:
- id: config
  config:
    instructions: ''
    user:
      user_id: default-user
      user_name: User
      platform: terminal
      session_type: interactive
```
