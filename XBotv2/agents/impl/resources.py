"""Agent-owned editable definition resources."""
from __future__ import annotations

import re
from hashlib import sha256
from pathlib import Path
import yaml
from XBotv2.agentloop.api.contracts import AGENT_LOOP
from XBotv2.agents.api.contracts import AGENT_CATALOG
from XBotv2.agents.impl.loader import parse_definition
from XBotv2.config.api.resources import ConfigurationDocument, ConfigurationResource
from XBotv2.persistence.api.files import lock_text_document, read_text_document, write_text_atomic


def agent_path(ctx, scope, name):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name):
        raise ValueError("Invalid Agent name")
    paths = ctx.runtime_paths
    root = (paths.settings_root or paths.data_dir) if scope == "global" else Path(ctx.workspace_root)
    directory = root / ".agents"
    return directory / f"{name}.md"


def _revision(content: bytes | None) -> str:
    return "missing" if content is None else sha256(content).hexdigest()


def _document(ctx, catalog, scope, name):
    own = read_text_document(agent_path(ctx, scope, name))
    source = own
    if source is None and scope == "workspace":
        source = read_text_document(agent_path(ctx, "global", name))
    if source is None and scope == "global" and catalog.get_base(name) is None:
        source = read_text_document(agent_path(ctx, "workspace", name))
    if source is None:
        definition = catalog.get_base(name)
        if definition is None:
            raise ValueError(f"Unknown Agent: {name}")
        metadata = definition.model_dump(mode="json", exclude={"name", "prompt"})
        content = "---\n" + yaml.safe_dump(metadata, allow_unicode=True, sort_keys=False) + "---\n" + definition.prompt + "\n"
    else:
        content = source.decode("utf-8")
    return content, f"{_revision(own)}|{_revision(source)}"


class AgentResources:
    def __init__(self, sessions):
        self.sessions = sessions

    async def catalog(self, ctx):
        return tuple(
            ConfigurationResource(id=f"agent:{definition.name}", title=definition.name,
                                  scopes=("global", "workspace"), format="markdown",
                                  description="Changes update the catalog; select the Agent again to apply its definition.")
            for definition in ctx.require(AGENT_CATALOG).definitions()
        )

    async def read(self, ctx, resource_id, scope):
        name = resource_id.removeprefix("agent:")
        catalog = ctx.require(AGENT_CATALOG)
        content, token = _document(ctx, catalog, scope, name)
        return ConfigurationDocument(id=resource_id, scope=scope, revision=token, content=content)

    async def save(self, ctx, document):
        if not isinstance(document.content, str):
            raise ValueError("Agent definition must be Markdown text")
        name = document.id.removeprefix("agent:")
        async with ctx.require(AGENT_LOOP).idle("edit Agent definition"):
            targets = await self.sessions.scopes(ctx.thread_info.session_id)
            catalogs = [target.require(AGENT_CATALOG) for target in targets]
            path = agent_path(ctx, document.scope, name)
            with lock_text_document(path):
                _, revision = _document(ctx, ctx.require(AGENT_CATALOG), document.scope, name)
                if document.revision != revision:
                    raise FileExistsError("Agent definition changed on disk; reload before saving")
                try:
                    definitions = [parse_definition(path, document.content, target.variables) for target in targets]
                except yaml.YAMLError as exc:
                    raise ValueError(f"Invalid Agent frontmatter: {exc}") from exc
                write_text_atomic(path, document.content)
            for catalog, definition in zip(catalogs, definitions, strict=True):
                catalog.replace_file_definition(definition, overlay=document.scope == "workspace")
        return await self.read(ctx, document.id, document.scope)
