"""Typed process contracts owned by the server application."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol, TypeVar
from xcore.api.services import ServiceKey

from pydantic import BaseModel, ConfigDict, JsonValue, ValidationError
from xcore.api.context import Context
from xcore.api.events import EventKey
from XBotv2.core.api.operations import EmptyRequest

if TYPE_CHECKING:
    from fastapi import APIRouter, Request
    from starlette.responses import Response

ExceptionHandler = Callable[["Request", Exception], Awaitable["Response"]]


@dataclass(frozen=True, slots=True)
class RouteContribution:
    """One route contribution owned by a protocol plugin fiber."""

    owner: str
    router: APIRouter
    exception_handlers: tuple[
        tuple[type[Exception], ExceptionHandler], ...
    ] = ()


class OperationDescription(BaseModel):
    """Public entry in the HTTP operation catalog."""

    model_config = ConfigDict(frozen=True)
    name: str
    owner: str
    capability: str
    version: int
    handler_capability: str
    handler_operation: str


@dataclass(frozen=True, slots=True)
class OperationContribution:
    description: OperationDescription
    invoke: Callable[[dict[str, JsonValue]], Awaitable[BaseModel | Response]]


RequestModel = TypeVar("RequestModel", bound=BaseModel)


def operation(
    owner: str,
    name: str,
    capability: str,
    version: int,
    request_model: type[RequestModel],
    handler: Callable[[RequestModel], Awaitable[BaseModel | Response]],
) -> OperationContribution:
    async def invoke(request: dict[str, JsonValue]) -> BaseModel | Response:
        try:
            value = request_model.model_validate(request)
        except ValidationError as exc:
            from XBotv2.protocol.api.http_util import HttpServerError

            raise HttpServerError("invalid_request", "Invalid operation request") from exc
        return await handler(value)

    return OperationContribution(
        OperationDescription(
            name=name,
            owner=owner,
            capability=capability,
            version=version,
            handler_capability=f"http.{owner}.remote",
            handler_operation=f"http.{owner}.invoke",
        ),
        invoke,
    )


async def contribute_operations(ctx: Context, *operations: OperationContribution) -> None:
    """Bind the registered operations to the owning plugin fiber."""
    result = await ctx.bail(REGISTER_OPERATIONS, operations)
    if not callable(result):
        raise RuntimeError("HTTP operation carrier is unavailable")
    ctx.dispose(result)


async def contribute_router(
    ctx: Context,
    *,
    owner: str,
    router: APIRouter,
    exception_handlers: tuple[
        tuple[type[Exception], ExceptionHandler], ...
    ] = (),
) -> None:
    """Register an adapter router and bind cleanup to its XCore fiber."""
    result = await ctx.bail(
        REGISTER_ROUTE,
        RouteContribution(owner, router, exception_handlers),
    )
    if not callable(result):
        raise RuntimeError("HTTP route carrier is unavailable")
    ctx.dispose(result)


@dataclass(frozen=True, slots=True)
class ServerInfo:
    """Transport-owned process metadata exposed to the core router."""

    name: str
    started_at: float


@dataclass(frozen=True, slots=True)
class ServerStatus:
    """Capability-neutral health projection contributed by Sessions."""

    sessions: int
    threads: int
    workspace_root: str


QUERY_STATUS = EventKey[EmptyRequest]("server/status")
REGISTER_ROUTE = EventKey[RouteContribution]("http/route")
REGISTER_OPERATIONS = EventKey[tuple[OperationContribution, ...]]("http/operations")

__all__ = [
    "ExceptionHandler",
    "OperationContribution",
    "OperationDescription",
    "QUERY_STATUS",
    "REGISTER_OPERATIONS",
    "REGISTER_ROUTE",
    "RouteContribution",
    "ServerInfo",
    "ServerStatus",
    "contribute_operations",
    "contribute_router",
    "operation",
]


class HttpListener(Protocol):
    async def serve(self, *, host: str = "127.0.0.1", port: int = 4096, uds: str | None = None) -> None: ...
    async def stop(self) -> None: ...

HTTP_LISTENER: ServiceKey[HttpListener] = ServiceKey("server.listener")
