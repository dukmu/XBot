"""Document operations for raw plugin overlays, including startup repair."""

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
from pathlib import Path

import yaml

from XBotv2.config.api.contracts import PluginConfigConflict, PluginConfigScope
from XBotv2.loader.api.contracts import load_plugin_yaml
from XBotv2.persistence.api.files import lock_text_document, read_text_document, write_text_atomic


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
        source=path if content is not None else None,
    )


def write_overlay_file(path: Path, document: PluginOverlayDocument) -> PluginOverlayDocument:
    with checked_overlay(path, document.revision):
        validate_overlay_document(document.text)
        write_text_atomic(path, document.text)
        return read_overlay_file(path, document.scope)


def validate_overlay_document(text: str) -> None:
    try:
        document = load_plugin_yaml(text)
        if document is not None and not isinstance(document, (dict, list)):
            raise ValueError("Plugin YAML must contain a mapping or a list")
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
