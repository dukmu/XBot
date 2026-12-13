"""Prepare a provider selection in the user's existing plugin YAML draft."""

import json
import re

import yaml

from XBotv2.config.api.collection_edit import YamlOverlayDraft
from XBotv2.config.api.outline import OutlineEdit
from XBotv2.config.api.protocol import ConfigurationProblem
from XBotv2.llm.api.protocol import ProviderSetupRequest
from XBotv2.loader.api.contracts import load_plugin_yaml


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

    draft = YamlOverlayDraft(request.content)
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
        draft.add_plugin(path, entries, {"id": "llm", "config": selected})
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


async def setup_provider(request: ProviderSetupRequest) -> OutlineEdit:
    return provider_setup(request)
