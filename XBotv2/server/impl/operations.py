"""Register, discover, and dispatch owner-contributed HTTP operations."""

from __future__ import annotations

import logging
from functools import partial

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, JsonValue
from starlette.responses import JSONResponse, Response
from xcore.api.events import Disposer

from XBotv2.protocol.api.http_util import HttpServerError
from XBotv2.server.api.contracts import OperationContribution, OperationDescription

logger = logging.getLogger(__name__)


class OperationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: str
    request: JsonValue


class OperationCatalog(BaseModel):
    operations: list[OperationDescription]


class OperationRegistry:
    def __init__(self) -> None:
        self._entries: dict[str, OperationContribution] = {}

    def register(self, operations: tuple[OperationContribution, ...]) -> Disposer:
        entries: dict[str, OperationContribution] = {}
        for operation in operations:
            name = operation.description.name
            if name in self._entries or name in entries:
                raise RuntimeError(f"HTTP operation collision: {name}")
            entries[name] = operation
        self._entries.update(entries)
        return partial(self._unregister, entries)

    def _unregister(self, entries: dict[str, OperationContribution]) -> bool:
        for name, entry in entries.items():
            if self._entries.get(name) is entry:
                del self._entries[name]
        return True

    def router(self) -> APIRouter:
        router = APIRouter()
        router.add_api_route("/operations", self.catalog, methods=["GET"])
        router.add_api_route("/operations", self.invoke, methods=["POST"])
        return router

    async def catalog(self) -> OperationCatalog:
        return OperationCatalog(operations=[entry.description for entry in self._entries.values()])

    async def invoke(self, envelope: OperationRequest) -> Response:
        entry = self._entries.get(envelope.operation)
        if entry is None:
            raise HttpServerError("operation_not_found", envelope.operation, status=404)
        if not isinstance(envelope.request, dict):
            raise HttpServerError("invalid_request", "Operation request must be an object")
        try:
            result = await entry.invoke(envelope.request)
        except HttpServerError:
            raise
        except Exception as exc:
            logger.exception("HTTP operation %s failed", envelope.operation)
            raise HttpServerError("operation_failed", str(exc), status=500) from exc
        if isinstance(result, Response):
            return result
        return JSONResponse(result.model_dump(mode="json", exclude_none=True))
