"""HTTP/session stress scenarios and event-stream correctness checks."""

from __future__ import annotations

import asyncio
import base64
import time
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable
from contextlib import aclosing
from dataclasses import replace
from typing import Any

import httpx

from XBotv2.client import XBotClient, XBotClientError
from XBotv2.protocol.api.models import ServerEvent

from .config import StressConfig
from .models import ScenarioReport


def _session_id(prefix: str) -> str:
    return f"stress-{prefix}-{uuid.uuid4().hex[:10]}"


async def _delete_session(
    client: XBotClient,
    session_id: str,
    report: ScenarioReport,
) -> None:
    """Delete a probe session and keep cleanup failures observable."""
    for attempt in range(10):
        try:
            await client.delete_session(session_id)
            return
        except XBotClientError as exc:
            # The public stream can close just before the runtime releases
            # its turn lock.  Deletion is safe to retry for this one
            # transient state; all other protocol errors remain visible.
            if exc.code != "thread_busy" or attempt == 9:
                report.errors.append(f"cleanup {session_id}: {exc}")
                return
            await asyncio.sleep(0.1)
        except Exception as exc:  # noqa: BLE001 - cleanup is part of the probe
            report.errors.append(f"cleanup {session_id}: {exc}")
            return


async def _collect_events(
    client: XBotClient,
    session_id: str,
    thread_id: str,
    *,
    after: int,
    terminal_count: int = 1,
) -> list[ServerEvent]:
    events: list[ServerEvent] = []
    terminal_events = 0
    async with aclosing(
        client.stream_events(session_id, thread_id, after=after)
    ) as stream:
        async for event in stream:
            events.append(event)
            if event.kind == "execution_ended":
                terminal_events += 1
                if terminal_events >= terminal_count:
                    return events
            elif (
                event.kind == "error"
                and event.payload.get("code") == "turn_failed"
            ):
                return events
    return events


async def _submit_and_collect(
    client: XBotClient,
    session_id: str,
    thread_id: str,
    prompt: str,
    *,
    after: int,
    timeout: float,
    request_id: str,
    delivery: str = "steer",
    attachments: list[dict[str, Any]] | None = None,
) -> list[ServerEvent]:
    await client.send_message(
        session_id,
        thread_id,
        prompt,
        request_id=request_id,
        delivery=delivery,
        attachments=attachments,
    )
    async with asyncio.timeout(timeout):
        return await _collect_events(
            client,
            session_id,
            thread_id,
            after=after,
        )


def _record_events(report: ScenarioReport, events: list[ServerEvent]) -> Counter[str]:
    counts: Counter[str] = Counter(event.kind for event in events)
    for event_type, amount in counts.items():
        report.count(f"event.{event_type}", amount)
    return counts


def _check_turn_events(report: ScenarioReport, events: list[ServerEvent]) -> None:
    counts = _record_events(report, events)
    sequences = [event.sequence for event in events if event.sequence > 0]
    report.invariants["turn_sequence_strict"] = sequences == sorted(set(sequences))
    report.invariants["turn_sequence_contiguous"] = (
        not sequences
        or sequences == list(range(sequences[0], sequences[0] + len(sequences)))
    )
    request_ids = {event.scope.turn_id for event in events if event.scope.kind == "turn"}
    report.invariants["turn_scope_stable"] = len(request_ids) <= 1
    terminal_types = ("turn_ended",)
    turn_failed = any(
        event.kind == "error" and event.payload.get("code") == "turn_failed"
        for event in events
    )
    report.invariants["turn_has_turn_started"] = counts["turn_started"] >= 1
    report.invariants["turn_has_terminal"] = any(
        counts[event_type] >= 1 for event_type in terminal_types
    ) or turn_failed
    if not (
        report.invariants["turn_has_turn_started"]
        and report.invariants["turn_has_terminal"]
    ):
        missing = []
        if not report.invariants["turn_has_turn_started"]:
            missing.append("turn_started")
        if not report.invariants["turn_has_terminal"]:
            missing.append("turn_ended|error(code=turn_failed)")
        report.errors.append(
            "turn stream missing required event: " + ", ".join(missing)
        )


