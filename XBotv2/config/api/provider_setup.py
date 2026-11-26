"""Prepare a provider selection in the user's existing plugin YAML draft."""

import json
import re

import yaml

from XBotv2.config.api.collection_edit import edit_outline_list, edit_outline_mapping
from XBotv2.config.api.outline import OutlineEdit, document_outline, edit_outline_value
from XBotv2.config.api.protocol import (
    ConfigurationProblem,
    ListEditRequest,
    MappingEditRequest,
    ProviderSetupRequest,
)
from XBotv2.loader.api.contracts import load_plugin_yaml


class ProviderDraft:
    def __init__(self, text: str) -> None:
        self.text = text

    def nodes(self):
        outline = document_outline(self.text)
        if outline.error:
            raise ValueError(outline.error.message)
        if outline.truncated:
            raise ValueError("Open this large configuration in the YAML editor.")
        return outline.nodes

    def find(self, path: tuple[str, ...]) -> int | None:
        nodes = self.nodes()
        start, end = 0, len(nodes)
        for depth, label in enumerate(path):
            index = next(
                (
                    i
                    for i in range(start, end)
                    if nodes[i].depth == depth and nodes[i].label == label
                ),
                None,
            )
            if index is None:
                return None
            start = index + 1
            end = next((i for i in range(start, end) if nodes[i].depth <= depth), end)
        return index

    def apply(self, edit: OutlineEdit) -> None:
        if edit.content is None:
            raise ValueError(edit.error.message if edit.error else "Unable to edit the YAML draft.")
        self.text = edit.content

    def put(self, parent: tuple[str, ...], key: str, value) -> None:
        literal = json.dumps(value, ensure_ascii=False)
        if (index := self.find((*parent, key))) is not None:
            self.apply(edit_outline_value(self.text, index, literal))
            return
        if parent:
            index, action = self.find(parent), "add"
        else:
            first = self.nodes()[0]
            index, action = 0, "add" if first.label == "(document)" else "add_sibling"
        if index is None:
            raise ValueError("Open this configuration in the YAML editor to edit its structure.")
        self.apply(
            edit_outline_mapping(
                MappingEditRequest(
                    content=self.text,
                    index=index,
                    operation=action,
                    value=f"{json.dumps(key, ensure_ascii=False)}: {literal}",
                )
            )
        )

    def add_plugin(self, path: tuple[str, ...], entries: list, config: dict) -> None:
        index = self.find(path or ((f"[{len(entries) - 1}]" if entries else "(document)"),))
        if index is None:
            raise ValueError("Open this configuration in the YAML editor to edit its plugin list.")
        self.apply(
            edit_outline_list(
                ListEditRequest(
                    content=self.text,
                    index=index,
                    operation="add",
                    value=json.dumps({"id": "llm", "config": config}, ensure_ascii=False),
                )
            )
        )


def provider_setup(request: ProviderSetupRequest) -> OutlineEdit:
    try:
        return OutlineEdit(content=_prepare(request))
    except (TypeError, ValueError, yaml.YAMLError, RecursionError) as error:
        return OutlineEdit(
            error=ConfigurationProblem(code="provider_setup_failed", message=str(error))
        )


def _prepare(request: ProviderSetupRequest) -> str:
    provider, env = request.provider, request.api_key_env
    if not provider.strip() or not provider.isprintable():
        raise ValueError("Enter a provider name.")
    if env is not None and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", env):
        raise ValueError("Enter the environment variable name, for example XBOT_API_KEY.")
    selected = {"default_provider": provider}
    if env is not None:
        selected["providers"] = {provider: {"api_key_env": env}}

    def initial_yaml() -> str:
        text = "plugins:\n  - id: llm\n    config:\n"
        text += "      default_provider: " + json.dumps(provider, ensure_ascii=False) + "\n"
        if env is not None:
            text += "      providers:\n        " + json.dumps(provider, ensure_ascii=False) + ":\n"
            text += "          api_key_env: " + json.dumps(env) + "\n"
        return text

    if request.content == "plugins: []\n":
        return initial_yaml()

    draft = ProviderDraft(request.content)
    draft.nodes()
    document = load_plugin_yaml(draft.text)
    if document is None:
        if any(
            line.strip() and not line.lstrip().startswith("#") for line in draft.text.splitlines()
        ):
            raise ValueError("Open this empty YAML document in the source editor.")
        if draft.text and not draft.text.endswith("\n"):
            draft.text += "\n"
        return draft.text + initial_yaml()
    if isinstance(document, dict):
        if "entries" in document and "plugins" in document:
            raise ValueError("Choose the plugin list in the YAML editor.")
        key = "entries" if "entries" in document else "plugins"
        if key not in document:
            draft.put((), key, [])
        path, entries = (key,), document.get(key, [])
    else:
        path, entries = (), document
    if not isinstance(entries, list):
        raise TypeError("The YAML plugin list must be a sequence.")
    matches = [
        i
        for i, item in enumerate(entries)
        if isinstance(item, dict) and (item.get("id") or item.get("name")) in ("llm", "xbot_llm")
    ]
    if not matches:
        draft.add_plugin(path, entries, selected)
        return draft.text
    if len(matches) != 1:
        raise ValueError("Multiple LLM entries found. Choose one in the YAML editor.")
    plugin = entries[matches[0]]
    plugin_path = (*path, f"[{matches[0]}]")
    config = plugin.get("config", {})
    if not isinstance(config, dict):
        raise TypeError("The LLM config must be a mapping.")
    if "config" not in plugin:
        draft.put(plugin_path, "config", selected)
        return draft.text
    path = (*plugin_path, "config")
    if config.get("default_provider") != provider:
        draft.put(path, "default_provider", provider)
    if env is None:
        return draft.text
    providers = config.get("providers", {})
    if not isinstance(providers, dict):
        raise TypeError("The LLM providers must be a mapping.")
    if "providers" not in config:
        draft.put(path, "providers", selected["providers"])
    else:
        path = (*path, "providers")
        entry = providers.get(provider, {})
        if not isinstance(entry, dict):
            raise ValueError("This provider's configuration must be a mapping.")
        if entry.get("api_key"):
            raise ValueError(
                "This provider has an API key override. Edit it in YAML to use an environment variable."
            )
        if provider not in providers:
            draft.put(path, provider, {"api_key_env": env})
        elif entry.get("api_key_env") != env:
            draft.put((*path, provider), "api_key_env", env)
    return draft.text
