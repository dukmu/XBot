from types import SimpleNamespace

from xcore.api.context import Context

from XBotv2.agentloop.api.events import RUNTIME_EVENT
from XBotv2.agentloop.api.state import LOOP_STATE
from XBotv2.agentloop.impl.execution import AgentLoop, TurnEventRouter
from XBotv2.core.api.domain import TurnId, TurnScope
from XBotv2.interactions.api.contracts import InteractionRegistration
from XBotv2.interactions.api.models import (
    Answered,
    InputCancelled,
    InputTimedOut,
    UserInputRecorded,
    UserInputRequest,
)
from XBotv2.interactions.impl.interactions import InteractionWaiter
from XBotv2.interactions.impl.router import ClientEventRouter
from XBotv2.session.api.contracts import THREAD_EVENTS, SessionKey
from XBotv2.session.impl.event_stream import SessionEventStream
from XBotv2.session.impl.replay import ReplayPool


async def test_requests_publish_after_register_and_emit_receipt():
    root = Context()
    await root.start()
    try:
        session = root.scope("session")
        thread = session.scope("thread", provides=(LOOP_STATE, THREAD_EVENTS))
        other = session.scope("other")
        await session.start()
        execution = SimpleNamespace(key=SessionKey("session", "thread"), event_cursor=0)
        stream = SessionEventStream(execution, pool=ReplayPool(4096))
        thread.provide(LOOP_STATE, SimpleNamespace(session=execution))
        thread.provide(THREAD_EVENTS, stream)
        loop = AgentLoop(thread, None)
        turn_id = TurnId("turn-1")
        loop._active_router = TurnEventRouter(loop, turn_id)
        router = ClientEventRouter(owner=thread)
        waiter = InteractionWaiter(
            timed_out=lambda _: InputTimedOut(reason="timeout"),
            cancelled=lambda _: InputCancelled(reason="cancelled"),
        )

        def recorded(receipt):
            return UserInputRecorded(
                interaction_id=receipt.interaction_id,
                resolution=receipt.resolution,
                pending_ids=receipt.pending_ids,
            )

        router.register_interaction(
            InteractionRegistration(
                kind="user_input_required",
                request_type=UserInputRequest,
                resolution_types=(Answered, InputTimedOut, InputCancelled),
                waiter=waiter,
                timeout_seconds=lambda _: 1,
                recorded_event=recorded,
            )
        )
        events = []
        sibling_events = []

        def handle(event):
            events.append(event)
            if isinstance(event.event, UserInputRequest):
                router.resolve(event.event.interaction_id, Answered(answer="yes"))

        thread.on(RUNTIME_EVENT, handle)
        other.on(RUNTIME_EVENT, sibling_events.append)
        request = UserInputRequest(interaction_id="id", source="test", question="Continue?")
        assert await router.request(request) is None
        assert events == []
        router.interactive = True
        assert await router.request(request) == Answered(answer="yes")
        assert [(event.event.kind, event.turn_scoped) for event in events] == [
            ("user_input_required", True),
            ("user_input_recorded", True),
        ]
        assert sibling_events == []
        request_frame = stream.frame_after(0)
        receipt_frame = stream.frame_after(1)
        assert request_frame.event.kind == "user_input_required"
        assert receipt_frame.event.kind == "user_input_recorded"
        assert request_frame.scope == receipt_frame.scope == TurnScope(turn_id)
        assert router.pending_request_ids() == []
        await router.close()
        stream.close()
    finally:
        await root.close()