async def _send_turn(
    client: XBotClient,
    session_id: str,
    thread_id: str,
    prompt: str,
    report: ScenarioReport,
) -> list[ServerEvent]:
    started = time.perf_counter()
    request_id = f"stress-{uuid.uuid4().hex}"
    try:
        opened = await client.open_session(
            session_id=session_id,
            thread_id=thread_id,
            mode="resume",
        )
        events = await _submit_and_collect(
            client,
            session_id,
            opened.data.key.thread_id,
            prompt,
            after=opened.data.event_cursor,
            timeout=client._timeout,
            request_id=request_id,
        )
        report.add_sample(
            "turn",
            started,
            metadata={"events": len(events)},
        )
        _check_turn_events(report, events)
        return events
    except Exception as exc:  # noqa: BLE001 - report one failed worker, keep load running
        report.add_sample("turn", started, ok=False, error=str(exc))
        return []


async def run_lifecycle(client: XBotClient, config: StressConfig) -> ScenarioReport:
    report = ScenarioReport("server.lifecycle")
    session_id = _session_id("lifecycle")
    started = time.perf_counter()
    try:
        await client.health()
        await client.hello(session_id=session_id, thread_id="main")
        opened = await client.open_session(
            session_id=session_id,
            thread_id="main",
            mode="new",
        )
        await client.list_sessions()
        await client.list_threads(session_id)
        await client.list_messages(session_id, opened.data.key.thread_id, limit=20)
        await client.list_trajectory(session_id, opened.data.key.thread_id, limit=20)
        report.add_sample("lifecycle", started)
        report.count("sessions_opened")
        report.invariants["session_id_stable"] = opened.data.key.session_id == session_id
        resumed = await client.open_session(
            session_id=session_id,
            thread_id=opened.data.key.thread_id,
            mode="resume",
        )
        report.invariants["resume_identity_stable"] = resumed.data.key.session_id == session_id
    except Exception as exc:  # noqa: BLE001
        report.add_sample("lifecycle", started, ok=False, error=str(exc))
    finally:
        await _delete_session(client, session_id, report)
    report.finish()
    return report


async def run_streaming(client: XBotClient, config: StressConfig) -> ScenarioReport:
    report = ScenarioReport("server.streaming")
    semaphore = asyncio.Semaphore(config.concurrency)

    async def worker(worker_id: int) -> None:
        async with semaphore:
            session_id = _session_id(f"stream-{worker_id}")
            try:
                opened = await client.open_session(
                    session_id=session_id,
                    thread_id="main",
                    mode="new",
                )
                for turn in range(config.turns):
                    await _send_turn(
                        client,
                        opened.data.key.session_id,
                        opened.data.key.thread_id,
                        f"stress worker {worker_id} turn {turn}",
                        report,
                    )
            except Exception as exc:  # noqa: BLE001
                report.errors.append(f"worker-{worker_id}: {exc}")
            finally:
                await _delete_session(client, session_id, report)

    await asyncio.gather(*(worker(index) for index in range(config.concurrency)))
    report.count("workers", config.concurrency)
    report.count("turns_requested", config.concurrency * config.turns)
    report.finish()
    return report


async def run_replay(client: XBotClient, config: StressConfig) -> ScenarioReport:
    report = ScenarioReport("server.replay")
    session_id = _session_id("replay")
    try:
        opened = await client.open_session(
            session_id=session_id,
            thread_id="main",
            mode="new",
        )
        cursor = opened.data.event_cursor
        first_events = await _submit_and_collect(
            client,
            session_id,
            opened.data.key.thread_id,
            "replay one",
            after=cursor,
            timeout=config.timeout,
            request_id=f"stress-{uuid.uuid4().hex}",
        )
        _check_turn_events(report, first_events)
        first_sequences = [event.sequence for event in first_events]
        report.invariants["first_sequence_strict"] = first_sequences == sorted(set(first_sequences))
        if first_sequences:
            cursor = first_sequences[-1]

        second_events = await _submit_and_collect(
            client,
            session_id,
            opened.data.key.thread_id,
            "replay two",
            after=cursor,
            timeout=config.timeout,
            request_id=f"stress-{uuid.uuid4().hex}",
        )
        _check_turn_events(report, second_events)
        second_sequences = [event.sequence for event in second_events]
        report.invariants["second_sequence_strict"] = second_sequences == sorted(set(second_sequences))
        report.invariants["reconnect_received_events"] = bool(second_events)
    except Exception as exc:  # noqa: BLE001
        report.errors.append(str(exc))
    finally:
        await _delete_session(client, session_id, report)
    report.finish()
    return report


