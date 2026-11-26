"""Permission and sandbox policy overrides in the session YAML document."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from pydantic import JsonValue

from XBotv2.config.api.collection_edit import YamlOverlayDraft
from XBotv2.config.api.contracts import PatchPolicy, PluginConfigConflict
from XBotv2.config.api.overlay import checked_overlay, read_overlay_file
from XBotv2.core.api.paths import RuntimePaths
from XBotv2.loader.api.contracts import PluginOverlay, load_plugin_yaml
from XBotv2.persistence.api.files import write_text_atomic


def policy_revision(value: JsonValue) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def load_session_policy(paths: RuntimePaths, session_id: str) -> dict[str, JsonValue]:
    path = paths.session(session_id).config_file
    _, rows = _read_rows(path, read_overlay_file(path, "session").text)
    return _policies(rows)


def patch_session_policy(
    *, paths: RuntimePaths, session_id: str, patch: PatchPolicy
) -> dict[str, JsonValue]:
    """Apply policy edits under the same lock as an edit of the source YAML."""
    path = paths.session(session_id).config_file
    source = read_overlay_file(path, "session")
    with checked_overlay(path, source.revision):
        prefix, rows = _read_rows(path, source.text)
        current = _policies(rows)
        if patch.revision_key is not None:
            revision = policy_revision(current.get(patch.revision_key, {}))
            if revision != patch.expected_revision:
                raise PluginConfigConflict("Session policy changed; reload before saving")

        permissions = dict(
            patch.replace_permissions
            if patch.replace_permissions is not None
            else current.get("permissions", {})
        )
        explicit_empty_rules = "rules" in permissions and not permissions["rules"]
        rules = list(permissions.get("rules", []))
        for tool in (*patch.remove_permissions, *(patch.permissions or {})):
            pattern = re.escape(tool)
            rules = [rule for rule in rules if rule.get("tool_pattern") != pattern]
        for tool, decision in (patch.permissions or {}).items():
            rules.insert(0, {"tool_pattern": re.escape(tool), "decision": decision})
        if rules or explicit_empty_rules:
            permissions["rules"] = rules
        else:
            permissions.pop("rules", None)
        sandbox = dict(
            patch.replace_sandbox
            if patch.replace_sandbox is not None
            else current.get("sandbox", {})
        )
        for key in patch.remove_sandbox:
            sandbox.pop(key, None)
        sandbox.update(patch.sandbox or {})
        updated = {"permissions": permissions, "sandbox": sandbox}
        if patch.reset is not None:
            updated[patch.reset] = {}
        if all(updated[key] == current.get(key, {}) for key in updated):
            return current

        draft = YamlOverlayDraft(source.text)
        if prefix == ("plugins",) and load_plugin_yaml(draft.text) is None:
            newline = "\r\n" if "\r\n" in draft.text else "\n"
            if draft.text and not draft.text.endswith("\n"):
                draft.text += newline
            draft.text += "plugins: []" + newline
        for key, value in updated.items():
            if value == current.get(key, {}):
                continue
            index = next(
                (i for i, row in enumerate(rows) if row.get("id", row.get("name")) == key), None
            )
            if index is None:
                entry = {"id": key, "config": value}
                draft.add_plugin(prefix, rows, entry)
                rows.append(entry)
            else:
                target = (*prefix, f"[{index}]")
                draft.remove((*target, "config"))
                if value:
                    draft.put(target, "config", value)
        _, saved = _read_rows(path, draft.text)
        result = _policies(saved)
        if result != {key: value for key, value in updated.items() if value}:
            raise ValueError("Policy edit could not be applied to the session YAML")
        write_text_atomic(path, draft.text)
        return result


def _read_rows(path: Path, text: str) -> tuple[tuple[str, ...], list[dict[str, JsonValue]]]:
    document = load_plugin_yaml(text)
    if document is None:
        return ("plugins",), []
    if isinstance(document, list):
        prefix, rows = (), document
    elif isinstance(document, dict) and ("plugins" in document or "entries" in document):
        key = "plugins" if "plugins" in document else "entries"
        prefix, rows = (key,), document[key]
    else:
        raise ValueError(f"{path} must contain a plugin overlay")
    PluginOverlay.parse(document)
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError(f"{path} must contain plugin entries")
    return prefix, rows


def _policies(rows: list[dict[str, JsonValue]]) -> dict[str, JsonValue]:
    result = {}
    for row in rows:
        identity = row.get("id", row.get("name"))
        config = row.get("config")
        if identity in ("permissions", "sandbox") and isinstance(config, dict) and config:
            result[identity] = config
    return result
