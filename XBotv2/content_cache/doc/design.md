# Content cache

## Plugin contract

### Loading and configuration

Tree `content_cache` mounts a child-compatible thread facet with `artifacts` in the bundled composition. Threshold, preview and tail default to 48,000, 12,000 and 2,000 characters respectively.

### Public surfaces and ownership

The plugin transforms input and Tool outcomes through AgentLoop's hooks and produces ArtifactStore references. The artifact service owns authorized original bytes and range reads.

### Events and failure behavior

`PREPARE_INPUT`, `INPUT_ACCEPTED` and `AFTER_TOOL_CALL` are typed interceptors. Input preparation uses the supplied resource scope and distinguishes failed from uncertain commit.

### Model context and cache

Oversized content becomes a bounded preview and original reference at its first canonical appearance. This reduces input size without periodically rewriting historic messages. It is independent of the provider prompt cache.

### State and lifecycle

The durable conversation stores previews and logical references. Immutable originals live in ArtifactStore. Post-tool externalization does not repeat the completed Tool operation.

### Verification

Use `content_cache/tests/test_content_cache.py` for same-ID replay, cancelled publication and exact artifact bytes. Inspect preview length and references in the model request.

The bundled Agent plugin requires `artifacts`. `PREPARE_INPUT` runs
before durable acceptance and pending-input edits. Oversized human text is
encoded in bounded UTF-8 chunks and published as an immutable artifact; the
canonical input record contains its logical reference and a head/tail preview.
The full original is absent from rollout, inbox and consumed-message records.
Agentloop fingerprints the original request before preparation, so same-ID
retries compare original content even after consumption, editing, recovery or
policy changes. Editing creates a real new body version; retrying the same
edit compares its original content hash.

The preparation event carries an `AsyncExitStack`. Content cache enters the
artifact publication scope there. Agentloop retains the object after a
confirmed append or `CommitUncertain`; pre-log failure or cancellation removes
a newly published, unreferenced object after actual file I/O drains. Concurrent
publications of the same physical object share its lock. Input artifact write
failures propagate and prevent acceptance.

`INPUT_ACCEPTED` separately externalizes a new large body introduced by prompt
expansion. `AFTER_TOOL_CALL` externalizes oversized successful or failed tool
text. Tool externalization failures retain the original tool result. The
message or outcome carries logical references; model-facing rendering resolves
them in the active thread. Agent-authored tool arguments are unaffected.

`api/models.py` declares `ContentCachePolicy` and `ExternalizedContent`.
Defaults are `threshold_chars: 48000`, `preview_chars: 12000`, and
`tail_chars: 2000`; preview must not exceed threshold, and tail must not exceed
preview. For example, set `{"threshold_chars": 1000, "preview_chars": 500,
"tail_chars": 100}`. A preview changes model context and prefix-cache inputs.
There is no separate plugin state, command or tool.

When this plugin is disabled, inputs retain their original text and are subject
to persistence's configured record byte budget (8 MiB by default); an oversized
record fails explicitly. Core has no implicit externalization policy.

Image, attachment and externalized text publications are retained when inbox
acceptance commits or is uncertain. A failure before acceptance removes only
objects created by that input; existing objects are preserved.

## Complete configuration example

Paste this overlay into the applicable [configuration file](../../loader/doc/design.md#configuration-files).

All three limits are character counts. `threshold_chars` controls when
large content leaves the inline history. `preview_chars` and `tail_chars`
control the retained excerpts. The full object remains available through
the artifact tools.

```yaml
plugins:
- id: content_cache
  config:
    threshold_chars: 48000
    preview_chars: 12000
    tail_chars: 2000
```
