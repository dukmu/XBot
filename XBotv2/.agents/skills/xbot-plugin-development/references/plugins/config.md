# Config

Config owns the plugin tree overlays, settings and editable resources.
Use `SETTINGS` for loaded plugin values, `CONFIG_RESOURCES` for editing
resources, and `PLUGIN_CONFIG_CHANGED` for owner-supported live changes.
YAML editing checks syntax and declaration format, while the owning plugin
interprets its settings at load. The revision protects against overwriting
another edit. See [product setup](../using-xbot.md) and
[configuration routes](server-routes-config.md).
