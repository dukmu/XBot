"""Portable plugin YAML operations backed by the configuration owner."""

from __future__ import annotations

from pathlib import Path

import yaml
from xcore.api.context import Context

from XBotv2.agents.api.protocol import WORKSPACE_AGENT_RESOURCE
from XBotv2.config.api.collection_edit import edit_outline_list, edit_outline_mapping
from XBotv2.config.api.contracts import PluginConfigConflict, PluginConfigScope
from XBotv2.config.api.overlay import (
    InvalidOverlayDocument,
    PluginOverlayDocument,
    validate_overlay_document,
)
from XBotv2.config.api.outline import (
    DocumentOutline,
    OutlineEdit,
    document_outline,
    edit_outline_value,
)
from XBotv2.config.api.provider_setup import provider_setup
from XBotv2.config.api.protocol import (
    OVERLAY_RESOURCE,
    ConfigurationProblem,
    DocumentChange,
    DocumentKey,
    DocumentReply,
    ListEditRequest,
    MappingEditRequest,
    OutlineEditRequest,
    OutlineRequest,
    OverlayDocument,
    ProviderSetupRequest,
)
from XBotv2.config.api.resources import (
    CONFIG_RESOURCES,
    ConfigurationCatalog,
    ConfigurationDocument,
    ConfigurationResource,
    ConfigurationResourcesPort,
)
from XBotv2.config.impl.plugin_catalog import read_overlay_document
from XBotv2.config.impl.session_overlay import save_overlay
from XBotv2.core.api.errors import OperationError
from XBotv2.core.api.paths import RuntimePaths
from XBotv2.protocol.api.models import OperationThreadScope
from XBotv2.server.api.contracts import contribute_operations, operation
from XBotv2.session.api.contracts import (
    THREAD_INFO,
    SessionNotFound,
    SessionsPort,
    ThreadNotActive,
)


def problem(code: str, message: str) -> DocumentReply:
    return DocumentReply(error=ConfigurationProblem(code=code, message=message))


async def outline(request: OutlineRequest) -> DocumentOutline:
    return document_outline(request.content)


async def edit_value(request: OutlineEditRequest) -> OutlineEdit:
    return edit_outline_value(request.content, request.index, request.value)


async def edit_list(request: ListEditRequest) -> OutlineEdit:
    return edit_outline_list(request)


async def edit_mapping(request: MappingEditRequest) -> OutlineEdit:
    return edit_outline_mapping(request)


async def setup_provider(request: ProviderSetupRequest) -> OutlineEdit:
    return provider_setup(request)


def reply(document: PluginOverlayDocument) -> DocumentReply:
    return DocumentReply(
        document=OverlayDocument(
            id=OVERLAY_RESOURCE,
            scope=document.scope,
            revision=document.revision,
            content=document.text,
            source=str(document.source) if document.source is not None else None,
        )
    )


