"""Agent-owned editable definition resources."""
from __future__ import annotations

import re
from hashlib import sha256
from pathlib import Path
import yaml
from XBotv2.agentloop.api.contracts import AGENT_LOOP
from XBotv2.agents.api.contracts import AGENT_CATALOG
from XBotv2.agents.api.protocol import WORKSPACE_AGENT_RESOURCE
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

    async def resolve_resource(self, ctx, resource_id):
        if not resource_id.startswith(WORKSPACE_AGENT_RESOURCE):
            return None
        name = resource_id.removeprefix(WORKSPACE_AGENT_RESOURCE)
        agent_path(ctx, "workspace", name)
        return ConfigurationResource(id=resource_id, title=f"Workspace Agent: {name}",
                                     scopes=("workspace",), format="markdown",
                                     description="Workspace Markdown. Reopen the runtime after saving.")

    def _workspace_source(self, ctx, resource_id):
        name = resource_id.removeprefix(WORKSPACE_AGENT_RESOURCE)
        path = agent_path(ctx, "workspace", name)
        if path.parent.is_symlink():
            raise ValueError("The workspace Agent directory must be a real directory")
        raw = read_text_document(path)
        if raw is None and ctx.require(AGENT_CATALOG).get(name) is not None:
            raise FileExistsError(f"An Agent named {name} already exists")
        return path, raw

    async def read(self, ctx, resource_id, scope):
        if resource_id.startswith(WORKSPACE_AGENT_RESOURCE):
            path, content = self._workspace_source(ctx, resource_id)
            return ConfigurationDocument(id=resource_id, scope=scope, revision=_revision(content),
                                         content=content.decode("utf-8") if content is not None else "",
                                         source=str(path))
        name = resource_id.removeprefix("agent:")
        catalog = ctx.require(AGENT_CATALOG)
        content, token = _document(ctx, catalog, scope, name)
        return ConfigurationDocument(id=resource_id, scope=scope, revision=token, content=content,
                                     source=str(agent_path(ctx, scope, name)))

    async def validate(self, ctx, document):
        current = await self.read(ctx, document.id, document.scope)
        if current.revision != document.revision:
            raise FileExistsError("Agent definition changed on disk; reload before saving")
        parse_definition(Path(current.source), document.content, ctx.variables)
        return current

    async def save(self, ctx, document):
        if not isinstance(document.content, str):
            raise ValueError("Agent definition must be Markdown text")
        workspace_draft = document.id.startswith(WORKSPACE_AGENT_RESOURCE)
        name = document.id.removeprefix(WORKSPACE_AGENT_RESOURCE if workspace_draft else "agent:")
        async with ctx.require(AGENT_LOOP).idle("edit Agent definition"):
            targets = await self.sessions.scopes(ctx.thread_info.session_id)
            catalogs = [target.require(AGENT_CATALOG) for target in targets]
            path = agent_path(ctx, document.scope, name)
            if workspace_draft and path.parent.is_symlink():
                raise ValueError("The workspace Agent directory must be a real directory")
            with lock_text_document(path):
                if workspace_draft:
                    _, raw = self._workspace_source(ctx, document.id)
                    revision = _revision(raw)
                else:
                    _, revision = _document(ctx, ctx.require(AGENT_CATALOG), document.scope, name)
                if document.revision != revision:
                    raise FileExistsError("Agent definition changed on disk; reload before saving")
                try:
                    definitions = [parse_definition(path, document.content, target.variables) for target in targets]
                except yaml.YAMLError as exc:
                    raise ValueError(f"Invalid Agent frontmatter: {exc}") from exc
                write_text_atomic(path, document.content,
                                  create_only=workspace_draft and revision == "missing")
            for catalog, definition in zip(catalogs, definitions, strict=True):
                catalog.replace_file_definition(definition, overlay=document.scope == "workspace")
        return await self.read(ctx, document.id, document.scope)
