# Caption

## Plugin contract

### Loading and configuration

Tree `caption` is optional and does not opt into child threads. `CaptionConfig` defaults to local automatic captions of up to 60 characters and `model_caption: false`.

### Public surfaces and ownership

The tool exposes title get/set when allowed. Session owns the durable caption metadata. The Caption service chooses a local preview or invokes the configured model.

### Events and failure behavior

Listens to `BEFORE_CONTEXT_BUILD` and acts on a provisional title. Provider failures leave it eligible for a later turn. Model captions record an auxiliary usage observation.

### Model context and cache

The title is a UI selection fact. The default path changes no primary request messages. Model captions make one auxiliary request per attempted caption and must be measured separately.

### State and lifecycle

Title changes persist through thread metadata. Per-turn retry bookkeeping stays in the live thread. A delegated child keeps its parent-assigned title.

### Verification

Use `caption/tests/test_caption.py` for local fallback and retry. Real TUI caption tests verify the updated title and separate usage behavior.

Caption assigns a title from the first non-empty human message while the title is provisional. This runs locally by default. `model_caption: true` enables an auxiliary model request and records its usage. If that request returns empty text, the caption uses the same local preview. Provider failures allow a later turn to retry. Subagent threads keep the title assigned by their parent.

With `model_caption: true`, `model_route: null` follows the current
thread model. Set `model_route: {provider: opencode-go, model: deepseek-v4.1-flash}`
to borrow a specific route for title generation. The title output budget is
capped by that model's configured output limit.

The default enables `auto` and `allow_access`, uses a 60-character title, and caps automatic model captions at 4096 output tokens within the selected model's limit. The default permission policy allows the main Agent to call `caption` with `action: "get"` or `"set"` without prompting the user. Set `auto: false` to keep only manual captioning, or `allow_access: false` to remove the tool from the main Agent. Retry bookkeeping is runtime-local.

## Complete configuration example

Paste this overlay into the applicable [configuration file](../../loader/doc/design.md#configuration-files).

`auto` enables titles for new conversations. `model_caption` enables
model-generated titles. With `model_route: null` the caption uses the
thread model; a configured pair pins a separate model. `allow_access`
controls caption tool registration. `max_chars` bounds display length and
`output_tokens` caps the auxiliary request within the selected model's output
limit. A reasoning request uses the lowest configured effort, including
`none` when the model supports it.

```yaml
plugins:
- id: caption
  config:
    auto: true
    model_caption: false
    model_route: null
    allow_access: true
    max_chars: 60
    output_tokens: 4096
```

### Use an explicit catalog route


```yaml
plugins:
- id: caption
  config:
    model_route:
      provider: opencode-go
      model: deepseek-v4.1-flash
    model_caption: true
```
