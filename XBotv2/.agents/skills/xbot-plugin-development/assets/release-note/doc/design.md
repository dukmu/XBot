# Release Note example plugin

## Plugin contract

### Loading and configuration

The optional Agent/server tree entry `example-release-note` loads the wheel
module named by `pip:example.release-note`. The process facet binds its
domain through `PERSISTENCE`. The thread facet needs that domain,
`THREAD_INFO`, `SESSION_LEASE`, `TOOLS` and `COMMANDS`. It applies
`max_characters: 400` at mount and rejects values outside 1–4,000. The
thread facet does not opt into subagents. See the [facet source](../src/xbot_release_note/plugin.py).

### Public surfaces and ownership

The `release-notes` discovery group offers `save_release_note(text)` and
`read_release_note()`. The `/release-note` server command reads the same
record and rejects arguments. Permissions guards registered tools. The
example's [overlay](../plugins.yaml) allows the sample names for the
disposable smoke run.

### Events and failure behavior

After a changed record commits, the owning thread awaits
`emit(RELEASE_NOTE_SAVED, ReleaseNoteSaved(characters))`. Consumers import
the [same typed key](../src/xbot_release_note/api.py). The event contains
length only. An identical save emits nothing. A listener failure can make
the tool report a failure after commit. The next read still returns the
committed value. The event is live and has no replay.

### Model context and cache

`CONTEXT_COMPONENTS_BUILT` adds one fixed `system_rules` component with
source `example.release-note` while the facet is mounted. Once a note exists,
a bounded `RequestNote` after history exposes its character count. Reading
the full note is explicit. Discovery adds a schema to the next request.
Save and duplicate save keep the system message and revealed schemas
stable. With the plugin disabled its rules, notes and tools are absent.

### State and lifecycle

The owner stores one row keyed by `latest` per thread, using the session's
lease. Each save compares and writes inside one transaction. The hook
performs one bounded primary-key read and keeps a fixed working set.
`COPY_SESSION` copies scoped rows before the fork is published.
The fiber owns all listeners and registrations.

### Verification

Run [verify.py](../verify.py) in an environment with the example wheel
installed. It exercises discovery, standard tool dispatch, event routing,
duplicate save, request prefix stability, the child and disabled scopes, a fork and
reopening both sessions. The mock demonstrates request shape. Provider
cache hits are observed through actual provider exchanges.
