"""Configuration edits shared by the Sandbox command and approval tool."""

from XBotv2.config.api.contracts import SettingsPort


async def add_resource(settings: SettingsPort, path: str, access: str) -> None:
    snapshot = settings.plugin_config("sandbox")
    resources = [{"path": path, "access": access}, *snapshot.overrides.get("resources", [])]
    await settings.replace_plugin_config(
        "sandbox", snapshot.revision, {**snapshot.overrides, "resources": resources}
    )
