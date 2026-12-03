"""Upgrade the last development formats to the first stable release."""

import json
from pathlib import Path
import re
from sqlite3 import Connection

import yaml

from XBotv2.loader.api.contracts import PluginOverlay, load_plugin_yaml, plugin_document_entries


RELEASE = "0.0.1"
STORAGE_FROM, STORAGE_TO = 2, 3
_PATH_KEYS = ("external_read", "external_write", "workspace_read", "workspace_write", "resources")
_FRONTMATTER = re.compile(rb"\A---\r?\n(.*?)^---\r?\n", re.MULTILINE | re.DOTALL)


def upgrade(connection: Connection, paths, workspace: str | None, replace) -> None:
    settings = paths.settings_root or paths.data_dir
    global_config = paths.config_dir / "plugins.yaml"
    if workspace is None and global_config.is_file():
        document = load_plugin_yaml(global_config.read_text(encoding="utf-8"))
        workspace = next((
            patch.config.get("workspace_root")
            for patch in PluginOverlay.parse(document).patches
            if patch.id == "session" and isinstance(patch.config, dict)
        ), None)

    workspaces = {Path(workspace or ".").expanduser().resolve()}
    if connection.execute(
        "SELECT 1 FROM sqlite_schema WHERE name = 'data:session:sessions'"
    ).fetchone():
        workspaces.update(
            Path(saved).expanduser().resolve()
            for (saved,) in connection.execute('SELECT DISTINCT workspace FROM "data:session:sessions"')
            if saved
        )

    replace(global_config, _overlay_bytes)
    for overlay in sorted((settings / "sessions").glob("*/config.yaml")):
        replace(overlay, _overlay_bytes)
    agent_directories = {settings / ".agents"}
    for project in sorted(workspaces):
        replace(project / ".xbot" / "plugins.yaml", _overlay_bytes)
        agent_directories.add(project / ".agents")
    for directory in sorted(agent_directories):
        for path in sorted(directory.glob("*.md")):
            replace(path, _agent_bytes)

    upgrade_storage(connection)


def _overlay_bytes(raw: bytes) -> bytes | None:
    upgraded = upgrade_config(load_plugin_yaml(raw.decode("utf-8")))
    if upgraded is None:
        return None
    return yaml.safe_dump(upgraded, allow_unicode=True, sort_keys=False).encode("utf-8")


def _agent_bytes(raw: bytes) -> bytes | None:
    match = _FRONTMATTER.match(raw)
    if match is None or b"sandbox" not in match.group(1):
        return None
    upgraded = upgrade_agent(yaml.safe_load(match.group(1)))
    if upgraded is None:
        return None
    frontmatter = yaml.safe_dump(upgraded, allow_unicode=True, sort_keys=False).encode("utf-8")
    return raw[:match.start(1)] + frontmatter + raw[match.end(1):]


def _paths(config, existing):
    if not isinstance(config, dict):
        return None
    moved = {key: config[key] for key in _PATH_KEYS if key in config}
    if not moved:
        return None
    if not isinstance(existing, dict):
        raise ValueError("permissions settings must be a mapping")
    paths = existing.get("paths", {})
    if not isinstance(paths, dict):
        raise ValueError("permissions.config.paths must be a mapping")
    conflicts = sorted(key for key in moved.keys() & paths.keys() if moved[key] != paths[key])
    if conflicts:
        raise ValueError("conflicting sandbox and permissions path settings: " + ", ".join(conflicts))
    return (
        {key: value for key, value in config.items() if key not in moved},
        {**existing, "paths": {**moved, **paths}},
    )


def upgrade_config(document):
    entries = plugin_document_entries(document)
    by_id = {
        item.get("id", item.get("name")): item for item in entries
        if isinstance(item, dict) and isinstance(item.get("id", item.get("name")), str)
    }
    sandbox = by_id.get("sandbox", {})
    permissions = by_id.get("permissions")
    changes = _paths(sandbox.get("config", {}), permissions.get("config", {}) if permissions else {})
    if changes is None:
        return None
    PluginOverlay.parse(document, expand_env=False)
    if permissions is not None and permissions.get("disabled") and not sandbox.get("disabled"):
        raise ValueError("moving sandbox path settings requires an enabled permissions plugin")
    sandbox_config, permissions_config = changes
    updated = [
        {**item, "config": sandbox_config} if item is sandbox else
        {**item, "config": permissions_config}
        if item is permissions else item
        for item in entries
    ]
    if permissions is None:
        updated.append({"id": "permissions", "config": permissions_config})
    return {"plugins": updated}


def upgrade_agent(metadata):
    if not isinstance(metadata, dict) or not isinstance(metadata.get("plugin_config"), dict):
        return None
    plugins = metadata["plugin_config"]
    changes = _paths(plugins.get("sandbox", {}), plugins.get("permissions", {}))
    if changes is None:
        return None
    sandbox, permissions = changes
    return {**metadata, "plugin_config": {**plugins, "sandbox": sandbox, "permissions": permissions}}


def upgrade_storage(connection: Connection) -> None:
    old = connection.execute(
        "SELECT models FROM storage_domains WHERE owner = 'agentloop' AND version = 1"
    ).fetchone()
    if old is None:
        return
    definition = json.loads(old[0])
    connection.execute(
        'CREATE TABLE "data:agentloop:turn_ends" ('
        "_scope INTEGER NOT NULL REFERENCES storage_scopes(id) ON DELETE CASCADE, "
        "id TEXT NOT NULL, body BLOB NOT NULL, PRIMARY KEY (_scope, id)"
        ") STRICT, WITHOUT ROWID"
    )
    definition.append({
        "name": "turn_ends",
        "level": "thread",
        "fields": [
            {"name": "id", "type": "text", "nullable": False},
            {"name": "body", "type": "bytes", "nullable": False},
        ],
        "primary_key": ["id"],
        "indexes": [],
        "references": [],
    })
    connection.execute(
        "UPDATE storage_domains SET version = 2, models = ? WHERE owner = 'agentloop'",
        (json.dumps(
            sorted(definition, key=lambda model: model["name"]),
            ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        ),),
    )
