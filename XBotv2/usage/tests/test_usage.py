"""Usage aggregation over provider-neutral request observations."""

import pytest
from xcore.api.context import Context
from XBotv2.persistence.api.contracts import ThreadScope
from XBotv2.persistence.impl.store import Store
from XBotv2.session.api.storage import ThreadFacts
from XBotv2.session.impl.storage import SessionRepository
from XBotv2.usage.impl.storage import UsageArchive, UsageRecord
from XBotv2.core.api.domain import (
    AuxiliaryRequest,
    GenerationSettings,
    MeasurementUnavailable,
    ModelRoute,
    ProviderMeasured,
    RequestObservation,
    ResolvedModelSelection,
    StandardGenerationMode,
    TokenCounters,
    TurnRequest,
    TurnId,
    UsageDelta,
    UsageSnapshot,
)
from XBotv2.usage.impl.plugin import UsageService


@pytest.fixture
async def usage_storage(tmp_path):
    scope = ThreadScope("usage-test", "main")
    with Store.open(tmp_path) as store:
        sessions = SessionRepository(store)
        lease = sessions.claim(scope.session_id)
        thread = sessions.bind_thread(scope.session_id, scope.thread_id)
        await thread.remember(ThreadFacts(workspace_root=str(tmp_path)))
        archive = UsageArchive(store.bind("usage", UsageRecord))
        yield archive.repository(scope, lease, thread)


def _selection() -> ResolvedModelSelection:
    return ResolvedModelSelection(
        route=ModelRoute(provider="mock", model="test"),
        generation=GenerationSettings(
            mode=StandardGenerationMode(),
            max_output_tokens=128,
        ),
        context_window=4096,
    )


def _observation(purpose, context=0) -> RequestObservation:
    observed = (
        ProviderMeasured(tokens=context)
        if context is not None
        else MeasurementUnavailable(reason="provider omitted context usage")
    )
    return RequestObservation(
        selection=_selection(),
        purpose=purpose,
        estimated_input_tokens=0,
        observed_context=observed,
    )


def test_token_counters_adds_each_domain_counter():
    current = TokenCounters(
        input=10,
        output=4,
        cache_read=3,
        cache_create=2,
        prompt_cache_write=1,
    )
    delta = TokenCounters(
        input=5,
        output=6,
        cache_read=7,
        cache_create=8,
        prompt_cache_write=9,
    )

    assert current.add(delta) == TokenCounters(
        input=15,
        output=10,
        cache_read=10,
        cache_create=10,
        prompt_cache_write=10,
    )


@pytest.mark.asyncio
async def test_usage_persists_a_bounded_cold_snapshot(usage_storage):
    store = usage_storage
    usage = UsageService(store, Context(), await store.read())
    observation = _observation(TurnRequest(turn_id=TurnId("turn-1")), 24)

    snapshot = await usage.record(
        observation,
        UsageDelta(
            counters=TokenCounters(
                input=10,
                output=4,
                cache_read=2,
                cache_create=3,
                prompt_cache_write=1,
            )
        ),
    )
    assert snapshot.total_counters == TokenCounters(
        input=10,
        output=4,
        cache_read=2,
        cache_create=3,
        prompt_cache_write=1,
    )
    assert snapshot.latest_turn_observation == observation
    assert "requests" not in snapshot.model_dump(mode="json")

    restored = UsageService(store, Context(), await store.read())
    assert restored.snapshot() == snapshot
    await restored.invalidate_context(None)
    assert restored.snapshot().latest_turn_observation is None
    assert restored.snapshot().total_counters == snapshot.total_counters
    assert await store.read() == restored.snapshot()


@pytest.mark.asyncio
async def test_auxiliary_request_accumulates_without_replacing_turn_context(usage_storage):
    store = usage_storage
    usage = UsageService(store, Context(), await store.read())
    turn = _observation(TurnRequest(turn_id=TurnId("turn-1")), 100)
    auxiliary = _observation(
        AuxiliaryRequest(owner="caption", operation_id="title-1"),
        None,
    )

    await usage.record(turn, UsageDelta(counters=TokenCounters(input=100, output=10)))
    snapshot = await usage.record(
        auxiliary,
        UsageDelta(counters=TokenCounters(input=20, output=5)),
    )

    assert snapshot.total_counters == TokenCounters(input=120, output=15)
    assert snapshot.latest_turn_observation == turn
    assert "requests" not in snapshot.model_dump(mode="json")


def test_usage_snapshot_starts_with_no_latest_turn_observation():
    assert UsageSnapshot().latest_turn_observation is None