async def run_persistence(client: XBotClient, config: StressConfig) -> ScenarioReport:
    report = ScenarioReport("server.persistence")
    session_id = _session_id("persistence")
    forked_session = ""
    try:
        opened = await client.open_session(
            session_id=session_id,
            thread_id="main",
            mode="new",
        )
        for turn in range(max(2, config.turns)):
            await _send_turn(
                client,
                session_id,
                opened.data.key.thread_id,
                f"persist turn {turn}",
                report,
            )
        messages = await client.list_messages(session_id, opened.data.key.thread_id, limit=500)
        trajectory = await client.list_trajectory(session_id, opened.data.key.thread_id, limit=500)
        report.count("messages_loaded", len(messages.items))
        report.count("trajectory_items_loaded", len(trajectory.page.items))
        report.invariants["messages_nonempty"] = bool(messages.items)
        report.invariants["trajectory_nonempty"] = bool(trajectory.page.items)
        fork = await client.fork_session(session_id)
        forked_session = fork.session_id
        report.count("forks")
        await client.undo_history(session_id, opened.data.key.thread_id, count=1)
        report.count("undo_operations")
        await client.clear_history(session_id, opened.data.key.thread_id)
        report.count("clear_operations")
        resumed = await client.open_session(
            session_id=session_id,
            thread_id=opened.data.key.thread_id,
            mode="resume",
        )
        report.invariants["resume_after_mutation"] = resumed.data.key.session_id == session_id
        report.invariants["mutation_completed"] = True
    except Exception as exc:  # noqa: BLE001
        report.errors.append(str(exc))
    finally:
        for value in (session_id, forked_session):
            if value:
                await _delete_session(client, value, report)
    report.finish()
    return report


