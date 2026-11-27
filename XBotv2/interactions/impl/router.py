"""Interaction requests and waiters owned by the interaction plugin."""

from __future__ import annotations
import asyncio
from contextlib import suppress

from collections.abc import Callable
from functools import partial
from xcore.api.context import Context
from XBotv2.agentloop.api.events import RUNTIME_EVENT, RuntimeEvent

from XBotv2.interactions.api.contracts import InteractionWaiterPort
from XBotv2.interactions.api.contracts import ClientEventsPort
from XBotv2.interactions.api.contracts import (
    InteractionNotPending,
    InteractionReceipt,
    InteractionRegistration,
    InteractionRequest,
    InteractionResolution,
)


class ClientEventRouter(ClientEventsPort):
    """Route client events without coupling transports to feature services."""

    def __init__(self, *, owner: Context | None = None) -> None:
        self._owner = owner
        self._closing = False
        self.interactive = False
        self._requests = set()
        self._interactions: dict[str, InteractionRegistration] = {}
        self._pending: dict[str, InteractionRequest] = {}

    async def request(
        self,
        event: InteractionRequest,
    ) -> InteractionResolution | None:
        if self._closing or (self._owner is not None and not self._owner.is_active):
            raise InteractionNotPending("Interaction router is closing")
        task = asyncio.current_task()
        self._requests.add(task)
        try:
            if self._owner is None or not self.interactive:
                return None
            registration = self._registration_for(event)
            request_id = event.interaction_id
            if request_id in self._pending:
                raise InteractionNotPending(f"Duplicate pending interaction request: {request_id}")
            future = registration.waiter.register(request_id)
            self._pending[request_id] = event
            try:
                try:
                    await self._owner.emit(
                        RUNTIME_EVENT, RuntimeEvent(event=event, turn_scoped=True)
                    )
                except BaseException:
                    future.cancel()
                    with suppress(asyncio.CancelledError):
                        await registration.waiter.wait_registered(request_id, future, 0)
                    raise
                resolution = await registration.waiter.wait_registered(
                    request_id, future, registration.timeout_seconds(event)
                )
                await self._owner.emit(
                    RUNTIME_EVENT,
                    RuntimeEvent(event=self.recorded_event(event, resolution), turn_scoped=True),
                )
                return resolution
            finally:
                self._pending.pop(request_id, None)
        finally:
            self._requests.discard(task)

    async def close(self):
        self._closing = True
        tasks = [task for task in self._requests if task is not asyncio.current_task()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def register_interaction(
        self,
        registration: InteractionRegistration,
    ) -> Callable[[], bool]:
        if self._closing or (self._owner is not None and not self._owner.is_active):
            raise InteractionNotPending("Interaction router is closing")
        if registration.kind in self._interactions:
            raise ValueError(f"interaction already registered: {registration.kind}")
        if not registration.resolution_types:
            raise ValueError(f"interaction {registration.kind!r} has no resolution types")
        self._interactions[registration.kind] = registration

        return partial(self._unregister_interaction, registration)

    def _unregister_interaction(self, registration: InteractionRegistration) -> bool:
        if self._interactions.get(registration.kind) is not registration:
            return False
        self._interactions.pop(registration.kind)
        return True

    def _registration_for(
        self,
        request: InteractionRequest,
    ) -> InteractionRegistration:
        registration = self._interactions.get(request.kind)
        if registration is None:
            raise TypeError(f"Unsupported interaction request kind: {request.kind!r}")
        if not isinstance(request, registration.request_type):
            raise TypeError(
                f"Interaction {request.kind!r} requires "
                f"{registration.request_type.__name__}, got {type(request).__name__}"
            )
        return registration

    def _pending_registration(
        self,
        interaction_id: str,
    ) -> tuple[InteractionRequest, InteractionRegistration]:
        request = self._pending.get(interaction_id)
        if request is None:
            raise InteractionNotPending(f"No live interaction request: {interaction_id}")
        return request, self._registration_for(request)

    @staticmethod
    def _validate_resolution(
        registration: InteractionRegistration,
        resolution: InteractionResolution,
    ) -> None:
        if not isinstance(resolution, registration.resolution_types):
            expected = ", ".join(item.__name__ for item in registration.resolution_types)
            raise TypeError(
                f"Interaction {registration.kind!r} requires resolution "
                f"{expected}, got {type(resolution).__name__}"
            )

    def waiter_for(self, request: InteractionRequest) -> InteractionWaiterPort:
        return self._registration_for(request).waiter

    def timeout_for(self, request: InteractionRequest) -> float | None:
        return self._registration_for(request).timeout_seconds(request)

    def resolve(
        self,
        interaction_id: str,
        resolution: InteractionResolution,
    ) -> InteractionReceipt:
        _request, registration = self._pending_registration(interaction_id)
        self._validate_resolution(registration, resolution)
        registration.waiter.resolve(interaction_id, resolution)
        return InteractionReceipt(
            interaction_id=interaction_id,
            resolution=resolution,
            pending_ids=tuple(self.pending_request_ids()),
        )

    def cancel(
        self,
        interaction_id: str,
        reason: str,
        *,
        expected_kind: str | None = None,
    ) -> InteractionReceipt:
        request, registration = self._pending_registration(interaction_id)
        if expected_kind is not None and request.kind != expected_kind:
            raise TypeError(
                f"Interaction {interaction_id!r} is {request.kind!r}, not {expected_kind!r}"
            )
        resolution = registration.waiter.cancel(interaction_id, reason)
        self._validate_resolution(registration, resolution)
        return InteractionReceipt(
            interaction_id=interaction_id,
            resolution=resolution,
            pending_ids=tuple(self.pending_request_ids()),
        )

    def recorded_event(
        self,
        request: InteractionRequest,
        resolution: InteractionResolution,
    ):
        registration = self._registration_for(request)
        self._validate_resolution(registration, resolution)
        receipt = InteractionReceipt(
            interaction_id=request.interaction_id,
            resolution=resolution,
            pending_ids=tuple(self.pending_request_ids()),
        )
        return registration.recorded_event(receipt)

    def pending_request_ids(self) -> list[str]:
        pending: list[str] = []
        for registration in self._interactions.values():
            pending.extend(registration.waiter.pending_request_ids())
        return pending

    def pending_interactions(self) -> list[InteractionRequest]:
        """Payloads of the requests this router is still waiting on."""
        pending_ids = set(self.pending_request_ids())
        return [
            request
            for interaction_id, request in self._pending.items()
            if interaction_id in pending_ids
        ]
