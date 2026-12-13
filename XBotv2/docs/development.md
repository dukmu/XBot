# Development

Use the skill as the detailed development manual. This page keeps only the
repository-level workflow; plugin examples and XCore API details belong in the
skill so they are distributed with the matching runtime.

## Repository rules

Use `.venv`/`uv`, keep changes on a `dev-*` branch, preserve unrelated user
changes, and do not commit runtime sessions, logs, generated Web bundles, or
evaluation output. Do not add a compatibility shim merely to preserve an old
internal path.

The application wheel includes the repository's XCore source under its `xcore`
import name. Installing `xbotv2` resolves its third-party dependencies through
the package manager. It needs no separate XCore distribution. `XCore/` remains
the source and test location for the embedded core.

## Verification

Run focused tests first, then the appropriate core/integration suite:

```bash
.venv/bin/pytest -q
PYTHONPATH=XBotv2 .venv/bin/pytest XBotv2/tests/integration -q
PYTHONPATH=XBotv2 .venv/bin/python scripts/check_architecture.py --scope all
PYTHONPATH=XBotv2 .venv/bin/python scripts/audit_plugin_contracts.py --format tsv
git diff --check
```

The architecture scripts are independent developer audits, not pytest tests.
They parse source with AST and do not import application modules. Migrated
plugins define public declarations in `api/`, keep implementation in `impl/`,
and expose no package-root facade. The audits check cross-plugin imports
against that boundary and report remaining legacy declarations separately.
The [core](../core/doc/design.md) and [AgentLoop](../agentloop/doc/design.md)
owner guides describe canonical contracts, context assembly and runtime ownership.
Focused tests live beside their plugin; the default pytest discovery includes
them and the central integration/client suites. A green test suite does not prove interactive
Web/TUI behavior, provider interoperability, socket permissions, or
documentation accuracy.

## Embedded process composition

Use `XBotv2.runtime.open_runtime(paths=...)` for the same process startup used by
CLI, HTTP and ACP. It creates one root and mounts the loader's process facets.
Open a thread through `root.require(SESSIONS).open(OpenSession(...))`, which
returns its real Context. Resolve tools, loop execution, permissions or other
capabilities from their owning API keys on that Context.

Tests may pass `model_override` in `OpenSession` or register a provider adapter
through the public LLM directory before opening. There is no application
factory, parallel runtime service bag or session business-forwarding layer.

## Installed distribution checks

Build the single `xbotv2` wheel from a clean checkout. The wheel contains XCore
under its public `xcore` import name.

```bash
uv build --wheel --out-dir /tmp/xbot-wheels
uv venv /tmp/xbot-installed
uv pip install --python /tmp/xbot-installed/bin/python /tmp/xbot-wheels/xbotv2-*.whl
```

Run the installed `xbot` from outside the checkout with `PYTHONPATH` unset.
Check `xbot --help`, then start `xbot serve` with a disposable data directory,
query `/health` and `/sessions`, and shut it down. Startup must leave the
session list empty. For release verification, install the checked-in lock into
the new environment before installing the wheel.

```bash
uv export --locked --no-dev --no-emit-project --format requirements-txt \
  --output-file /tmp/xbot-dependencies.txt
uv pip sync --python /tmp/xbot-installed/bin/python /tmp/xbot-dependencies.txt
uv pip install --no-deps --python /tmp/xbot-installed/bin/python /tmp/xbot-wheels/xbotv2-*.whl
uv pip check --python /tmp/xbot-installed/bin/python
```

The base lock export installs the web search and fetch tools. Use
`uv sync --extra browser` for interactive browser development. Add
`--extra browser` to `uv export` when verifying the optional install.
Run `python -m playwright install chromium` with the browser-enabled interpreter
before exercising browser navigation.

Inspect the wheel for `XBotv2/xcore.yaml`, both packages' `py.typed` markers,
runtime documentation and the bundled plugin development skill. Tests, Web
source, `node_modules`, build intermediates and local runtime data must be
absent. If the distribution includes the Web interface, run `npm ci` as needed
and `npm run build` in `XBotv2/web` before building the wheel. The generated
`XBotv2/web_dist` index and assets are bundled from that build, and `xbot web`
serves them directly.

The focused runtime acceptance command exercises real CLI processes, the
loopback OpenAI-compatible provider, streamed tool execution and history/artifact
recovery after a process restart:

```bash
.venv/bin/python -m scripts.accept_runtime --root /tmp/xbot-acceptance
# Select an independently installed wheel's console entry point:
.venv/bin/python -m scripts.accept_runtime --root /tmp/xbot-wheel-acceptance \
  --xbot /tmp/xbot-installed/bin/xbot
```

Each root must be empty. Logs and `report.json` stay there. Run `.venv/bin/python -m scripts.accept_scope_shutdown --root /tmp/xbot-sse-exit`
to terminate a real server while its SSE connection remains open and verify
that the writer claim is released.

The earlier logging
matrix and Goal evaluator probes were removed from this script; passing this
command does not assert those behaviors or replace each plugin's own tests.

## Documentation maintenance

When a public contract, route, tree entry, state owner, or security behavior
changes, update the matching page and run a link/source-reference check. Keep
the API declarations and HTTP route table derived from the current source.
Use the [plugin design template](plugin-template.md) and update the owning
[plugin contract](plugins.md#bundled-plugin-contracts) when its loading, events,
model context, cache, or lifecycle changes. The bundled skill links to these
owners. Validate its [sample wheel](../.agents/skills/xbot-plugin-development/references/first-plugin.md#verify-a-wheel-outside-its-source-tree)
from the installed XBot distribution.

## Before a commit

Review whether the change introduced an unnecessary abstraction, optional
fallback, duplicated DTO, path join, serializer, or public export. Check that
the relevant behavior is documented, the tests exercise the public contract,
and the staged diff contains no unrelated changes.
