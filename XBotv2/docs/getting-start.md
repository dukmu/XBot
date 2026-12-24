# Getting started

Use the interpreter that owns `xbot`:

```bash
uv add xbotv2
uv run xbot --help

# or
python -m pip install xbotv2
xbot --help
```

For a checkout, use `.venv/bin/python`/`.venv/bin/xbot` and set
`PYTHONPATH=XBotv2` only when running checkout source. Always choose an
explicit data directory and workspace for tests:

```bash
xbot once --provider mock --data-dir ./run-data --workspace ./workspace "Hello"
```

Interactive terminal use is `xbot tui` (also the default when no subcommand is
given). It starts a local API server unless `--server URL` points to an
existing one. `xbot serve` starts only the HTTP/SSE API; `xbot web` serves the
compiled Web client included in the release wheel; `xbot acp` runs the ACP carrier. Use `xbot --help` and
`xbot <mode> --help` for the installed version's flags. TUI history paging and
retention flags and its client plugin settings are summarized in
[clients](clients.md).

The base install includes `web_search` and `web_fetch`. For interactive browser
tools, install `xbotv2[browser]` in the same environment and run
`python -m playwright install chromium` before starting XBot.

An external plugin is a normal package. Its `impl/plugin.py` declares scope facet functions;
public declarations belong in `api/contracts.py`, `api/events.py`, and
`api/protocol.py`:

```text
weather-plugin/
├── pyproject.toml
├── src/weather_plugin/{api/,impl/plugin.py,doc/,tests/}
└── tests/
```

Publish a wheel and declare the plugin ID in its `pyproject.toml`:

```toml
[project.entry-points."xbot.plugins.v1"]
"example.weather" = "weather_plugin.impl.plugin"
```

Install the wheel into the same Python environment as XBot with `pip` or `uv`.
The package manager resolves the dependencies declared in the plugin's own
project. Enable it explicitly in a data or workspace `plugins.yaml` overlay:

```yaml
plugins:
  - id: weather
    name: pip:example.weather
    optional: true
```

An entry point identifies the module exposing the plugin's scope facets. The complete
XCore plugin lifecycle, plugin-owned Pydantic config models, test harness, package-data rules, and
overlay semantics are in the skill's [first-plugin guide](../.agents/skills/xbot-plugin-development/references/first-plugin.md).

An external plugin declares a thread facet and imports its required
services from their public owners.

```python
from pydantic import BaseModel
from xcore.api.context import Context
from XBotv2.agentloop.api.contracts import TOOLS
from XBotv2.core.api.tools import Tool, succeeded_text
from XBotv2.loader.api.facets import facet

class EchoConfig(BaseModel):
    prefix: str = "Echo"

@facet(inject=(TOOLS,), config=EchoConfig)
def mount_thread(ctx: Context, config: EchoConfig) -> None:
    def echo(text: str):
        """Return the configured prefix with the supplied text."""
        return succeeded_text(f"{config.prefix}: {text}")

    ctx.require(TOOLS).register(Tool.from_function(echo))
```

The same configuration model supplies the settings schema and validates the
configuration before `mount_thread`. Resources registered in that facet follow its
XCore lifecycle.

Configuration is one plugin tree, resolved before XCore starts:

```text
XBotv2/xcore.yaml
  → <data-dir>/config/plugins.yaml
  → <workspace>/.xbot/plugins.yaml
  → <data-dir>/sessions/<session_id>/config.yaml
  → in-memory launch overrides
```

The session document uses the same `plugins` overlay schema. Sandbox and
permissions are the `sandbox` and `permissions` plugin declarations, not
separate configuration files.

Resuming an existing session is independent of the caller's current directory.
The server restores the workspace recorded in that session, including its
workspace plugin configuration and runtime paths. A supplied launch workspace
sets the default for new sessions; it does not relocate a resumed session.

The bundled `mock` provider echoes input and needs no credentials. To work with
a real model, use `--provider` and configure that provider's credential. Set
`api_key_env` to the name of the variable to read when its adapter opens.

Provider `request_timeout_seconds` defaults to 60 seconds and configures SDK
transport timeouts (connection, read inactivity, write, and pool acquisition).
It is not a total generation deadline: reasoning, text, or SSE heartbeats that
keep arriving may keep a request alive for longer. A provider that sends nothing
while thinking can still hit the read timeout; increase the value for that
endpoint, or set it to `null` to disable transport timeouts.

Temporary connection failures and timeouts retry the current model request,
including interruptions during streaming. Set `XBOT_PROVIDER_MAX_RETRIES` on the server to change
the default of 16 retries after the initial attempt. Use `0` to disable retries
or `none` or `infinite` for unlimited retries. Each attempt gets its own
transport timeout. A prolonged outage can therefore take several minutes.
Cancel the turn to stop waiting, including during backoff.

While reconnecting, XBot keeps the last draft visible. As soon as the model
starts a replacement response, the TUI and Web UI replace that draft.
The model may choose different wording. Append-only ACP clients show a boundary
between attempts. Completed tool calls stay in history and are not executed
again. If retries run out, the last partial reply remains visible.
If Chat already sent its finish reason, a missing usage trailer leaves the
answer intact. Token measurements may be unavailable for that request.
