"""Real registry/approval/sandbox shell output, including failed jobs."""

import asyncio
import hashlib
import json
import shlex
import shutil
import sys
from pathlib import Path

import pytest

from XBotv2.agentloop.api.contracts import TOOLS, AGENT_LOOP
from XBotv2.core.api.paths import RuntimePaths
from XBotv2.core.api.tools import ToolCall, ToolFailed, ToolSucceeded
from XBotv2.agentloop.api.events import Events, TurnStarted
from XBotv2.interactions.api.contracts import CLIENT_EVENTS
from XBotv2.jobs.api.contracts import JOBS
from XBotv2.permissions.api.models import Allowed, PermissionRequest
from XBotv2.tests.runtime import thread_scope
from XBotv2.llm.impl.mock import MockLLM


@pytest.fixture(params=[False, True], ids=["host", "bwrap"])
async def scope(tmp_path, request):
    if request.param and not shutil.which("bwrap"):
        pytest.skip("bubblewrap unavailable")
    context = await thread_scope(
        paths=RuntimePaths.from_data_dir(tmp_path / "data"),
        session_id="s",
        llm_override=MockLLM([]),
        extra_plugins=[
            {"id": "sandbox", "config": {"enabled": request.param}},
            {
                "id": "permissions",
                "config": {
                    "default_decision": "allow",
                    "rules": [
                        {"tool_pattern": "(?:shell|start_shell)", "decision": "ask"},
                    ],
                },
            },
        ],
    )
    await context.emit(Events.TURN_START, TurnStarted((), interactive=True))
    try:
        yield context
    finally:
        await context.root.close()


async def invoke(scope, name, args):
    results = await scope.require(TOOLS).execute_all([ToolCall(id="call", name=name, args=args)])
    return results[0].message.outcome


async def approved_shell(scope, name="shell", **args):
    call = asyncio.create_task(invoke(scope, name, args))
    try:
        async with asyncio.timeout(5):
            while True:
                requests = scope.require(CLIENT_EVENTS).pending_interactions()
                permissions = [event for event in requests if isinstance(event, PermissionRequest)]
                if permissions:
                    assert len(permissions) == 1
                    scope.require(CLIENT_EVENTS).resolve(
                        permissions[0].interaction_id, Allowed(scope="once")
                    )
                    return await call
                if call.done():
                    pytest.fail(f"Shell completed without approval: {call.result()}")
                await asyncio.sleep(0.005)
    finally:
        if not call.done():
            call.cancel()
        await asyncio.gather(call, return_exceptions=True)


async def test_large_foreground_keeps_original_bytes_with_bounded_preview(scope):
    source = "import os; os.write(1,bytes(range(256))*32768)"
    result = await approved_shell(
        scope, command=f"{shlex.quote(sys.executable)} -c {shlex.quote(source)}"
    )
    assert isinstance(result, ToolSucceeded)
    assert len(result.output.parts[0].text) < 9000
    assert len(result.output.artifacts) == 1
    ref = result.output.artifacts[0]
    payload = bytes(range(256)) * 32768
    assert ref.size == len(payload)
    assert ref.sha256 == hashlib.sha256(payload).hexdigest()
    digest = hashlib.sha256()
    async for chunk in scope.artifacts.read_chunks(ref):
        assert len(chunk) <= 256 * 1024
        digest.update(chunk)
    assert digest.hexdigest() == ref.sha256


async def test_large_heredoc_preserves_literal_text_and_leaves_stdin_at_eof(scope):
    line = "$HOME `literal` \\path\t" + "界" * 100
    body = (line + "\n") * 600
    command = "cat <<'X_BOT_END'\n" + body + "X_BOT_END\ncat\nprintf 'done\\n'"
    result = await approved_shell(scope, command=command)
    assert isinstance(result, ToolSucceeded)
    [output] = result.output.artifacts
    recovered = b"".join([piece async for piece in scope.artifacts.read_chunks(output)])
    assert recovered == (body + "done\n").encode()


async def test_background_failed_output_and_byte_cursors(scope):
    source = "import os; os.write(1,b'begin'+bytes(range(256))*1000+b'end'); raise SystemExit(7)"
    result = await approved_shell(
        scope, "start_shell", command=f"{shlex.quote(sys.executable)} -c {shlex.quote(source)}"
    )
    assert isinstance(result, ToolSucceeded)
    identity = result.output.parts[0].text.split()[-1]
    waited = await invoke(scope, "job", {"action": "wait", "ids": [identity], "timeout_seconds": 5})
    metadata = json.loads(waited.output.parts[0].text)
    assert metadata["ready"][0]["state"] == "failed_running"
    assert metadata["ready"][0]["result"]["exit_code"] == 7
    payload = b"begin" + bytes(range(256)) * 1000 + b"end"
    for offset in [0, 123, len(payload) - 5]:
        result = await invoke(
            scope, "job", {"action": "read", "id": identity, "cursor": offset, "max_bytes": 500}
        )
        page = json.loads(result.output.parts[0].text)
        end = min(len(payload), offset + 500)
        assert page["data"] == payload[offset:end].decode("utf-8", errors="replace")
        assert page["next_cursor"] == (end if end < len(payload) else None)
    invalid = await invoke(scope, "job", {"action": "read", "id": identity, "max_bytes": 65537})
    assert isinstance(invalid, ToolFailed)
    assert invalid.error.code == "invalid_arguments"


async def test_background_timeout_retains_partial_output_and_close_reaps(scope):
    result = await approved_shell(
        scope, "start_shell", command="printf partial; sleep 10", timeout_seconds=0.15
    )
    identity = result.output.parts[0].text.split()[-1]
    waited = await invoke(scope, "job", {"action": "wait", "ids": [identity], "timeout_seconds": 5})
    metadata = json.loads(waited.output.parts[0].text)
    assert metadata["ready"][0]["state"] == "failed_running"
    page = await invoke(scope, "job", {"action": "read", "id": identity})
    assert json.loads(page.output.parts[0].text)["data"] == "partial"
    marker = Path(scope.require(AGENT_LOOP).workspace_root) / "must-not-appear"
    running = await approved_shell(
        scope,
        "start_shell",
        command=f"printf cancelled; sleep .3; touch {shlex.quote(str(marker))}",
    )
    running_id = running.output.parts[0].text.split()[-1]
    job = scope.require(JOBS).get_or_none(running_id)
    await scope.root.close()
    assert job.status in {"cancelled_before_start", "cancelled_running"}
    await asyncio.sleep(0.4)
    assert not marker.exists()
