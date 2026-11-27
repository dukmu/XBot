# Configuration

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
