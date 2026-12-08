"""Document operations for raw plugin overlays, including startup repair."""

import hashlib
from contextlib import contextmanager
from dataclasses import dataclass, replace
from itertools import takewhile
from pathlib import Path

import yaml

from XBotv2.config.api.contracts import PluginConfigConflict, PluginConfigScope
from XBotv2.core.api.file_io import lock_text_document, read_text_document, write_text_atomic
from XBotv2.loader.api.contracts import load_plugin_yaml, plugin_document_entries


@dataclass(frozen=True)
class PluginOverlayDocument:
    scope: PluginConfigScope
    revision: str
    text: str
    source: Path | None = None


class InvalidOverlayDocument(ValueError):
    pass


def read_overlay_file(path: Path, scope: PluginConfigScope) -> PluginOverlayDocument:
    content = read_text_document(path)
    return PluginOverlayDocument(
        scope=scope,
        revision=_revision(content),
        text=content.decode("utf-8") if content is not None else "plugins: []\n",
        source=path,
    )


def write_overlay_file(path: Path, document: PluginOverlayDocument) -> PluginOverlayDocument:
    with checked_overlay(path, document.revision):
        validate_overlay_document(document.text)
        write_text_atomic(path, document.text)
        return replace(document, revision=_revision(document.text.encode("utf-8")), source=path)


def _source_entry(text, plugin_id):
    document = load_plugin_yaml(text)
    if document is None:
        return ("plugins",), (), None
    rows = plugin_document_entries(document)
    if not all(isinstance(row, dict) for row in rows):
        raise ValueError("Plugin overlay entries must be mappings.")
    prefix = tuple(document) if isinstance(document, dict) else ()
    index = next(
        (i for i, row in enumerate(rows) if (row.get("id") or row.get("name")) == plugin_id),
        None,
    )
    return prefix, rows, index


def overrides_from(document: PluginOverlayDocument, plugin_id: str) -> dict:
    _, rows, index = _source_entry(document.text, plugin_id)
    return dict(rows[index].get("config", {})) if index is not None else {}


class _BlockYaml(yaml.SafeDumper):
    def increase_indent(self, flow=False, indentless=False):
        return super().increase_indent(flow, indentless=False)


def edit_plugin_overrides(
    document: PluginOverlayDocument,
    plugin_id: str,
    overrides: dict,
) -> PluginOverlayDocument:
    prefix, rows, index = _source_entry(document.text, plugin_id)
    if (rows[index].get("config", {}) if index is not None else {}) == overrides:
        return document
    rows = list(rows)
    if index is None:
        rows.append({"id": plugin_id, "config": overrides})
    else:
        entry = rows[index] = dict(rows[index])
        if overrides:
            entry["config"] = overrides
        else:
            entry.pop("config", None)
    data = {prefix[0]: rows} if prefix else rows
    text = yaml.dump(data, Dumper=_BlockYaml, indent=2, allow_unicode=True,
                     default_flow_style=False, sort_keys=False)
    newline = "\r\n" if "\r\n" in document.text else "\n"
    preamble = "".join(takewhile(
        lambda line: not line.strip() or line.lstrip().startswith("#"),
        document.text.splitlines(keepends=True),
    ))
    if preamble and not preamble.endswith("\n"):
        preamble += newline
    return replace(document, text=preamble + text.replace("\n", newline))


def validate_overlay_document(text: str) -> None:
    try:
        entries = plugin_document_entries(load_plugin_yaml(text))
        if any(not isinstance(entry, dict) for entry in entries):
            raise TypeError("Plugin overlay entries must be mappings")
    except yaml.MarkedYAMLError as exc:
        mark = exc.problem_mark
        location = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        raise InvalidOverlayDocument(f"Invalid plugin YAML{location}: {exc.problem}") from exc
    except (TypeError, ValueError, yaml.YAMLError) as exc:
        raise InvalidOverlayDocument(f"Invalid plugin overlay: {exc}") from exc


def overlay_revision(path: Path) -> str:
    return _revision(read_text_document(path))


def _revision(content: bytes | None) -> str:
    return hashlib.sha256(content or b"").hexdigest()


@contextmanager
def checked_overlay(path: Path, revision: str):
    try:
        with lock_text_document(path):
            if overlay_revision(path) != revision:
                raise PluginConfigConflict("Plugin overlay changed on disk; reload before saving.")
            yield
    except FileExistsError as exc:
        raise PluginConfigConflict(str(exc)) from exc
