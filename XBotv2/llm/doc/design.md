# LLM

## Plugin contract

### Loading and configuration

Tree `llm` mounts a process directory and thread bindings in Agent/server profiles. `MountLlmConfig` validates each configured provider. The bundled default and model limits are in `xcore.yaml`.

### Public surfaces and ownership

`LLM` resolves provider/model config; `MODEL` streams the active binding. `llm.api.invoke.invoke_llm` handles a completed auxiliary exchange. Agents owns user-facing selection.

### Events and failure behavior

Provider streams yield deltas and terminal outcomes. Adapter errors become normalized `ProviderError` values. Auxiliary callers publish `AUXILIARY_USAGE_OBSERVED` with their source; AgentLoop publishes primary exchange usage.

### Model context and cache

Adapters serialize model messages, schemas, routing headers and generation settings. A different model, route, schema or system prefix can change provider hits. Measure normalized read and creation counters per exchange.

### Tool discovery and prompt caching

Each model in `plugins[].config.providers.<name>.models` can set these two
fields. The shipped model entries in [xcore.yaml](../../xcore.yaml) include both.

| Route | tool_discovery | cache_control |
|---|---|---|
| Chat Completions, OpenCode Go, llama-server, unverified gateways | `portable` | `automatic` |
| OpenAI Responses with client tool search | `native` | `automatic` |
| Anthropic Messages with client tool references and automatic breakpoints | `native` | `explicit` |
| A small direct catalog | `static` | `automatic` |

Omitted settings default to `portable` and `automatic`. A compatible URL alone
does not establish support for native search. Set the fields on the actual model
entry. Model lists in an override replace the lower layer's list.

`ModelRequest.tools` contains the base functions for that step.
`deferred_tools` carries the permitted candidates separately. The runtime
records both on header changes. The candidate catalog is excluded from the
base schema token estimate. A search adds a normal result to history.
Only roles with discovery and grouped tools need a deferred catalog.

- Portable routes expose a fixed `call_tool(name, arguments)` function.
  The adapter decodes it before execution and re-encodes it when sending
  history. Hooks, permission requests, logs and clients use the real name
  and call ID. Invalid or disabled targets cannot be invoked via the wrapper.
