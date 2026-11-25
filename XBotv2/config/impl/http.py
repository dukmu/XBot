"""Portable plugin YAML operations backed by the configuration owner."""

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, ConfigDict
from xcore.api.context import Context

from XBotv2.config.api.contracts import PluginConfigConflict, PluginConfigScope
from XBotv2.config.api.resources import ConfigurationCatalog, ConfigurationResource
from XBotv2.config.impl.plugin_catalog import (
    InvalidOverlayDocument,
    PluginOverlayDocument,
    read_overlay_document,
    validate_overlay_document,
    write_overlay_document,
)
from XBotv2.core.api.paths import RuntimePaths
from XBotv2.loader.api.service import LOADER, ScopeLoader
from XBotv2.protocol.api.models import OperationThreadScope
from XBotv2.server.api.contracts import contribute_operations, operation
from XBotv2.session.api.contracts import SessionNotFound, SessionsPort, ThreadNotActive
from XBotv2.session.api.storage import THREAD_REPOSITORY

OVERLAY = "config:overlay"


class DocumentKey(BaseModel):
    model_config = ConfigDict(extra="forbid")
    thread: OperationThreadScope = OperationThreadScope()
    id: str = ""
    scope: str = ""


class DocumentChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: DocumentKey = DocumentKey()
    revision: str = ""
    content: str = ""


class ConfigurationDocument(BaseModel):
    id: str
    scope: PluginConfigScope
    revision: str
    content: str
    editable: bool = True
    applies_immediately: bool = False
    inherited: bool = False
    source: str | None = None


class ConfigurationProblem(BaseModel):
    code: str
    message: str


class DocumentReply(BaseModel):
    document: ConfigurationDocument | None = None
    error: ConfigurationProblem | None = None


def problem(code: str, message: str) -> DocumentReply:
    return DocumentReply(error=ConfigurationProblem(code=code, message=message))


def reply(document: PluginOverlayDocument) -> DocumentReply:
    return DocumentReply(
        document=ConfigurationDocument(
            id=OVERLAY,
            scope=document.scope,
            revision=document.revision,
            content=document.text,
            source=str(document.source) if document.source is not None else None,
        )
    )


class OverlayOperations:
    def __init__(
        self, paths: RuntimePaths, sessions: SessionsPort, loader: ScopeLoader, plugin_dirs=()
    ) -> None:
        self.paths = paths
        self.sessions = sessions
        self.loader = loader
        self.plugin_dirs = plugin_dirs

    async def catalog(self, thread: OperationThreadScope) -> ConfigurationCatalog:
        scopes: tuple[PluginConfigScope, ...] = ("global",)
        if thread.session_id and thread.thread_id:
            scopes += ("workspace", "session")
        return ConfigurationCatalog(
            resources=(
                ConfigurationResource(
                    id=OVERLAY,
                    title="Plugin overlay",
                    format="yaml",
                    scopes=scopes,
                    description="YAML settings used by the next runtime start.",
                ),
            )
        )

    async def _source(self, key: DocumentKey) -> tuple[str | Path, PluginConfigScope, str]:
        if key.id != OVERLAY:
            raise ValueError(f"Unknown configuration resource: {key.id}")
        if key.scope == "global":
            return self.paths.data_dir, key.scope, ""
        if key.scope not in ("workspace", "session"):
            raise ValueError(f"Unknown configuration scope: {key.scope}")
        thread = key.thread
        try:
            runtime = await self.sessions.locate(thread.session_id, thread.thread_id)
            repository = runtime.require(THREAD_REPOSITORY)
        except ThreadNotActive:
            repository = self.sessions.thread_repository(thread.session_id, thread.thread_id)
        except SessionNotFound as exc:
            raise ValueError(f"Unknown thread: {thread.thread_id}") from exc
        metadata = await repository.load()
        if metadata is None:
            raise ValueError(f"Unknown thread: {thread.thread_id}")
        if key.scope == "workspace" and not metadata.workspace_root:
            raise ValueError("This thread has no workspace")
        return metadata.workspace_root, key.scope, thread.session_id

    async def read(self, key: DocumentKey) -> DocumentReply:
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
        try:
            workspace, scope, session_id = await self._source(change.key)
            draft = PluginOverlayDocument(scope, change.revision, change.content)
            if apply:
                return reply(
                    write_overlay_document(
                        self.paths,
                        workspace,
                        draft,
                        session_id,
                        loader=self.loader,
                        plugin_dirs=self.plugin_dirs,
                    )
                )
            current = read_overlay_document(self.paths, workspace, scope, session_id)
            if current.revision != change.revision:
                return problem(
                    "revision_conflict", "Configuration changed on disk. Reopen it before saving."
                )
            validate_overlay_document(
                self.paths,
                workspace,
                draft,
                loader=self.loader,
                plugin_dirs=self.plugin_dirs,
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
        except (OSError, ValueError) as exc:
            return problem("configuration_io", str(exc))


async def mount_operations(ctx: Context) -> None:
    owner = OverlayOperations(
        ctx.runtime_paths,
        ctx.sessions,
        ctx.require(LOADER),
        ctx.get("plugin_dirs", strict=False) or (),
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
