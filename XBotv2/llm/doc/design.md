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

`LLM.acquire(provider_config, model_config)` returns a caller-owned `ProviderUse`; release it with `await use.close()`, or transfer it with `await MODEL.replace(use)`. Replacement consumes the supplied use even when it fails. Once the new binding has been installed, a failure while releasing the old client leaves the new binding in place; Agent selection records that choice before propagating the error or cancellation. `await MODEL.replace_override(provider)` binds an external provider whose cleanup remains the caller's responsibility. Partially consumed streams must be closed; their cleanup completes before the request's use is released.

`/provider [status|list|use <name>]`, `/model [status|list|use [<provider>] <model>]`, and `/effort [<level>]` use the Agent runtime. HTTP exposes `GET /providers` and thread-scoped `PUT .../provider` and `PUT .../effort` routes.

```python
from XBotv2.llm.api.contracts import MODEL
from XBotv2.llm.api.invoke import invoke_llm

response = await invoke_llm(ctx.require(MODEL), request)
```

Here `request` is a `ModelRequest`; the helper returns the completed auxiliary response.

OpenAI-compatible models can set `output_token_parameter` to `max_tokens` (the default) or `max_completion_tokens`. The selected generation output budget is sent under that field; this is independent of the model name. Use `max_completion_tokens` for the configured OpenAI GPT-5.6 models and `max_tokens` for DeepSeek. Configure `max_context_tokens`, `max_output_tokens`, `input_modalities`, and supported `effort` values for the actual endpoint and model. For LM Studio these depend on the locally loaded model and its server settings.

The bundled tree selects OpenCode Go with `deepseek-v4.1-flash`, text and image input, and `high` effort. It reads `OPENCODEGO_API_KEY` on selection. The `x-opencode-session` header uses the same `$${session_id}` expansion as other configuration values. The direct provider entries read `MINIMAX_API_TOKEN`, `DEEPSEEK_API_KEY`, `OPENAI_API_KEY`, and `ANTHROPIC_API_KEY` when selected. Explicit `$${env:NAME}` references still require that variable at configuration load.

MiniMax uses the China endpoint. The bundled MiniMax presets enable adaptive thinking. MiniMax M3.1 Flash and Claude Sonnet 5.5 expose `low` through `max` effort using the Messages API's `output_config.effort`. The OpenCode Go and MiniMax presets use a 32,768-token request budget that includes reasoning and answer tokens. OpenCode Go and native DeepSeek use `reasoning_effort`, with `none` disabling thinking. OpenAI reasoning models omit sampling parameters and use `max_completion_tokens`.

The example model metadata was checked on 2026-10-28 against the official [OpenAI GPT-5.6 model pages](https://developers.openai.com/api/docs/models/gpt-5.6-sol), [OpenAI Chat Completions reference](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create), [DeepSeek model catalog](https://api-docs.deepseek.com/api/list-models/) and [Chat Completions reference](https://api-docs.deepseek.com/api/create-chat-completion/), [MiniMax Anthropic API](https://platform.minimax.cn/docs/api-reference/text-anthropic-api), and [Claude Sonnet 5.5](https://platform.claude.com/docs/en/models/sonnet-5-5/overview). Provider availability and limits can change.