- [Responses](https://developers.openai.com/api/docs/guides/tools-tool-search)
  maps client search to `discover_tools` and replays the matching
  `tool_search_call` and `tool_search_output` with the same call ID.
- [Anthropic](https://platform.claude.com/docs/en/agents-and-tools/tool-use/tool-search-tool)
  receives the full permitted catalog with `defer_loading` on optional tools.
  A search returns inline `tool_reference` blocks. Both native adapters check
  references against the current catalog on replay.
- Static routes send all permitted definitions directly on every step.

`explicit` adds Anthropic's top-level ephemeral cache marker. `automatic`
leaves caching to the service. `none` omits XBot cache markers and cannot
disable a provider's transparent caching. Protocol-specific `extra_body`
options still apply. Check actual cache reads per exchange. Schema stability
alone does not guarantee a hit.

### State and lifecycle

Equal resolved catalogs and compatible bindings share clients. Each live stream holds a use. Replacement acquires the new binding and releases the old one. The last user closes the client.

### Verification

Use `llm/tests/test_llm_client.py` to assert exact request and usage normalization, and `llm/tests/test_provider_runtime.py` for replacement and shutdown.

The LLM plugin owns provider configuration, adapter construction, model binding and provider selection. `LLM` exposes the provider directory and `MODEL` the active model stream via `api/contracts.py`. `api/invoke.py` executes a complete auxiliary request against a `ModelPort`; HTTP models are in `api/protocol.py`.

`discover_tools(query="list_models")` exposes one read-only model catalog tool.
Call `list_models` with no arguments for provider names and defaults, with a
`provider` for its models, or with `provider` and `model` for one entry. The
tool reads the calling thread's provider directory and returns capability
metadata. Registration and catalog changes do not put provider data into the
system prompt. Delegation applies its own explicit route policy.

It depends on core provider and stream contracts and on Agent runtime selection for commands. Provider adapters in `impl/` own vendor request formatting, streaming, errors and SDK connections. Scopes with identical provider catalogs share one directory. A process-wide pool shares clients with matching selected provider and model config, including expanded request headers. Each thread and active model stream holds its own use. The last use closes the client, and root shutdown drains the remaining streams before closing their clients. `LlmConfig` defaults to provider name `default` and an empty provider mapping. Each configured provider needs a default model listed in its models; its protocol defaults to `openai` and transport inactivity timeout to 60 seconds. Each model defaults to a 32,000-token context, no output limit and text input. The tree is resolved before plugin configuration is applied; selecting a provider or model changes the active thread binding.

Transient failures before or during output share one retry count per model
request. HTTP 400 is retried only for recognized transient error codes or types
such as `server_error`. Each attempt has its own transport inactivity timeout. Chat requires
a finish reason, Anthropic requires a stop reason or message_stop, and Responses
requires a terminal event. A lost Chat usage trailer preserves a finished choice.

After partial output the adapter keeps the existing draft until a replacement
attempt yields its first delta or completed response. It emits
`model_stream_restarted` immediately before that event. The loop discards only
uncommitted deltas, restarts text and reasoning offsets at zero, and preserves
the turn, step and previously committed tools. Cancellation, permanent failures
and exhausted retries leave the last draft intact. Auxiliary calls consume only
the final aggregate. A retry can incur additional provider charges.

`LLM.acquire(provider_config, model_config)` returns a caller-owned `ProviderUse`; release it with `await use.close()`, or transfer it with `await MODEL.replace(use)`. Replacement consumes the supplied use even when it fails. Once the new binding has been installed, a failure while releasing the old client leaves the new binding in place; Agent selection records that choice before propagating the error or cancellation. `await MODEL.replace_override(provider)` binds an external provider whose cleanup remains the caller's responsibility. Partially consumed streams must be closed; their cleanup completes before the request's use is released.

`/provider [status|list|use <name>]`, `/model [status|list|use [<provider>] <model>]`, and `/effort [<level>]` use the Agent runtime. HTTP exposes `GET /providers` and thread-scoped `PUT .../provider` and `PUT .../effort` routes.

```python
from XBotv2.llm.api.contracts import MODEL
from XBotv2.llm.api.invoke import invoke_llm

response = await invoke_llm(ctx.require(MODEL), request)
```

Here `request` is a `ModelRequest`; the helper returns the completed auxiliary response.

Chat Completions adapters send the output budget using `output_token_parameter`.
`compatibility.replay_reasoning` sends the reasoning text saved on prior assistant messages as `reasoning_content`. The bundled DeepSeek and OpenCode Go routes enable it so continuation requests can carry the reasoning from earlier tool steps.
Use `max_tokens` for DeepSeek. The Responses adapter sends its budget as
`max_output_tokens`. Configure context size, output budget, input modalities,
and effort tiers for the endpoint and model. For LM Studio these depend on
the locally loaded model and server settings.

The bundled tree selects OpenCode Go with `deepseek-v4.1-flash`, text and image input, and `high` effort. It reads `OPENCODEGO_API_KEY` on selection. The `x-opencode-session` header uses the same `$${session_id}` expansion as other configuration values. The direct provider entries read `MINIMAX_API_TOKEN`, `DEEPSEEK_API_KEY`, `OPENAI_API_KEY`, and `ANTHROPIC_API_KEY` when selected. Explicit `$${env:NAME}` references still require that variable at configuration load.

MiniMax uses the China endpoint. The bundled MiniMax presets enable adaptive thinking. MiniMax M3.1 Flash and Claude Sonnet 5.5 expose `low` through `max` effort using the Messages API's `output_config.effort`. The OpenCode Go and MiniMax presets use a 32,768-token request budget that includes reasoning and answer tokens. OpenCode Go and native DeepSeek use `reasoning_effort`, with `none` disabling thinking. The bundled OpenAI models leave temperature unset and set reasoning effort through `reasoning.effort`.

The OpenAI routes follow the [GPT-6.2 Sol](https://developers.openai.com/api/docs/models/gpt-6.2-sol), [GPT-6.2 Astra](https://developers.openai.com/api/docs/models/gpt-6.2-astra), and [GPT-6.1 Terra](https://developers.openai.com/api/docs/models/gpt-6.1-terra) specifications. Earlier model metadata was checked against, [OpenAI Chat Completions reference](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create), [DeepSeek model catalog](https://api-docs.deepseek.com/api/list-models/) and [Chat Completions reference](https://api-docs.deepseek.com/api/create-chat-completion/), [MiniMax Anthropic API](https://platform.minimax.cn/docs/api-reference/text-anthropic-api), and [Claude Sonnet 5.5](https://platform.claude.com/docs/en/models/sonnet-5-5/overview). Provider availability and limits can change.

## Complete configuration example

Paste this overlay into the applicable [configuration file](../../loader/doc/design.md#configuration-files).

`default_provider` selects the route for new sessions. A provider entry names
its `protocol`, `base_url`, credential source, transport inactivity timeout,
request headers, default model and model catalog. `api_key_env` names an
environment variable; keep the key itself out of YAML. Runtime variables can
appear in headers, for example `"$${session_id}"`.

Each model declares its context capacity, per-response output budget,
supported input modalities, and optional generation controls. `effort` lists
selectable tiers and `reasoning_effort` selects the default tier. `temperature`
and `thinking` are adapter-specific and can be left null. `output_token_parameter`
chooses the Chat Completions parameter; Responses always sends
`max_output_tokens`. `extra_body` passes protocol-specific fields.
`mock_responses` is used by the local `mock` adapter.

For Chat Completions, tool replies stay together in call order. Images from
those replies follow the group as user content labelled with the original call
ID. This conversion only affects the outgoing request. Conversation history
keeps the images attached to their tool results.

`openai` is the Chat Completions protocol, `openai-responses` is Responses, and
`anthropic` uses Messages. The bundled OpenCode Go endpoint remains the
runtime default. The provider named `openai` uses Responses and GPT-6.2 Sol
by default. In the TUI, `/provider` and `/model` open the live catalog.

An Agent can call `discover_tools(group="models")` and then `list_models()`
for provider names and default models. Use `list_models(provider="opencode-go")`
to see the model names and their reasoning tiers. Entries with
`unavailable_reason` have a local configuration problem such as missing
credentials or an unknown adapter. The model picker and catalog tool use the
same runtime directory.

### Native llama-server

```yaml
plugins:
    - id: llm
      config:
          default_provider: local-llama
          providers:
              local-llama:
                  protocol: llama-server
                  base_url: http://127.0.0.1:8080
                  models: []
```

An empty `models` list enables discovery when the provider is mounted. XBot
reads `/models` and checks capacity with `/props`. Router models stay unloaded
during discovery. Only text models with a server-reported context capacity are
registered automatically. Set `models` explicitly to select an unloaded model
whose capacity is unavailable. The first discovered model is the default unless
`default_model` names another entry. Set `api_key_env` if the server requires
authentication. `/reload` refreshes the catalog after changing servers or models.

Conversation requests use the Anthropic Messages adapter at `/v1/messages`.
The same streaming decoder handles text, reasoning and structured tool calls.
Tool use requires a chat template with tool support and llama-server's Jinja
templating. Image input is selected from the server's advertised capabilities.
Standard mode disables thinking for templates that support it. Put additional
llama.cpp generation options in a model's `extra_body.extra_params` mapping.

The `configuration.setup_provider` operation belongs to LLM and returns an
updated YAML draft. It uses the configuration layer's generic YAML editing
helpers. It preserves the existing operation name and does not write files.

```yaml
plugins:
- id: llm
  config:
    default_provider: opencode-go
    providers:
      minimax:
        protocol: anthropic
        base_url: https://api.minimax.cn/anthropic
        api_key: null
        api_key_env: MINIMAX_API_TOKEN
        request_timeout_seconds: 60
        headers: {}
        default_model: MiniMax-M3
        models:
        - model: MiniMax-M3
          temperature: null
          max_context_tokens: 480000
          max_output_tokens: 32768
          output_token_parameter: max_tokens
          reasoning_effort: null
          effort: null
          thinking: adaptive
          input_modalities:
          - text
          - image
          extra_body: {}
          mock_responses: []
        - model: MiniMax-M3.1-Flash
          temperature: null
          max_context_tokens: 480000
          max_output_tokens: 32768
          output_token_parameter: max_tokens
          thinking: adaptive
          reasoning_effort: high
          effort:
          - low
          - medium
          - high
          - xhigh
          - max
          input_modalities:
          - text
          - image
          extra_body: {}
          mock_responses: []
      deepseek:
        protocol: openai
        base_url: https://api.deepseek.com
        api_key: null
        api_key_env: DEEPSEEK_API_KEY
        request_timeout_seconds: 60
        headers: {}
        default_model: deepseek-flash
        models:
        - model: deepseek-flash
          temperature: null
          max_context_tokens: 480000
          max_output_tokens: 393216
          output_token_parameter: max_tokens
          reasoning_effort: high
          effort:
          - none
          - low
          - high
          - max
          thinking: null
          input_modalities:
          - text
          - image
          extra_body: {}
          mock_responses: []
        - model: deepseek-v4-pro
          temperature: null
          max_context_tokens: 480000
          max_output_tokens: 393216
          output_token_parameter: max_tokens
          reasoning_effort: high
          effort:
          - none
          - low
          - high
          - max
          thinking: null
          input_modalities:
          - text
          extra_body: {}
          mock_responses: []
      opencode-go:
        protocol: openai
        base_url: https://opencode.ai/inference/go/openai/v1
        api_key: null
        api_key_env: OPENCODEGO_API_KEY
        request_timeout_seconds: 60
        headers:
          x-opencode-session: $${session_id}
        default_model: deepseek-v4.1-flash
        models:
        - model: deepseek-v4.1-flash
          temperature: null
          max_context_tokens: 480000
          max_output_tokens: 32768
          output_token_parameter: max_tokens
          reasoning_effort: high
          effort:
          - none
          - low
          - high
          - max
          thinking: null
          input_modalities:
          - text
          - image
          extra_body: {}
          mock_responses: []
      openai:
        protocol: openai-responses
        base_url: https://api.openai.com/v1
        api_key: null
        api_key_env: OPENAI_API_KEY
        request_timeout_seconds: 60
        headers: {}
        default_model: gpt-6.2-sol
        models:
        - model: gpt-6.2-sol
          temperature: null
          max_context_tokens: 480000
          max_output_tokens: 128000
          output_token_parameter: max_completion_tokens
          reasoning_effort: medium
          effort:
          - low
          - medium
          - high
          - xhigh
          - max
          thinking: null
          input_modalities:
          - text
          - image
          extra_body: {}
          mock_responses: []
        - model: gpt-6.3-astra
          temperature: null
          max_context_tokens: 480000
          max_output_tokens: 128000
          output_token_parameter: max_completion_tokens
          reasoning_effort: medium
          effort:
          - low
          - medium
          - high
          - xhigh
          - max
          thinking: null
          input_modalities:
          - text
          - image
          extra_body: {}
          mock_responses: []
        - model: gpt-6.1-terra
          temperature: null
          max_context_tokens: 480000
          max_output_tokens: 128000
          output_token_parameter: max_completion_tokens
          reasoning_effort: medium
          effort:
          - none
          - low
          - medium
          - high
          - xhigh
          - max
          thinking: null
          input_modalities:
          - text
          - image
          extra_body: {}
          mock_responses: []
        - model: gpt-5.6-luna
          temperature: null
          max_context_tokens: 480000
          max_output_tokens: 128000
          output_token_parameter: max_completion_tokens
          reasoning_effort: high
          effort:
          - none
          - low
          - medium
          - high
          - xhigh
          - max
          thinking: null
          input_modalities:
          - text
          - image
          extra_body: {}
          mock_responses: []
        - model: gpt-5.6-sol
          temperature: null
          max_context_tokens: 480000
          max_output_tokens: 128000
          output_token_parameter: max_completion_tokens
          reasoning_effort: high
          effort:
          - none
          - low
          - medium
          - high
          - xhigh
          - max
          thinking: null
          input_modalities:
          - text
          - image
          extra_body: {}
          mock_responses: []
        - model: gpt-5.6-terra
          temperature: null
          max_context_tokens: 480000
          max_output_tokens: 128000
          output_token_parameter: max_completion_tokens
          reasoning_effort: high
          effort:
          - none
          - low
          - medium
          - high
          - xhigh
          - max
          thinking: null
          input_modalities:
          - text
          - image
          extra_body: {}
          mock_responses: []
      anthropic:
        protocol: anthropic
        base_url: https://api.anthropic.com
        api_key: null
        api_key_env: ANTHROPIC_API_KEY
        request_timeout_seconds: 60
        headers: {}
        default_model: claude-sonnet-5-5
        models:
        - model: claude-sonnet-5-5
          temperature: null
          max_context_tokens: 480000
          max_output_tokens: 128000
          output_token_parameter: max_tokens
          reasoning_effort: high
          effort:
          - low
          - medium
          - high
          - xhigh
          - max
          thinking: null
          input_modalities:
          - text
          - image
          extra_body: {}
          mock_responses: []
      lmstudio:
        protocol: openai
        base_url: http://localhost:1234/v1
        api_key: lm-studio
        api_key_env: null
        request_timeout_seconds: 60
        headers: {}
        default_model: qwen/qwen3-1.7b
        models:
        - model: qwen/qwen3-1.7b
          temperature: null
          max_context_tokens: 32768
          max_output_tokens: 4096
          output_token_parameter: max_tokens
          reasoning_effort: null
          effort: null
          thinking: null
          input_modalities:
          - text
          extra_body: {}
          mock_responses: []
      mock:
        protocol: mock
        base_url: null
        api_key: null
        api_key_env: null
        request_timeout_seconds: 60
        headers: {}
        default_model: mock
        models:
        - model: mock
          temperature: null
          max_context_tokens: 32000
          max_output_tokens: 4096
          output_token_parameter: max_tokens
          reasoning_effort: null
          effort: null
          thinking: null
          input_modalities:
          - text
          extra_body: {}
          mock_responses: []
```
