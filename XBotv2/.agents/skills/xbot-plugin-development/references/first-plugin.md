# Build and install an independent plugin

The [release-note sample](../assets/release-note/pyproject.toml) can be
copied into a separate project. It saves one bounded value per thread,
exposes grouped model tools and a human read command, and publishes a typed
event after a committed change. It is small enough to use as a starting
project for a different feature.
The [sample design](../assets/release-note/doc/design.md) fills in the same
six contract sections used by bundled plugins.

## Locate the installed sample

Use the same interpreter that runs XBot. This prints the bundled sample
directory from a wheel or editable installation.

```bash
python -c 'from importlib.resources import files; print(files("XBotv2").joinpath(".agents", "skills", "xbot-plugin-development", "assets", "release-note"))'
```

Copy that directory into an independent workspace such as
`./release-note`. The distribution is `xbot-release-note-example`, the
import package is `xbot_release_note`, and the configured tree ID is
`example-release-note`. The package looks up a process-owned schema and
mounts a thread service with the active writer lease. Its public event is
in `src/xbot_release_note/api.py` and activation is in
`src/xbot_release_note/plugin.py`.

## Wire a facet and load the module

A wheel's `[project.entry-points."xbot.plugins.v1"]` declaration names a
**module**, for example `"example.release-note" = "xbot_release_note.plugin"`.
Declare `mount_process`, `mount_session`, or `mount_thread` with
`@facet` from `XBotv2.loader.api.facets`. Put required service keys in
`inject`, optional keys in `optional`, and exported keys in `provide`.
Set `config` to the Pydantic model for typed settings. A missing facet
is skipped. Missing required services prevent a declared facet from
activating.
The loader rejects an entry point with zero or multiple matching
distributions, or one that resolves to a symbol instead of a module.

Install the wheel in the XBot environment and add the entry to
`<data-dir>/config/plugins.yaml`. The `pip:` suffix matches the entry
point name, while `id` is the key used in later configuration overlays.

```yaml
- id: example-release-note
  name: pip:example.release-note
  optional: true
  profiles: [agent, server]
  config:
    max_characters: 400
```

Set `optional: false` for a dependency whose failure must stop that
runtime. An optional activation failure drains that facet. Review startup
logs if it disappears. `--no-plugins` excludes optional entries from the
Agent composition. The example uses the default of mounting on primary
threads. Set `supports_subagents=True` on a thread facet with a defined
delegated use.

An embedded host can also pass `plugin_dirs=[path]` to
`XBotv2.runtime.open_runtime`. Directory discovery expects
`<path>/<package>/impl/plugin.py` and adds optional entries. For a wheel
use the entry point above. An installed module of another shape can be
selected by its explicit module name in `name`.

## Verify a wheel outside its source tree

Build the sample and install it with the intended XBot release in a fresh
environment. These commands start in a directory containing the copied
`release-note` project and an XBot wheel from the same release.

```bash
uv build --wheel ./release-note --out-dir ./wheels
uv venv ./.venv
uv pip install --python ./.venv/bin/python ./xbotv2-0.2.0-py3-none-any.whl ./wheels/xbot_release_note_example-0.1.0-py3-none-any.whl
env -u PYTHONPATH ./.venv/bin/python ./release-note/verify.py
```

`verify.py` uses the bundled mock provider and a fresh disposable data root.
It checks installed entry-point metadata, real discovery and Tool execution,
one publication for two identical saves, stable system instructions across
requests, the attributed tail note, the absence of registrations on a child
thread and with optional plugins disabled, and the persisted result through
the human command after process restart for both the source and a session fork.
Expected output ends with
`Verified tool discovery, execution, events, request stability and restart.`
This is a structural cache test. Follow [Context and cache](context-and-cache.md)
for measurement with an actual provider.

## Try the human surface

The adjacent `plugins.yaml` is a smoke configuration. It scripts provider
replies to call `discover_tools` then `save_release_note`, and explicitly
allows only the three sample tool names in its test-specific permissions
overlay. Use it with a separate data directory.

```bash
mkdir -p ./sample-data/config ./sample-workspace
cp ./release-note/plugins.yaml ./sample-data/config/plugins.yaml
./.venv/bin/xbot once --provider mock --data-dir ./sample-data --workspace ./sample-workspace "Save today's release note"
./.venv/bin/xbot session list --data-dir ./sample-data
./.venv/bin/xbot once --provider mock --data-dir ./sample-data --workspace ./sample-workspace --session SESSION_ID /release-note
```

The first command reports `[save_release_note succeeded] Release note saved.`
on stderr. Replace `SESSION_ID` with the listed ID. The last command prints
`Fix release notes in the wheel.` from plugin storage. `xbot once` routes a
registered server command before submitting a model request.

For a new plugin, copy the sample, change its distribution, package, entry
point, schema owner, and tool and command names together. Remove the smoke
permission rules and mock provider overlay from deployment configuration.
Document real defaults and failure behavior with the
[plugin template](../../../../docs/plugin-template.md).
