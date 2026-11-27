# Configuration HTTP

Editable documents use the `configuration.list`, `configuration.read`,
`configuration.validate`, and `configuration.apply` operations. An apply
includes the draft revision. YAML editing checks declaration syntax and retains
the source text. Unknown provider settings are handled by the owner as the
overlay loads.

Use the thread's `/configuration` resource to discover documents and its
`/plugin-config` resource for typed settings by scope. These routes belong
to the Config owner. See [Config](config.md) for the settings API.