async def run_payload(client: XBotClient, config: StressConfig) -> ScenarioReport:
    """Exercise long UTF-8 input and an attachment through the public API."""
    report = ScenarioReport("server.payload")
    session_id = _session_id("payload")
    content = ("压测 payload / markdown **content** ✓ " *
               max(1, config.payload_size // 34))[:config.payload_size]
    try:
        opened = await client.open_session(
            session_id=session_id,
            thread_id="main",
            mode="new",
        )
        payload = base64.b64encode(b"xbot stress attachment\n" * 32).decode()
        events = await _submit_and_collect(
            client,
            session_id,
            opened.data.key.thread_id,
            content,
            after=opened.data.event_cursor,
            timeout=config.timeout,
            request_id=f"stress-{uuid.uuid4().hex}",
            attachments=[
                {
                    "data": payload,
                    "media_type": "text/plain",
                    "name": "stress.txt",
                }
            ],
        )
        _check_turn_events(report, events)
        history = await client.list_messages(session_id, opened.data.key.thread_id, limit=500)
        report.count("input_chars", len(content))
        report.count("attachment_base64_chars", len(payload))
        report.invariants["history_returned"] = bool(history.items)
        report.invariants["utf8_request_completed"] = not report.errors
    except Exception as exc:  # noqa: BLE001
        report.errors.append(str(exc))
    finally:
        await _delete_session(client, session_id, report)
    report.finish()
    return report


async def run_delivery(client: XBotClient, config: StressConfig) -> ScenarioReport:
    """Exercise queue insertion while another turn is active."""
    report = ScenarioReport("server.delivery")
    session_id = _session_id("delivery")
    try:
        opened = await client.open_session(
            session_id=session_id,
            thread_id="main",
            mode="new",
        )
        cursor = opened.data.event_cursor
        first_request = f"stress-{uuid.uuid4().hex}"
        second_request = f"stress-{uuid.uuid4().hex}"
        await client.send_message(
            session_id,
            opened.data.key.thread_id,
            "active turn",
            request_id=first_request,
            delivery="steer",
        )
        queued_started = time.perf_counter()
        await client.send_message(
            session_id,
            opened.data.key.thread_id,
            "queued turn",
            request_id=second_request,
            delivery="queue",
        )
        report.add_sample("queue_insert", queued_started)
        async with asyncio.timeout(config.timeout):
            events = await _collect_events(
                client,
                session_id,
                opened.data.key.thread_id,
                after=cursor,
                terminal_count=2,
            )
        counts = _record_events(report, events)
        terminal_count = counts["turn_ended"]
        report.invariants["queue_request_completed"] = terminal_count >= 2
        report.invariants["both_requests_terminal"] = terminal_count >= 2
        history = await client.list_messages(session_id, opened.data.key.thread_id, limit=500)
        user_contents = {
            message.content
            for message in history.items
            if message.kind == "human_input"
        }
        report.invariants["both_inputs_persisted"] = {
            "active turn",
            "queued turn",
        }.issubset(user_contents)
        pending = await client.list_pending_inputs(session_id, opened.data.key.thread_id)
        report.invariants["queue_endpoint_readable"] = isinstance(pending.items, list)
    except Exception as exc:  # noqa: BLE001
        report.errors.append(str(exc))
    finally:
        await _delete_session(client, session_id, report)
    report.finish()
    return report


async def run_same_session_concurrency(
    client: XBotClient,
    config: StressConfig,
    *,
    observe_session_events: bool = False,
) -> ScenarioReport:
    """Exercise one session's single turn driver with concurrent inputs.

    A session owns one active engine driver.  Additional inputs are not a
    second driver: they are routed through the declared ``steer``/``queue``
    delivery policy.  This probe sends both forms and requires a complete
    lifecycle on the authoritative session event stream plus durable history
    for both user messages.
    """
    del observe_session_events
    report = ScenarioReport("server.same_session_concurrency")
    session_id = _session_id("same-session")
    try:
        opened = await client.open_session(
            session_id=session_id,
            thread_id="main",
            mode="new",
        )
        cursor = opened.data.event_cursor
        first_request = f"stress-{uuid.uuid4().hex}"
        second_request = f"stress-{uuid.uuid4().hex}"
        await client.send_message(
            session_id,
            opened.data.key.thread_id,
            "same session primary turn",
            request_id=first_request,
            delivery="steer",
        )
        await client.send_message(
            session_id,
            opened.data.key.thread_id,
            "same session concurrent input",
            request_id=second_request,
            delivery="queue",
        )
        async with asyncio.timeout(config.timeout):
            events = await _collect_events(
                client,
                session_id,
                opened.data.key.thread_id,
                after=cursor,
                terminal_count=2,
            )
        counts = _record_events(report, events)
        sequences = [event.sequence for event in events if event.sequence > 0]
        terminal_count = counts["turn_ended"]
        report.invariants["shared_sequence_strict"] = sequences == sorted(set(sequences))
        report.invariants["shared_sequence_contiguous"] = (
            not sequences
            or sequences == list(range(sequences[0], sequences[0] + len(sequences)))
        )
        report.count("requests", 2)
        report.invariants["both_requests_terminal"] = terminal_count >= 2
        history = await client.list_messages(session_id, opened.data.key.thread_id, limit=500)
        user_contents = {
            message.content
            for message in history.items
            if message.kind == "human_input"
        }
        report.invariants["both_inputs_persisted"] = {
            "same session primary turn",
            "same session concurrent input",
        }.issubset(user_contents)
        turn_numbers = [
            event.payload.get("turn")
            for event in events
            if event.kind == "turn_started"
        ]
        report.invariants["turn_numbers_unique"] = len(turn_numbers) == len(
            set(turn_numbers)
        )
        report.invariants["shared_has_turn_started"] = counts["turn_started"] >= 1
        report.invariants["shared_has_turn_ended"] = (
            counts["turn_ended"] >= 1
        )
        report.invariants["shared_has_activity"] = bool(events)
    except Exception as exc:  # noqa: BLE001
        report.errors.append(str(exc))
    finally:
        await _delete_session(client, session_id, report)
    report.finish()
    return report


async def run_multi_server(clients: list[XBotClient], config: StressConfig) -> ScenarioReport:
    """Verify exclusive session writers and independent-session progress."""
    report = ScenarioReport("server.multi_server")
    if len(clients) < 2:
        report.invariants["skipped"] = True
        report.invariants["requires_two_servers"] = True
        report.finish()
        return report
    session_id = _session_id("multi-server")
    other_id = _session_id("multi-server-independent")
    try:
        opened = await clients[0].open_session(session_id=session_id, thread_id="main", mode="new")
        events = await _submit_and_collect(clients[0], session_id, "main", "multi server primary", after=opened.data.event_cursor, timeout=config.timeout, request_id=f"stress-{uuid.uuid4().hex}", delivery="steer")
        _record_events(report, events)
        conflict = False
        try:
            await clients[1].open_session(session_id=session_id, thread_id="main", mode="resume")
        except XBotClientError as error:
            conflict = error.status_code == 409 and error.code == "busy"
            if not conflict:
                raise
        report.invariants["second_owner_rejected"] = conflict
        independent = await clients[1].open_session(session_id=other_id, thread_id="main", mode="new")
        other_events = await _submit_and_collect(clients[1], other_id, "main", "independent session", after=independent.data.event_cursor, timeout=config.timeout, request_id=f"stress-{uuid.uuid4().hex}", delivery="steer")
        _record_events(report, other_events)
        report.invariants["different_session_completes"] = any(event.kind == "turn_ended" for event in other_events)
        history = await clients[0].list_messages(session_id, "main", limit=500)
        report.invariants["primary_input_preserved"] = any(message.kind == "human_input" and message.content == "multi server primary" for message in history.items)
        report.count("servers", len(clients))
        report.count("requests", 2)
    except Exception as error:
        report.errors.append(str(error))
    finally:
        await _delete_session(clients[0], session_id, report)
        await _delete_session(clients[1], other_id, report)
    report.finish()
    return report


async def run_tools(client: XBotClient, config: StressConfig) -> ScenarioReport:
    """Verify the complete tool-call -> tool-result -> answer chain."""
    report = ScenarioReport("server.tools")
    session_id = _session_id("tools")
    try:
        opened = await client.open_session(
            session_id=session_id,
            thread_id="main",
            mode="new",
        )
        events = await _submit_and_collect(
            client,
            session_id,
            opened.data.key.thread_id,
            "stress tool call",
            after=opened.data.event_cursor,
            timeout=config.timeout,
            request_id=f"stress-{uuid.uuid4().hex}",
        )
        counts = _record_events(report, events)
        report.invariants["tool_call_started"] = counts["tool_calls_started"] > 0
        report.invariants["tool_result_received"] = counts["tool_completed"] > 0
        report.invariants["tool_result_success"] = any(
            event.kind == "tool_completed"
            and event.payload["outcome"]["kind"] == "succeeded"
            for event in events
        )
        if not report.invariants["tool_call_started"]:
            report.invariants["tool_chain_configured"] = False
            report.invariants["skipped"] = True
        else:
            report.invariants["tool_chain_configured"] = True
    except Exception as exc:  # noqa: BLE001
        report.errors.append(str(exc))
    finally:
        await _delete_session(client, session_id, report)
    report.finish()
    return report


async def run_errors(client: XBotClient, config: StressConfig) -> ScenarioReport:
    """Verify representative errors are observable and classified."""
    report = ScenarioReport("server.errors")
    try:
        started = time.perf_counter()
        try:
            await client.get_session(_session_id("missing"))
        except XBotClientError as exc:  # expected protocol error
            report.add_sample("missing_session", started, metadata={"error_type": type(exc).__name__})
            report.count("expected_errors")
            report.invariants["missing_session_rejected"] = exc.status_code == 404
        else:
            report.add_sample("missing_session", started, ok=False, error="request unexpectedly succeeded")
            report.invariants["missing_session_rejected"] = False
    except Exception as exc:  # noqa: BLE001
        report.errors.append(str(exc))
    report.finish()
    return report


async def run_stream_failure(
    client: XBotClient,
    config: StressConfig,
    *,
    live_sse: bool = True,
) -> ScenarioReport:
    """Break one provider/HTTP stream, then prove the session remains usable."""
    report = ScenarioReport(
        "server.incomplete_http_sse"
        if config.failure_mode == "http_truncate"
        else "server.stream_failure"
    )
    if config.failure_mode == "http_truncate" and not live_sse:
        report.invariants["skipped"] = True
        report.invariants["requires_real_http"] = True
        report.errors.append("incomplete HTTP/SSE requires the live HTTP harness")
        report.finish()
        return report
    session_id = _session_id("stream-failure")
    thread_id = "main"
    try:
        opened = await client.open_session(
            session_id=session_id, thread_id=thread_id, mode="new"
        )
        first_started = time.perf_counter()
        first_events: list[ServerEvent] = []
        first_error = ""
        first_request = f"stress-{uuid.uuid4().hex}"
        if config.failure_mode == "provider":
            await client.send_message(
                session_id,
                opened.data.key.thread_id,
                "stress injected stream failure",
                request_id=first_request,
            )
            async with asyncio.timeout(config.timeout):
                first_events = await _collect_events(
                    client,
                    session_id,
                    opened.data.key.thread_id,
                    after=opened.data.event_cursor,
                )
        else:
            try:
                await client.send_message(
                    session_id,
                    opened.data.key.thread_id,
                    "stress injected stream failure",
                    request_id=first_request,
                )
                async with asyncio.timeout(config.timeout):
                    first_events = await _collect_events(
                        client,
                        session_id,
                        opened.data.key.thread_id,
                        after=opened.data.event_cursor,
                    )
            except (httpx.HTTPError, ConnectionError) as exc:
                first_error = f"{type(exc).__name__}: {exc}"
        report.add_sample(
            "failed_turn",
            first_started,
            ok=bool(first_events or first_error),
            error=first_error,
            metadata={
                "mode": config.failure_mode,
                "events": len(first_events),
                "transport_error": bool(first_error),
            },
        )
        provider_error_codes = {
            str(event.payload.get("code"))
            for event in first_events
            if event.kind == "error"
        }
        if config.failure_mode == "provider":
            allowed_error_codes = {"engine_error", "turn_failed"}
            report.invariants["provider_error_observed"] = bool(
                provider_error_codes
            )
            report.invariants["provider_error_code_valid"] = bool(
                provider_error_codes
            ) and provider_error_codes <= allowed_error_codes
        if first_events:
            if config.failure_mode == "provider":
                _check_turn_events(report, first_events)
            else:
                _record_events(report, first_events)
            report.invariants["failure_was_observable"] = (
                bool(provider_error_codes)
                if config.failure_mode == "provider"
                else bool(first_error)
            )
        else:
            report.invariants["failure_was_observable"] = (
                bool(first_error) if config.failure_mode == "http_truncate" else False
            )

        idle_started = time.perf_counter()
        thread = None
        idle_deadline = time.perf_counter() + config.timeout
        while time.perf_counter() < idle_deadline:
            status_after_failure = await client.list_threads(session_id)
            thread = next(
                (item for item in status_after_failure.threads if item.thread_id == thread_id),
                None,
            )
            if thread is not None and thread.turn_status == "idle":
                break
            await asyncio.sleep(0.05)
        report.add_sample(
            "failure_to_idle",
            idle_started,
            ok=thread is not None and thread.turn_status == "idle",
            metadata={"turn_status": thread.turn_status if thread is not None else None},
        )
        report.invariants["turn_not_stuck_running"] = bool(
            thread is not None and thread.turn_status == "idle"
        )
        recovery_started = time.perf_counter()
        recovery_events: list[ServerEvent] = []
        recovery_error = ""
        try:
            recovery_opened = await client.open_session(
                session_id=session_id,
                thread_id=thread_id,
                mode="resume",
            )
            recovery_events = await _submit_and_collect(
                client,
                session_id,
                recovery_opened.data.key.thread_id,
                "stress recovery turn after stream failure",
                after=recovery_opened.data.event_cursor,
                timeout=config.timeout,
                request_id=f"stress-{uuid.uuid4().hex}",
            )
        except Exception as exc:  # noqa: BLE001 - recovery is the invariant
            recovery_error = f"{type(exc).__name__}: {exc}"
        report.add_sample(
            "recovery_turn",
            recovery_started,
            ok=bool(recovery_events),
            error=recovery_error,
            metadata={"events": len(recovery_events)},
        )
        _check_turn_events(report, recovery_events)
        report.invariants["followup_input_usable"] = bool(
            any(
                event.kind == "turn_ended"
                for event in recovery_events
            )
        )
        status_after_recovery = await client.list_threads(session_id)
        thread = next(
            (item for item in status_after_recovery.threads if item.thread_id == thread_id),
            None,
        )
        report.invariants["recovery_not_stuck_running"] = bool(
            thread is not None and thread.turn_status == "idle"
        )
    except Exception as exc:  # noqa: BLE001 - retain protocol evidence
        report.errors.append(f"stream failure probe: {type(exc).__name__}: {exc}")
    finally:
        await _delete_session(client, session_id, report)
    report.finish()
    return report


async def run_long_history(
    client: XBotClient,
    config: StressConfig,
    *,
    live_sse: bool = True,
) -> ScenarioReport:
    """Measure append latency and authoritative event delivery as history grows."""
    del live_sse
    report = ScenarioReport("server.long_history")
    session_id = _session_id("long-history")
    thread_id = "main"
    event_count = 0
    terminal_count = 0
    try:
        opened = await client.open_session(
            session_id=session_id, thread_id=thread_id, mode="new"
        )

        cursor = opened.data.event_cursor
        for turn in range(config.history_turns):
            before = time.perf_counter()
            events = await _submit_and_collect(
                client,
                session_id,
                opened.data.key.thread_id,
                f"long history turn {turn} / {config.history_turns}",
                after=cursor,
                timeout=config.timeout,
                request_id=f"stress-{uuid.uuid4().hex}",
            )
            elapsed = time.perf_counter() - before
            _check_turn_events(report, events)
            event_count += len(events)
            terminal_count += sum(event.kind == "turn_ended" for event in events)
            if events:
                cursor = events[-1].sequence
            history = await client.list_messages(session_id, thread_id, limit=500)
            report.add_sample(
                "append",
                before,
                metadata={
                    "turn": turn + 1,
                    "history_messages": len(history.items),
                    "history_chars": sum(len(item.content) for item in history.items if item.kind in {"human_input", "assistant", "runtime_notice"}),
                    "events": len(events),
                    "elapsed_ms_exact": round(elapsed * 1000, 3),
                },
            )
        messages = await client.list_messages(session_id, thread_id, limit=500)
        trajectory = await client.list_trajectory(session_id, thread_id, limit=500)
        threads = await client.list_threads(session_id)
        report.count("turns", config.history_turns)
        report.count("messages", len(messages.items))
        report.count("trajectory_items", len(trajectory.page.items))
        report.count("authoritative_events", event_count)
        report.invariants["history_grew"] = len(messages.items) >= config.history_turns * 2
        report.invariants["trajectory_grew"] = len(trajectory.page.items) >= config.history_turns
        report.invariants["api_event_stream_complete"] = (
            terminal_count >= config.history_turns
        )
        current = next((item for item in threads.threads if item.thread_id == thread_id), None)
        report.invariants["long_session_idle_after_append"] = bool(
            current is not None and current.turn_status == "idle"
        )
    except Exception as exc:  # noqa: BLE001 - latency samples remain in report
        report.errors.append(f"long history probe: {type(exc).__name__}: {exc}")
    finally:
        await _delete_session(client, session_id, report)
    report.finish()
    return report


async def run_llama_cpp(client: XBotClient, config: StressConfig) -> ScenarioReport:
    """Run a tool turn, compact, restart the installed CLI and verify recall."""
    import os
    from pathlib import Path
    import secrets
    import sys
    from tempfile import TemporaryDirectory

    import yaml

    from scripts.accept_runtime import _server
    from .product import consume_until

    report = ScenarioReport("llama_cpp.context_compact")
    if not config.llama_cpp_url:
        report.invariants["skipped"] = True
        report.errors.append("Set --llama-cpp-url or XBOT_LLAMA_CPP_URL to enable this probe.")
        report.finish()
        return report
    provider = {
        "protocol": "llama-server", "base_url": config.llama_cpp_url,
        "default_model": config.llama_cpp_model or "", "request_timeout_seconds": config.timeout,
    }
    if os.environ.get("XBOT_LLAMA_CPP_API_KEY"):
        provider["api_key_env"] = "XBOT_LLAMA_CPP_API_KEY"
    overlay = [
        {"id": "llm", "config": {"providers": {"default": provider}}},
        {"id": "caption", "config": {"auto": False}},
        {"id": "permissions", "config": {"default_decision": "deny", "rules": [
            {"tool_pattern": "read", "decision": "allow"},
        ]}},
        {"id": "compact", "config": {"keep_recent_turns": 2}},
    ]
    marker = secrets.token_hex(5)
    prompts = (
        "Read catalog.txt once using read. Report the exact release marker. Preserve it in future handoffs.",
        "Describe the common outcome in one short sentence.",
        "List the common checks without reading the file again.",
        "Give one limitation of this evidence. One sentence, no tools.",
        "Suggest one follow-up check. One sentence, no tools.",
        "Give one example of a failed check. One sentence, no tools.",
    )
    recall = "Recall the exact original release marker. Reply only with that marker. Use no tools."
    events = Counter()
    key = ("probe", "main")
    xbot = Path(sys.executable).with_name("xbot")
    try:
        with TemporaryDirectory(prefix="xbot-llama-") as folder:
            root = Path(folder)
            catalog = root / "workspace/catalog.txt"
            catalog.parent.mkdir()
            catalog.write_text(
                f"Required release marker: {marker}. Keep it in all handoffs.\n"
                + "".join(f"Product {i}: check render, history and cache. Status: verified.\n" for i in range(150)),
                encoding="utf-8",
            )
            settings = root / "data/config/plugins.yaml"
            settings.parent.mkdir(parents=True)
            settings.write_text(yaml.safe_dump(overlay), encoding="utf-8")
            for mode, inputs in (("new", prompts), ("resume", (recall,))):
                async with _server(root, xbot, mode) as (runtime, _):
                    opened = await runtime.open_session(session_id=key[0], thread_id=key[1], mode=mode)
                    cursor = opened.data.event_cursor
                    for index, prompt in enumerate(inputs):
                        request = f"{mode}-{index}"
                        started = time.perf_counter()
                        await runtime.send_message(*key, prompt, request_id=request)
                        async with asyncio.timeout(config.timeout):
                            cursor = await consume_until(
                                runtime, key[0], cursor, "execution_ended", events, input_id=request,
                            )
                        report.add_sample(mode, started, ok=True)
                    if mode == "new":
                        started = time.perf_counter()
                        result = await runtime.run_command(*key, raw="/compact")
                        committed = result.data.status == "ok" and "history" in result.data.effects
                        report.add_sample("compact", started, ok=committed, metadata={"result": result.data.message})
                        if not committed:
                            raise RuntimeError("Manual compaction did not commit")
                        catalog.unlink()
                    else:
                        last = (await runtime.list_messages(*key)).items[-1]
                        report.invariants["recalled_after_restart"] = (
                            last.kind == "assistant" and marker in last.content
                        )
            report.invariants["one_file_read"] = events["tool.read"] == events["tool_completed"] == 1
            report.count("turns", events["execution_ended"])
    except Exception as exc:
        report.errors.append(f"llama.cpp probe: {type(exc).__name__}: {exc}")
    report.finish()
    return report


SERVER_SCENARIOS = (
    "lifecycle", "streaming", "replay", "persistence",
    "payload", "delivery", "same_session", "multi_server", "errors",
    "tools",
    "stream_failure", "incomplete", "long_history", "llama_cpp",
)


async def run_server_scenarios(
    client: XBotClient,
    config: StressConfig,
    *,
    live_sse: bool = True,
    multi_clients: list[XBotClient] | None = None,
) -> list[ScenarioReport]:
    requested = {value.strip() for value in config.scenario.split(",") if value.strip()}
    runners: dict[str, Callable[[XBotClient, StressConfig], Awaitable[ScenarioReport]]] = {
        "lifecycle": run_lifecycle,
        "streaming": run_streaming,
        "replay": run_replay,
        "persistence": run_persistence,
        "payload": run_payload,
        "delivery": run_delivery,
        "same_session": run_same_session_concurrency,
        "errors": run_errors,
        "tools": run_tools,
        "stream_failure": lambda current, current_config: run_stream_failure(
            current, current_config, live_sse=live_sse
        ),
        "incomplete": lambda current, current_config: run_stream_failure(
            current, replace(current_config, failure_mode="http_truncate"), live_sse=live_sse
        ),
        "long_history": lambda current, current_config: run_long_history(
            current, current_config, live_sse=live_sse
        ),
        "llama_cpp": run_llama_cpp,
    }
    if "all" in requested:
        requested = set(SERVER_SCENARIOS)
    reports: list[ScenarioReport] = []
    event_stream_scenarios = {
        "streaming",
        "replay",
        "persistence",
        "payload",
        "delivery",
        "same_session",
        "multi_server",
        "tools",
        "stream_failure",
        "incomplete",
        "long_history",
    }
    for name in SERVER_SCENARIOS:
        if name in requested:
            if not live_sse and name in event_stream_scenarios:
                report_name = (
                    "server.incomplete_http_sse"
                    if name == "incomplete" and config.failure_mode == "http_truncate"
                    else f"server.{name}"
                )
                report = ScenarioReport(report_name)
                report.invariants["skipped"] = True
                report.invariants["requires_live_http"] = True
                report.finish()
                reports.append(report)
                continue
            if name == "multi_server":
                if multi_clients is None:
                    report = ScenarioReport("server.multi_server")
                    report.invariants["skipped"] = True
                    report.invariants["requires_multiple_servers"] = True
                    report.finish()
                    reports.append(report)
                else:
                    reports.append(await run_multi_server(multi_clients, config))
                continue
            if name == "same_session":
                reports.append(
                    await run_same_session_concurrency(
                        client,
                        config,
                        observe_session_events=live_sse,
                    )
                )
                continue
            reports.append(await runners[name](client, config))
    unknown = requested - (set(runners) | {"multi_server"})
    if unknown:
        report = ScenarioReport("server.configuration")
        report.errors.append(f"unknown scenarios: {', '.join(sorted(unknown))}")
        report.finish()
        reports.append(report)
    return reports