class OverlayOperations:
    def __init__(
        self,
        paths: RuntimePaths,
        sessions: SessionsPort,
        workspace: Path,
        resources: ConfigurationResourcesPort,
    ) -> None:
        self.paths = paths
        self.sessions = sessions
        self.workspace = workspace
        self.resources = resources

    async def catalog(self, thread: OperationThreadScope) -> ConfigurationCatalog:
        scopes: tuple[PluginConfigScope, ...] = ("global",)
        if await self._workspace(thread) is not None:
            scopes += ("workspace",)
            if thread.session_id:
                scopes += ("session",)
        return ConfigurationCatalog(
            resources=(
                ConfigurationResource(
                    id=OVERLAY_RESOURCE,
                    title="Plugin overlay",
                    format="yaml",
                    scopes=scopes,
                    description="YAML settings used by the next runtime start.",
                ),
            )
        )

    async def _source(self, key: DocumentKey) -> tuple[str | Path, PluginConfigScope, str]:
        if key.id != OVERLAY_RESOURCE:
            raise ValueError(f"Unknown configuration resource: {key.id}")
        if key.scope == "global":
            return self.paths.data_dir, key.scope, ""
        if key.scope not in ("workspace", "session"):
            raise ValueError(f"Unknown configuration scope: {key.scope}")
        workspace = await self._workspace(key.thread)
        if workspace is None:
            raise ValueError(f"No workspace for {key.thread.session_id}/{key.thread.thread_id}")
        if key.scope == "session" and not key.thread.session_id:
            raise ValueError("Select a session before editing its overlay")
        return workspace, key.scope, key.thread.session_id

    async def _workspace(self, thread: OperationThreadScope) -> Path | None:
        if not thread.session_id and not thread.thread_id:
            return self.workspace
        if not thread.session_id or not thread.thread_id:
            return None
        try:
            runtime = await self.sessions.locate(thread.session_id, thread.thread_id)
        except ThreadNotActive:
            repository = self.sessions.thread_repository(thread.session_id, thread.thread_id)
            metadata = await repository.load()
            return Path(metadata.workspace_root) if metadata and metadata.workspace_root else None
        except SessionNotFound:
            return None
        return runtime.require(THREAD_INFO).workspace_root

    async def read(self, key: DocumentKey) -> DocumentReply:
        if key.id.startswith(WORKSPACE_AGENT_RESOURCE):
            return await self._agent_document(key)
        try:
            source = await self._source(key)
            return reply(read_overlay_document(self.paths, *source))
        except (OSError, ValueError) as exc:
            return problem("configuration_io", str(exc))

    async def validate(self, change: DocumentChange) -> DocumentReply:
        return await self._change(change, apply=False)

    async def apply(self, change: DocumentChange) -> DocumentReply:
        return await self._change(change, apply=True)

    async def _change(self, change: DocumentChange, *, apply: bool) -> DocumentReply:
        if change.key.id.startswith(WORKSPACE_AGENT_RESOURCE):
            return await self._agent_document(change.key, change=change, apply=apply)
        try:
            workspace, scope, session_id = await self._source(change.key)
            if apply:
                draft = PluginOverlayDocument(scope, change.revision, change.content)
                saved = await save_overlay(
                    self.paths, workspace, draft, session_id, change.key.thread.thread_id, self.sessions,
                )
                return reply(saved)
            validate_overlay_document(change.content)
            current = read_overlay_document(self.paths, workspace, scope, session_id)
            if current.revision != change.revision:
                return problem(
                    "revision_conflict", "Configuration changed on disk. Reopen it before saving."
                )
            return reply(current)
        except InvalidOverlayDocument as exc:
            return problem("invalid_document", str(exc))
        except PluginConfigConflict as exc:
            code = (
                "document_busy"
                if isinstance(exc.__cause__, FileExistsError)
                else "revision_conflict"
            )
            return problem(code, str(exc))
        except OperationError as exc:
            return problem(exc.code, str(exc))
        except (OSError, ValueError, SessionNotFound) as exc:
            return problem("configuration_io", str(exc))

    async def _agent_document(
        self, key: DocumentKey, *, change: DocumentChange | None = None, apply: bool = False
    ) -> DocumentReply:
        if key.scope != "workspace":
            return problem("resource_unavailable", "Select a workspace Agent resource.")
        try:
            thread = await self.sessions.locate(key.thread.session_id, key.thread.thread_id)
            if change is None:
                document = await self.resources.read(thread, key.id, key.scope)
            else:
                draft = ConfigurationDocument(
                    id=key.id, scope=key.scope, revision=change.revision, content=change.content
                )
                action = self.resources.save if apply else self.resources.validate
                document = await action(thread, draft)
        except FileExistsError as error:
            return problem("revision_conflict", str(error))
        except (SessionNotFound, ThreadNotActive, LookupError) as error:
            return problem("resource_unavailable", str(error))
        except (ValueError, yaml.YAMLError) as error:
            return problem("invalid_document", str(error))
        except OSError as error:
            return problem("configuration_io", str(error))
        return DocumentReply(
            document=OverlayDocument(
                id=document.id, scope=document.scope, revision=document.revision,
                content=document.content, source=document.source,
            )
        )


async def mount_operations(ctx: Context) -> None:
    owner = OverlayOperations(
        ctx.runtime_paths,
        ctx.sessions,
        ctx.workspace_root,
        ctx.require(CONFIG_RESOURCES),
    )
    await contribute_operations(
        ctx,
        operation(
            "config",
            "configuration.list",
            "configuration.resources",
            1,
            OperationThreadScope,
            owner.catalog,
        ),
        operation(
            "config", "configuration.read", "configuration.resources", 1, DocumentKey, owner.read
        ),
        operation(
            "config", "configuration.outline", "configuration.resources", 1, OutlineRequest, outline
        ),
        operation(
            "config",
            "configuration.edit_value",
            "configuration.resources",
            1,
            OutlineEditRequest,
            edit_value,
        ),
        operation(
            "config",
            "configuration.edit_list",
            "configuration.resources",
            1,
            ListEditRequest,
            edit_list,
        ),
        operation(
            "config",
            "configuration.edit_mapping",
            "configuration.resources",
            1,
            MappingEditRequest,
            edit_mapping,
        ),
        operation(
            "config", "configuration.setup_provider", "configuration.resources", 1,
            ProviderSetupRequest, setup_provider,
        ),
        operation(
            "config",
            "configuration.validate",
            "configuration.resources",
            1,
            DocumentChange,
            owner.validate,
        ),
        operation(
            "config",
            "configuration.apply",
            "configuration.resources",
            1,
            DocumentChange,
            owner.apply,
        ),
    )
