"""The whole stack against a real server, over a real HTTP contract.

Every other test in this suite scripts the server. This one does not: it builds
the actual FastAPI application with a mock model, serves it on an ephemeral
loopback port, and drives the real TUI through it. It is the only test that can
show the client and the server agree about the event sequence, the cursor, the
delivery semantics, and the turn lifecycle.

``httpx.ASGITransport`` cannot be used here: it buffers a response body before
returning it, so an SSE subscription never completes.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import uuid
from contextlib import aclosing
from pathlib import Path
from typing import AsyncIterator, Callable
from urllib.parse import urlsplit
import pytest
import pytest_asyncio
import uvicorn
import yaml
from rich.cells import cell_len
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse
from XBotv2.client import XBotClient, XBotClientError
from XBotv2.core.api.domain import ProviderError
from XBotv2.core.api.history import SurfaceReplaced
from XBotv2.core.api.messages import CompactionSummaryMessage
from XBotv2.core.api.stream import ModelCompleted, ModelFailed, ReasoningDelta, TextDelta
from XBotv2.core.api.paths import RuntimePaths
from XBotv2.interactions.api.models import UserInputRequest
from XBotv2.llm.impl.mock import MockLLM
from XBotv2.permissions.api.models import PermissionRequest
from XBotv2.llm.api.contracts import LLM
from XBotv2.runtime import open_runtime
from XBotv2.loader.api.contracts import PluginOverlay
from XBotv2.session.api.records import AssistantRecord, HumanInputRecord, ToolRecord
from XBotv2.tui.tests.factories import PNG_BYTES, tui_app
from XBotv2.tui.impl.app import TuiApp
from XBotv2.tui.impl.transport import TransportConfig
from XBotv2.tui.impl.view.composer import Composer, composer_can_submit
from XBotv2.tui.impl.view.status_bar import StatusBar
from XBotv2.tui.impl.view.transcript import TranscriptScroll

SESSION_ID = "tui-e2e"
THREAD_ID = "main"
REPLY = "hello from the real server"
CAPTION = "A title from the caption plugin"
RESUMED_REPLY_END = "The end of the archived answer is visible."
RUNNING_TOOL_COMMAND = "sleep 3; printf shell-complete # " + "x" * 800 + "-INPUT-END"
_LONG_HISTORY_GATE: asyncio.Event | None = None


@pytest_asyncio.fixture
async def base_url(
    tmp_path: Path, request: pytest.FixtureRequest
) -> AsyncIterator[str]:
    """A real XBotv2 HTTP server on an ephemeral port, with a mocked model.

    ``httpx.ASGITransport`` buffers a whole response before returning it, so it
    cannot carry a Server-Sent Events stream at all: the subscription never
    completes. Driving a real uvicorn server is therefore the only way to test the
    client's event reader and everything built on it.
    """
    global _LONG_HISTORY_GATE
    _LONG_HISTORY_GATE = None
    data_dir = tmp_path / "data"
    scenario = getattr(request, "param", "core")
    auto_review = scenario in {"permission_review_unavailable", "permission_review_takeover"}
    no_plugins = scenario in {
        "core", "existing_state", "resume_history", "permission", "permission_deny", "interaction", "thinking_stream",
        "permission_review_unavailable", "permission_review_takeover",
        "thinking_activity", "queue_stream", "long_history_stream",
        "minimax_thinking", "transcript_product", "catalog_effort",
        "unicode_tool",
        "unicode_compact", "turn_metrics",
        "partial_failure", "partial_retry",
        "tool_failure",
    }
    upstream_http: uvicorn.Server | None = None
    upstream_serving: asyncio.Task | None = None
    provider_request_path = tmp_path / "minimax-provider-request.json"
    provider_base_url = ""
    if scenario == "minimax_thinking":
        upstream = FastAPI()

        async def minimax_stream():
            yield (
                'event: message_start\ndata: {"type":"message_start",'
                '"message":{"id":"message-1","type":"message",'
                '"role":"assistant","content":[],"model":"MiniMax-M3",'
                '"stop_reason":null,"stop_sequence":null,"usage":'
                '{"input_tokens":12,"output_tokens":0}}}\n\n'
            )
            yield (
                'event: content_block_start\ndata: '
                '{"type":"content_block_start","index":0,"content_block":'
                '{"type":"thinking","thinking":null,"signature":null}}\n\n'
            )
            yield (
                'event: content_block_delta\ndata: '
                '{"type":"content_block_delta","index":0,"delta":'
                '{"type":"thinking_delta","thinking":"Checking the request."}}\n\n'
            )
            await asyncio.sleep(0.6)
            yield (
                'event: content_block_stop\ndata: '
                '{"type":"content_block_stop","index":0}\n\n'
            )
            yield (
                'event: content_block_start\ndata: '
                '{"type":"content_block_start","index":1,"content_block":'
                '{"type":"text","text":null}}\n\n'
            )
            yield (
                'event: content_block_delta\ndata: '
                '{"type":"content_block_delta","index":1,"delta":'
                '{"type":"text_delta","text":"MiniMax response."}}\n\n'
            )
            yield (
                'event: content_block_stop\ndata: '
                '{"type":"content_block_stop","index":1}\n\n'
            )
            yield (
                'event: message_delta\ndata: '
                '{"type":"message_delta","delta":{"stop_reason":"end_turn",'
                '"stop_sequence":null},"usage":{"output_tokens":6}}\n\n'
            )
            yield 'event: message_stop\ndata: {"type":"message_stop"}\n\n'

        @upstream.post("/anthropic/v1/messages")
        async def minimax_messages(payload: Request) -> StreamingResponse:
            body = await payload.json()
            provider_options = {
                key: body[key]
                for key in ("thinking", "reasoning_effort")
                if key in body
            }
            provider_request_path.write_text(
                json.dumps(provider_options, ensure_ascii=False), encoding="utf-8"
            )
            return StreamingResponse(
                minimax_stream(), media_type="text/event-stream"
            )

        upstream_config = uvicorn.Config(
            upstream,
            host="127.0.0.1",
            port=0,
            log_level="warning",
            lifespan="off",
        )
        upstream_http = uvicorn.Server(upstream_config)
        upstream_serving = asyncio.create_task(
            upstream_http.serve(), name="minimax-compatible-test-api"
        )
        deadline = asyncio.get_running_loop().time() + 10
        while not upstream_http.started:
            if asyncio.get_running_loop().time() > deadline:
                raise AssertionError("the MiniMax-compatible test API did not start")
            await asyncio.sleep(0.01)
        upstream_port = upstream_http.servers[0].sockets[0].getsockname()[1]
        provider_base_url = f"http://127.0.0.1:{upstream_port}/anthropic"

    (data_dir / "config").mkdir(parents=True)
    provider_name = "default"
    if scenario == "minimax_thinking":
        provider_name = "minimax"
        llm_config = {
            "default_provider": provider_name,
            "providers": {
                provider_name: {
                    "protocol": "anthropic",
                    "base_url": provider_base_url,
                    "api_key": "test",
                    "default_model": "MiniMax-M3",
                    "models": [{
                        "model": "MiniMax-M3",
                        "max_context_tokens": 1_000_000,
                        "max_output_tokens": 1024,
                        "thinking": "adaptive",
                    }],
                }
            },
        }
    else:
        llm_config = {
            "default_provider": "default",
            "providers": {
                "default": {
                    "protocol": "openai",
                    "base_url": "http://test",
                    "api_key": "test",
                    "default_model": "test",
                    "models": [{
                        "model": "test",
                        "max_context_tokens": 32768 if scenario in {"transcript_product", "compact"} else 4096,
                        "max_output_tokens": 1024,
                    }],
                }
            },
        }
    if scenario == "catalog_effort":
        llm_config["providers"]["default"]["models"][0]["effort"] = ["none", "high"]
    plugin_entries = [
        {
            "id": "llm",
            "name": "llm",
            "config": llm_config,
        },
        {
            "id": "config",
            "name": "config",
            "config": {
                "user": {
                    "user_id": "test",
                    "user_name": "Tester",
                    "platform": "tui",
                    "session_type": "interactive",
                }
            },
        },
        {"id": "sandbox", "name": "sandbox", "config": {"enabled": False}},
        {
            "id": "permissions",
            "name": "permissions",
            "config": {
                "default_decision": "allow",
                "review": {"mode": "auto_review" if auto_review else "human", "model_route": None},
                "rules": [
                    {"tool_pattern": "ask_user", "decision": "ask"},
                    {"tool_pattern": "edit", "decision": "ask"},
                ],
            },
        },
    ]
    if not no_plugins:
        disabled_plugins = (
            "goal", "todolist", "skills", "mcp_plugin", "compact",
            "subagents", "browser",
        )
        plugin_entries.append({"id": "agents", "config": {"workspace_instructions": False}})
        plugin_entries.extend(
            {"id": plugin_id, "disabled": True}
            for plugin_id in disabled_plugins
            if not (
                (scenario == "compact" and plugin_id == "compact")
                or (scenario == "goal" and plugin_id == "goal")
                or (
                    scenario in {"subagent", "subagent_running"}
                    and plugin_id == "subagents"
                )
            )
        )
    if scenario in {"caption_retry", "caption_transient"}:
        plugin_entries.append({
            "id": "caption", "config": {"model_caption": True, "model_route": None},
        })
    if scenario == "compact":
        plugin_entries.append({
            "id": "compact",
            "name": "compact",
            "config": {"automatic": False, "keep_recent_turns": 4},
        })
    (data_dir / "config" / "plugins.yaml").write_text(
        yaml.safe_dump(plugin_entries, sort_keys=False),
        encoding="utf-8",
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    if scenario in {"subagent", "subagent_running"}:
        (workspace / ".agents").mkdir()
        (workspace / ".agents" / "reviewer.md").write_text(
            "---\ndescription: Review a change\nmode: subagent\n---\nReview.",
            encoding="utf-8",
        )
    server = await open_runtime(
        paths=RuntimePaths.from_data_dir(data_dir),
        overrides=PluginOverlay.parse([{"id": "session", "config": {
            "provider_name": provider_name, "workspace_root": str(workspace),
            "no_plugins": no_plugins,
        }}]),
    )
    if scenario == "existing_state":
        from XBotv2.workspaces.api.contracts import WORKSPACES
        existing = tmp_path / "registered-workspace"
        existing.mkdir()
        await server.require(WORKSPACES).create(str(existing))
    answer = {
        "content": REPLY,
        "reasoning": "I am checking the request before answering.",
        "usage_metadata": {
            "input_tokens": 120,
            "output_tokens": 35,
            "cache_read_input_tokens": 30,
        },
    }
    model_responses = [answer] * 6
    model_factory = MockLLM
    if scenario == "resume_history":
        long_reply = REPLY + "\n" + "Analysis stored with the conversation.\n" * 15 + RESUMED_REPLY_END
        model_responses = [{**answer, "content": long_reply}] * 6
    elif scenario in {"caption_retry", "caption_transient"}:
        model_responses = [answer, {"content": CAPTION}, answer] if scenario == "caption_retry" else [
            {"content": CAPTION}, answer, answer,
        ]

        class FailureOnceMockLLM(MockLLM):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                # Exercise both recovery layers: a transport retry within the
                # first turn, and a new caption attempt after retries run out.
                self.max_retries = 0 if scenario == "caption_retry" else 1
                self.failed_caption_call = False

            async def _astream_once(self, model_request):
                if not self.failed_caption_call:
                    self.failed_caption_call = True
                    yield ModelFailed(
                        error=ProviderError(
                            code="caption_temporarily_unavailable",
                            message="temporary caption outage",
                            retryable=True,
                            category="transport",
                        )
                    )
                    return
                async for event in super()._astream_once(model_request):
                    yield event

        model_factory = FailureOnceMockLLM
    elif auto_review or scenario in {"permission", "permission_deny"}:
        file_name = "denied.txt" if scenario == "permission_deny" else "approval.txt"
        file_content = (
            "approved by the user"
            if scenario != "permission_deny"
            else "must never be written"
        )
        model_responses = [
            {
                "tool_calls": [{
                    "id": "permission-edit",
                    "name": "edit",
                    "args": {
                        "path": file_name,
                        "mode": "write",
                        "content": file_content,
                    },
                }],
            },
            answer,
        ]
        if auto_review:
            class ReviewModel(MockLLM):
                async def _astream_once(self, request):
                    if "Pending action:" in getattr(request.messages[-1].parts[0], "text", ""):
                        if scenario == "permission_review_takeover":
                            await asyncio.Event().wait()
                        yield ModelFailed(error=ProviderError(
                            code="http_503", message="Upstream unavailable", retryable=False,
                            category="provider", provider_details={"status_code": 503},
                        ))
                        return
                    async for event in super()._astream_once(request):
                        yield event

            model_factory = ReviewModel
    elif scenario == "interaction":
        model_responses = [
            {
                "tool_calls": [{
                    "id": "ask-user-call",
                    "name": "ask_user",
                    "args": {
                        "question": "Which deployment window?",
                        "options": [
                            {"label": "Tuesday", "description": "Lower traffic"},
                            {"label": "Thursday", "description": "More staff"},
                        ],
                    },
                }],
            },
            answer,
            *([answer] * 3),
        ]
    elif scenario == "thinking_stream":
        model_responses = [
            {
                **answer,
                "chunks": [
                    {"reasoning": "First, I am checking "},
                    {"reasoning": "the request before answering."},
                    {"content": REPLY},
                ],
                "chunk_delay_ms": 300,
            },
            {"content": REPLY},
        ]
    elif scenario == "transcript_product":
        reasoning = "Inspecting the transcript and its live state.\n" * 35 + "REASONING-TAIL"
        model_responses = [
            {
                "reasoning": reasoning,
                "chunks": [{"reasoning": reasoning}, {}],
                "chunk_delay_ms": 1200,
                "tool_calls": [{
                    "id": "slow-shell",
                    "name": "shell",
                    "args": {"command": RUNNING_TOOL_COMMAND},
                }],
            },
            {"content": REPLY},
        ]
    elif scenario == "thinking_activity":
        model_responses = [
            {
                "content": REPLY,
                "chunks": [{"content": REPLY}],
                "chunk_delay_ms": 2500,
            },
        ]
    elif scenario in {"partial_failure", "partial_retry"}:
        model_responses = [answer]

        class PartialFailureMockLLM(MockLLM):
            failed_once = False

            async def _astream_once(self, model_request):
                if not self.failed_once:
                    self.failed_once = True
                    yield ReasoningDelta(text="Reasoning survived the failure. ")
                    yield TextDelta(text="Partial answer survived the failure.")
                    yield ModelFailed(error=ProviderError(
                        code="partial_stream_failed",
                        message="provider stream broke after partial output",
                        retryable=scenario == "partial_retry",
                        category="provider",
                    ))
                    return
                async for event in super()._astream_once(model_request):
                    yield event

        model_factory = PartialFailureMockLLM
    elif scenario == "tool_failure":
        model_responses = [
            {
                "tool_calls": [{
                    "id": "failed-shell",
                    "name": "shell",
                    "args": {
                        "command": "printf 'partial-tool-%s' output; exit 7",
                    },
                }],
            },
            {"content": "Recovered after the failed tool."},
            answer,
        ]
    elif scenario == "goal":
        class GoalLifecycleMockLLM(MockLLM):
            async def _astream_once(self, model_request):
                self._state.request_history.append(model_request)
                call = self._state.call_count
                self._state.call_count += 1
                if call in {0, 2}:
                    visible = "\n".join(
                        part.text
                        for message in model_request.messages
                        for part in message.parts
                        if hasattr(part, "text")
                    )
                    goal_id, revision = re.findall(
                        r'goal_id="([a-f0-9]+)", revision=(\d+)', visible,
                    )[-1]
                    action = (
                        {"action": "checkpoint", "progress": "Release notes checked.",
                         "next_action": "Verify the deliverable."}
                        if call == 0
                        else {"action": "complete", "reason": "Verified through the real TUI flow."}
                    )
                    response = {"tool_calls": [{
                        "id": f"goal-{call}",
                        "name": "goal",
                        "args": {"goal_id": goal_id, "revision": int(revision), **action},
                    }]}
                elif call == 1:
                    response = {
                        "content": "First execution finished; continuing to verify.",
                        "usage_metadata": {"input_tokens": 11, "output_tokens": 4},
                    }
                else:
                    response = {
                        "content": "Goal verification complete.",
                        "usage_metadata": {"input_tokens": 13, "output_tokens": 5},
                    }
                yield ModelCompleted(response=self.to_response(response))

        model_factory = GoalLifecycleMockLLM
        model_responses = []
    elif scenario in {"unicode_tool", "unicode_compact"}:
        repeats = 80 if scenario == "unicode_tool" else 12
        payload = "漢字🙂 café é " * repeats
        model_responses = [
            {
                "tool_calls": [{
                    "id": "unicode-shell",
                    "name": "shell",
                    "args": {"command": f"printf %s {shlex.quote(payload)}"},
                }],
            },
            {
                "content": "Unicode complete:\n```text\n漢字🙂 café é\n```",
                "reasoning": "Checking cell widths before the final reply.",
            },
        ]
    elif scenario == "turn_metrics":
        model_responses = [{
            "content": "A measured answer",
            "chunks": [{"content": "A measured "}, {"content": "answer"}],
            "chunk_delay_ms": 200,
            "usage_metadata": {
                "input_tokens": 60, "output_tokens": 24,
                "cache_read_input_tokens": 30, "cache_creation_input_tokens": 10,
            },
        }, {
            "content": "A second measured answer",
            "chunks": [{"content": "A second "}, {"content": "measured answer"}],
            "chunk_delay_ms": 200,
            "usage_metadata": {
                "input_tokens": 7, "output_tokens": 6, "cache_read_input_tokens": 96,
            },
        }]
    elif scenario == "queue_stream":
        model_responses = [
            {
                **answer,
                "content": "first turn complete",
                "chunks": [
                    {"content": "first turn is still working"},
                    {"content": "; now completing"},
                ],
                "chunk_delay_ms": 6000,
            },
            {"content": "redirected response"},
            {"content": "queued follow-up complete"},
        ]
    elif scenario == "long_history_stream":
        model_responses = [
            *([answer] * 30),
            {
                **answer,
                "chunks": [
                    {"reasoning": "Checking the long conversation."},
                    {"content": "streamed tail reply"},
                ],
                "chunk_delay_ms": 900,
            },
        ]

        class GatedLongHistoryMockLLM(MockLLM):
            async def _astream_once(self, model_request):
                first = True
                async for event in super()._astream_once(model_request):
                    yield event
                    if self.call_count == 31 and first:
                        first = False
                        assert _LONG_HISTORY_GATE is not None
                        await _LONG_HISTORY_GATE.wait()

        _LONG_HISTORY_GATE = asyncio.Event()
        model_factory = GatedLongHistoryMockLLM
    elif scenario == "compact":
        model_responses = [
            *[{'content': f'answer {index}'} for index in range(5)],
            {
                "content": "summary of the earlier discussion",
                "chunks": [{"content": "summary of the earlier discussion"}],
                "chunk_delay_ms": 800,
            },
            {"content": "answer after compact resume"},
        ]
        # A resumed provider binding is new; keep the scripted sequence across
        # bindings so the test exercises a continuation rather than a replay.
        compact_provider = MockLLM(responses=model_responses, input_modalities=['text', 'image'])
        model_factory = lambda **_kwargs: compact_provider
    elif scenario in {"subagent", "subagent_running"}:
        class AgentRoutedMockLLM(MockLLM):
            def __init__(self, **kwargs):
                super().__init__(responses=[])
                self.parent_responses = [
                    {"tool_calls": [{
                        "id": "discover-reviewer-tools",
                        "name": "discover_tools",
                        "args": {"group": "subagents", "query": "subagent interact"},
                    }]},
                    {"tool_calls": [{
                        "id": "spawn-reviewer",
                        "name": "subagent",
                        "args": {
                            "action": "spawn",
                            "agent": "reviewer",
                            "prompt": "Inspect the proposed change.",
                        },
                    }]},
                ]
                if scenario == "subagent":
                    self.parent_responses.extend([
                        {"tool_calls": [{
                            "id": "wait-reviewer",
                            "name": "interact",
                            "args": {"action": "wait", "mode": "all"},
                        }]},
                        {"content": "The delegated review is complete."},
                    ])
                else:
                    self.parent_responses.append({
                        "content": "The delegated review is running in the background."
                    })
                self.child_responses = [
                    {"content": "The reviewer found no blocking issue."},
                ]

            async def _astream_once(self, model_request):
                system_text = "\n".join(
                    part.text
                    for message in model_request.messages
                    for part in message.parts
                    if hasattr(part, "text")
                )
                responses = (
                    self.child_responses
                    if "Review." in system_text
                    else self.parent_responses
                )
                if responses is self.child_responses and scenario == "subagent_running":
                    await asyncio.sleep(30)
                yield ModelCompleted(response=self.to_response(responses.pop(0)))

        model_factory = AgentRoutedMockLLM
    if scenario != "minimax_thinking":
        server.require(LLM).unregister("openai")
        server.require(LLM).register("openai", lambda *_: model_factory(responses=model_responses, input_modalities=['text', 'image']))
    config = uvicorn.Config(
        server.server,
        host="127.0.0.1",
        port=0,
        log_level="warning",
        lifespan="off",
    )
    http = uvicorn.Server(config)
    serving = asyncio.create_task(http.serve(), name="tui-e2e-server")
    try:
        deadline = asyncio.get_running_loop().time() + 10
        while not http.started:
            if asyncio.get_running_loop().time() > deadline:
                raise AssertionError("the test server did not start")
            await asyncio.sleep(0.01)
        port = http.servers[0].sockets[0].getsockname()[1]
        yield f"http://127.0.0.1:{port}"
    finally:
        if _LONG_HISTORY_GATE is not None:
            _LONG_HISTORY_GATE.set()
        http.should_exit = True
        await asyncio.gather(serving, return_exceptions=True)
        await server.close()
        if upstream_http is not None and upstream_serving is not None:
            upstream_http.should_exit = True
            await asyncio.gather(upstream_serving, return_exceptions=True)


@pytest_asyncio.fixture
async def real_client(base_url: str) -> AsyncIterator[XBotClient]:
    # No environment scrubbing here on purpose: a loopback client must be
    # buildable on a machine whose proxy variables are hostile (see
    # ``tests/core/test_client.py``), and this fixture is where that is proven
    # end to end rather than worked around.
    #
    client = XBotClient(base_url, timeout=10.0)
    try:
        yield client
    finally:
        await client.close()


class SocketCutProxy:
    """Transparent TCP forwarder that can cut live client connections only."""

    def __init__(self, upstream_url: str) -> None:
        upstream = urlsplit(upstream_url)
        assert upstream.hostname is not None and upstream.port is not None
        self._upstream = (upstream.hostname, upstream.port)
        self._server: asyncio.Server | None = None
        self._connections: set[tuple[asyncio.StreamWriter, asyncio.StreamWriter]] = set()
        self.accepted = 0

    async def start(self) -> str:
        self._server = await asyncio.start_server(self._accept, "127.0.0.1", 0)
        port = self._server.sockets[0].getsockname()[1]
        return f"http://127.0.0.1:{port}"

    async def cut_connections(self) -> int:
        accepted = self.accepted
        connections = tuple(self._connections)
        assert connections, "the TUI has no live connection to cut"
        for client, upstream in connections:
            client.close()
            upstream.close()
        await asyncio.gather(
            *(writer.wait_closed() for pair in connections for writer in pair),
            return_exceptions=True,
        )
        return accepted

    async def cut_and_wait_for_reconnect(self, *, timeout: float = 10.0) -> None:
        accepted = await self.cut_connections()
        deadline = asyncio.get_running_loop().time() + timeout
        while self.accepted <= accepted:
            if asyncio.get_running_loop().time() > deadline:
                raise AssertionError("the CLI did not reconnect after its socket was cut")
            await asyncio.sleep(0.02)

    async def stop(self) -> None:
        if self._connections:
            await self.cut_connections()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    async def _accept(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        upstream_reader, upstream_writer = await asyncio.open_connection(*self._upstream)
        pair = (writer, upstream_writer)
        self._connections.add(pair)
        self.accepted += 1

        async def relay(
            source: asyncio.StreamReader,
            target: asyncio.StreamWriter,
        ) -> None:
            while data := await source.read(64 * 1024):
                target.write(data)
                await target.drain()

        relays = {
            asyncio.create_task(relay(reader, upstream_writer)),
            asyncio.create_task(relay(upstream_reader, writer)),
        }
        try:
            await asyncio.wait(relays, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in relays:
                task.cancel()
            await asyncio.gather(*relays, return_exceptions=True)
            self._connections.discard(pair)
            writer.close()
            upstream_writer.close()
            await asyncio.gather(
                writer.wait_closed(),
                upstream_writer.wait_closed(),
                return_exceptions=True,
            )


@pytest_asyncio.fixture
async def socket_cut_proxy(base_url: str) -> AsyncIterator[tuple[str, SocketCutProxy]]:
    proxy = SocketCutProxy(base_url)
    url = await proxy.start()
    try:
        yield url, proxy
    finally:
        await proxy.stop()


def tui(client: XBotClient, *, mode="new") -> TuiApp:
    return tui_app(
        client,
        config=TransportConfig(
            session_id=SESSION_ID,
            thread_id=THREAD_ID,
            mode=mode,
            reconnect_delays=(0.05, 0.1, 0.25),
        ),
        render_interval=0.01,
    )


def status_text(app: TuiApp) -> str:
    content = app.query_one("#status", StatusBar).content
    return str(getattr(content, "plain", "") or "")


def connected_and_idle(app: TuiApp) -> bool:
    from XBotv2.tui.impl.status import Connection, ServerTurn
    if app.controller is None:
        return False
    state = app.controller.state
    return (state.facts.connection is Connection.CONNECTED
            and state.thread is not None
            and state.facts.server_turn is not ServerTurn.RUNNING
            and not state.facts.turn_open)


def pty_connected(screen: str) -> bool:
    return "❯" in screen and any(
        ("default/test" in line or "minimax/MiniMax-M3" in line)
        and not line.lstrip().startswith(("Connecting", "Disconnected"))
        for line in screen.splitlines()
    )


def transcript_text(app: TuiApp) -> str:
    scroll = app.query_one("#transcript", TranscriptScroll)
    parts: list[str] = []
    for entry in scroll.children:
        for widget in entry.query("Static"):
            content = getattr(widget, "content", None)
            parts.append(
                str(getattr(content, "plain", "") or getattr(content, "markup", "") or "")
            )
    return "\n".join(parts)


async def wait_for(
    pilot,
    predicate: Callable[[], bool],
    *,
    seconds: float = 8.0,
    description: str = "condition",
) -> None:
    """Pause the app until ``predicate`` holds, or fail with what was on screen."""
    deadline = asyncio.get_running_loop().time() + seconds
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.02)
        await pilot.pause()
    raise AssertionError(f"timed out waiting for {description}")


# --- the handshake --------------------------------------------------------


def _tmux(*args: str) -> str:
    if args and args[0] == "new-session" and os.environ.get("PYTHONPATH"):
        child_env = shlex.join(["env", f"PYTHONPATH={os.environ['PYTHONPATH']}"])
        args = (*args[:-1], f"{child_env} {args[-1]}")
    result = subprocess.run(
        ["tmux", *args],
        capture_output=True,
        check=False,
        text=True,
    )
    if result.returncode:
        raise AssertionError(result.stderr.strip() or result.stdout.strip())
    return result.stdout


def _resize_tmux_window(session_name: str, width: int, height: int) -> None:
    """Set and verify detached-window dimensions; new-session -x/-y may be ignored."""
    _tmux(
        "resize-window",
        "-t",
        session_name,
        "-x",
        str(width),
        "-y",
        str(height),
    )
    actual = _tmux(
        "display-message",
        "-p",
        "-t",
        session_name,
        "#{pane_width}x#{pane_height}",
    ).strip()
    expected = f"{width}x{height}"
    if actual != expected:
        raise AssertionError(
            f"tmux pane {session_name!r} is {actual}; expected {expected}"
        )
    # Textual negotiates the terminal's in-band resize protocol and then
    # deliberately ignores SIGWINCH. Detached tmux changes the PTY dimensions
    # above but emits no negotiated resize sequence, leaving the app's old frame
    # merely clipped by the new pane. Send the terminal-side event a real
    # interactive resize supplies so this remains a product render test.
    _tmux(
        "send-keys",
        "-t",
        session_name,
        "-l",
        f"\x1b[48;{height};{width};0;0t",
    )


def _capture_tmux_screen(session_name: str) -> str:
    return _tmux("capture-pane", "-p", "-J", "-t", session_name)


async def _wait_for_tmux_screen(
    session_name: str,
    predicate: Callable[[str], bool],
    *,
    description: str,
    seconds: float = 10.0,
) -> str:
    deadline = asyncio.get_running_loop().time() + seconds
    screen = ""
    while asyncio.get_running_loop().time() < deadline:
        try:
            screen = _capture_tmux_screen(session_name)
        except AssertionError:
            screen = ""
        if predicate(screen):
            return screen
        await asyncio.sleep(0.05)
    raise AssertionError(f"timed out waiting for {description}; screen:\n{screen}")


async def _stop_tmux_tui(session_name: str) -> None:
    """Exit one real TUI and prove its PTY process stopped."""
    _tmux("send-keys", "-t", session_name, "C-c")
    deadline = asyncio.get_running_loop().time() + 5.0
    screen = ""
    while asyncio.get_running_loop().time() < deadline:
        try:
            screen = _capture_tmux_screen(session_name)
            pane_dead = _tmux(
                "display-message", "-p", "-t", session_name, "#{pane_dead}"
            ).strip()
        except AssertionError:
            return
        if pane_dead == "1":
            return
        await asyncio.sleep(0.05)
    raise AssertionError(
        f"Ctrl-C did not exit real CLI TUI {session_name!r}; screen:\n{screen}"
    )


@pytest.mark.parametrize("base_url", ["interaction"], indirect=True)
async def test_real_cli_tui_pty_completes_permission_and_user_input_round_trip(
    real_client: XBotClient,
    socket_cut_proxy: tuple[str, SocketCutProxy],
    tmp_path: Path,
) -> None:
    """Drive the installed CLI in tmux, not Textual's in-process pilot."""
    if shutil.which("tmux") is None:
        pytest.skip("tmux is required for the real TTY interaction smoke")

    session_name = f"xbot-tui-{uuid.uuid4().hex[:10]}"
    repo_root = Path(__file__).resolve().parents[3]
    xbot = Path(sys.executable).with_name("xbot")
    command = shlex.join([
        str(xbot),
        "tui",
        "--server",
        socket_cut_proxy[0],
        "--no-plugins",
    ])
    captures = tmp_path / "pty-captures"
    captures.mkdir()
    try:
        _tmux(
            "new-session",
            "-d",
            "-s",
            session_name,
            "-x",
            "120",
            "-y",
            "40",
            "-c",
            str(repo_root),
            command,
        )
        _resize_tmux_window(session_name, 120, 40)
        ready = await _wait_for_tmux_screen(
            session_name,
            lambda screen: pty_connected(screen),
            description="the real CLI TUI to connect over PTY",
        )
        (captures / "ready.txt").write_text(ready, encoding="utf-8")

        _tmux("send-keys", "-t", session_name, "-l", "ask me a question")
        _tmux("send-keys", "-t", session_name, "Enter")
        permission_screen = await _wait_for_tmux_screen(
            session_name,
            lambda screen: "ask_user" in screen
            and "Allow once" in screen
            and "Allow for this session" in screen
            and "Deny" in screen
            and any(line.lstrip().startswith("● ask_user") for line in screen.splitlines()),
            description="the permission request rendered in the real TTY",
        )
        assert '"options": [' not in permission_screen
        assert "Tool: ask_user" in permission_screen
        assert "Enter confirm · Esc deny" in permission_screen
        (captures / "permission.txt").write_text(
            permission_screen, encoding="utf-8"
        )

        await socket_cut_proxy[1].cut_and_wait_for_reconnect()
        permission_reconnected = await _wait_for_tmux_screen(
            session_name,
            lambda screen: (
                "Permission required" in screen
                and "Tool: ask_user" in screen
                and "Allow once" in screen
                and "Enter confirm · Esc deny" in screen
            ),
            description="the pending permission after a real socket reconnect",
        )
        assert permission_reconnected.count("❯ ask me a question") == 1
        assert "▸ Allow once" in permission_reconnected
        (captures / "permission-reconnected.txt").write_text(
            permission_reconnected, encoding="utf-8"
        )

        _resize_tmux_window(session_name, 80, 24)
        permission_compact = await _wait_for_tmux_screen(
            session_name,
            lambda screen: (
                "Permission required" in screen
                and "Tool: ask_user" in screen
                and "Allow for this session" in screen
                and "Enter confirm · Esc deny" in screen
                and "? Shortcuts" in screen
            ),
            description="the permission card after an 80x24 resize",
        )
        assert all(cell_len(line) <= 80 for line in permission_compact.splitlines())
        (captures / "permission-80x24.txt").write_text(
            permission_compact, encoding="utf-8"
        )
        _resize_tmux_window(session_name, 120, 40)

        _tmux("send-keys", "-t", session_name, "C-o")
        tool_expanded = await _wait_for_tmux_screen(
            session_name,
            lambda screen: "▾" in screen and "options:" in screen,
            description="expanded tool arguments in the transcript",
        )
        assert "Permission required" in tool_expanded
        assert "Tool: ask_user" in tool_expanded
        assert "Allow once" in tool_expanded
        assert "Deny" in tool_expanded
        (captures / "tool-expanded.txt").write_text(
            tool_expanded, encoding="utf-8"
        )
        _tmux("send-keys", "-t", session_name, "C-o")
        permission_screen = await _wait_for_tmux_screen(
            session_name,
            lambda screen: "Permission required" in screen
            and "options:" not in screen,
            description="folded tool arguments hidden again",
        )

        sessions = await real_client.list_sessions()
        assert len(sessions.sessions) == 1
        session_id = sessions.sessions[0].session_id
        opened = await real_client.open_session(
            session_id=session_id,
            thread_id=THREAD_ID,
            mode="resume",
        )
        assert [item["kind"] for item in opened.data.pending_interactions] == ["permission_request"]
        _tmux("send-keys", "-t", session_name, "Enter")
        question_screen = await _wait_for_tmux_screen(
            session_name,
            lambda screen: "Which deployment window?" in screen
            and "Tuesday" in screen
            and "Thursday" in screen
            and "Requested by ask_user" in screen
            and "Enter confirm · Esc skip" in screen,
            description="the user-input request after permission approval",
        )
        assert "Requested by ask_user" in question_screen
        assert "Enter confirm · Esc skip" in question_screen
        assert "Write your own answer" in question_screen
        (captures / "question.txt").write_text(question_screen, encoding="utf-8")

        await socket_cut_proxy[1].cut_and_wait_for_reconnect()
        question_reconnected = await _wait_for_tmux_screen(
            session_name,
            lambda screen: (
                "Which deployment window?" in screen
                and "▸ Tuesday" in screen
                and "Enter confirm · Esc skip" in screen
            ),
            description="the selected question after a real socket reconnect",
        )
        assert question_reconnected.count("❯ ask me a question") == 1
        (captures / "question-reconnected.txt").write_text(
            question_reconnected, encoding="utf-8"
        )

        _resize_tmux_window(session_name, 80, 24)
        question_compact = await _wait_for_tmux_screen(
            session_name,
            lambda screen: (
                "Question" in screen
                and "Which deployment window?" in screen
                and "Requested by ask_user" in screen
                and "Thursday" in screen
                and "Enter confirm · Esc skip" in screen
            ),
            description="the question card after an 80x24 resize",
        )
        assert all(cell_len(line) <= 80 for line in question_compact.splitlines())
        (captures / "question-80x24.txt").write_text(
            question_compact, encoding="utf-8"
        )
        _resize_tmux_window(session_name, 120, 40)

        opened = await real_client.open_session(
            session_id=session_id,
            thread_id=THREAD_ID,
            mode="resume",
        )
        assert [item["kind"] for item in opened.data.pending_interactions] == ["user_input_required"]
        _tmux("send-keys", "-t", session_name, "Enter")
        answer_screen = await _wait_for_tmux_screen(
            session_name,
            lambda screen: REPLY in screen
            and "▸ Think" in screen and "I am checking the request" not in screen,
            description="the completed answer and Think block",
        )
        (captures / "answer.txt").write_text(answer_screen, encoding="utf-8")

        await socket_cut_proxy[1].cut_and_wait_for_reconnect()
        idle_reconnected = await _wait_for_tmux_screen(
            session_name,
            lambda screen: REPLY in screen
            and "❯ ask me a question" in screen,
            description="the completed turn after an idle socket reconnect",
        )
        assert idle_reconnected.count("❯ ask me a question") == 1
        (captures / "idle-reconnected.txt").write_text(
            idle_reconnected, encoding="utf-8"
        )

        long_tail = ("second pasted line 二 " + ("long paste word " * 100)).rstrip()
        _tmux(
            "set-buffer",
            "-b",
            "xbot-follow-up",
            f"follow-up question\n{long_tail}",
        )
        _tmux(
            "paste-buffer",
            "-p",
            "-r",
            "-b",
            "xbot-follow-up",
            "-t",
            session_name,
        )
        paste_screen = await _wait_for_tmux_screen(
            session_name,
            lambda screen: "long paste word" in screen
            and pty_connected(screen),
            description="the bracketed paste to finish in the composer",
        )
        (captures / "paste-composer.txt").write_text(
            paste_screen, encoding="utf-8"
        )
        _tmux("send-keys", "-t", session_name, "-l", "!")
        edited_screen = await _wait_for_tmux_screen(
            session_name,
            lambda screen: "word!" in screen and pty_connected(screen),
            description="continuing to edit after the paste",
        )
        (captures / "paste-edited.txt").write_text(
            edited_screen, encoding="utf-8"
        )
        _tmux("send-keys", "-t", session_name, "Enter")
        follow_up_screen = await _wait_for_tmux_screen(
            session_name,
            lambda screen: screen.count(REPLY) >= 2 and "word!" in screen
            and "Ask XBot anything" in screen,
            description="a long bracketed paste edited before the second turn",
        )
        (captures / "follow-up.txt").write_text(
            follow_up_screen, encoding="utf-8"
        )
        assert "❯ follow-up question" in follow_up_screen
        assert "word!" in follow_up_screen
        history = await real_client.list_messages(
            session_id,
            THREAD_ID,
            limit=100,
        )
        human_inputs = [
            item.content
            for item in history.items
            if isinstance(item, HumanInputRecord)
        ]
        assert human_inputs == [
            "ask me a question",
            f"follow-up question\n{long_tail}!",
        ]

        other_session = "pty-switch-target"
        await real_client.open_session(
            session_id=other_session,
            thread_id=THREAD_ID,
            mode="new",
        )
        _tmux(
            "send-keys", "-t", session_name, "-l", f"/session {other_session}"
        )
        _tmux("send-keys", "-t", session_name, "Enter")
        other_screen = await _wait_for_tmux_screen(
            session_name,
            lambda screen: f"Switched to {other_session}" in screen,
            description="switching sessions from the real TUI",
        )
        (captures / "switch-away.txt").write_text(other_screen, encoding="utf-8")
        await socket_cut_proxy[1].cut_and_wait_for_reconnect()
        _tmux("send-keys", "-t", session_name, "-l", f"/session {session_id}")
        _tmux("send-keys", "-t", session_name, "Enter")
        restored_screen = await _wait_for_tmux_screen(
            session_name,
            lambda screen: "follow-up question" in screen
            and REPLY in screen,
            description="returning to the original session and restoring its history",
        )
        (captures / "switch-back.txt").write_text(
            restored_screen, encoding="utf-8"
        )

        await _stop_tmux_tui(session_name)
    finally:
        try:
            _tmux("kill-session", "-t", session_name)
        except AssertionError:
            pass


@pytest.mark.parametrize("base_url", ["thinking_stream"], indirect=True)
async def test_real_cli_tui_pty_shows_thinking_block_while_reasoning_streams(
    socket_cut_proxy: tuple[str, SocketCutProxy],
    tmp_path: Path,
) -> None:
    """The thinking block must be visible before the assistant completes."""
    if shutil.which("tmux") is None:
        pytest.skip("tmux is required for the real TTY interaction smoke")

    session_name = f"xbot-think-{uuid.uuid4().hex[:10]}"
    repo_root = Path(__file__).resolve().parents[3]
    xbot = Path(sys.executable).with_name("xbot")
    command = shlex.join([
        str(xbot),
        "tui",
        "--server",
        socket_cut_proxy[0],
        "--no-plugins",
    ])
    captures = tmp_path / "thinking-pty-captures"
    captures.mkdir()
    try:
        _tmux(
            "new-session",
            "-d",
            "-s",
            session_name,
            "-x",
            "80",
            "-y",
            "24",
            "-c",
            str(repo_root),
            command,
        )
        _resize_tmux_window(session_name, 80, 24)
        await _wait_for_tmux_screen(
            session_name,
            lambda screen: pty_connected(screen),
            description="the real CLI TUI to connect before streaming reasoning",
        )
        _tmux("send-keys", "-t", session_name, "-l", "show your reasoning")
        _tmux("send-keys", "-t", session_name, "Enter")

        streaming = await _wait_for_tmux_screen(
            session_name,
            lambda screen: (
                "Think" in screen
                and "streaming" in screen
                and "First, I am checking" not in screen
                and "▸ Think" in screen
                and REPLY not in screen
            ),
            description="a visible Think block before the final answer",
        )
        assert len(streaming.splitlines()) == 24
        assert max(map(len, streaming.splitlines()), default=0) <= 80
        assert "✳ Thinking…" not in streaming
        (captures / "thinking-streaming.txt").write_text(
            streaming, encoding="utf-8"
        )
        assert not any("█ █ ▾ Think" in line for line in streaming.splitlines())

        await socket_cut_proxy[1].cut_and_wait_for_reconnect()

        completed = await _wait_for_tmux_screen(
            session_name,
            lambda screen: (
                REPLY in screen
                and "▸ Think" in screen
                and "Worked for" in screen
                and "the request before answering." not in screen
                and "show your reasoning" in screen
            ),
            description="the same Think block after the assistant completes",
        )
        assert "ctx ~" in completed
        assert len(completed.splitlines()) == 24
        assert max(map(len, completed.splitlines()), default=0) <= 80
        (captures / "thinking-completed.txt").write_text(
            completed, encoding="utf-8"
        )
        assert completed.count("▸ Think") == 1
        assert "✳ Thinking…" not in completed
        assert "show your reasoning" in completed
        assert "▸ Think" in completed
        assert not any("█ █ ▸ Think" in line for line in completed.splitlines())

        _tmux("send-keys", "-t", session_name, "C-o")
        await _wait_for_tmux_screen(
            session_name,
            lambda screen: "▾ Think" in screen and "the request before answering." in screen,
            description="the complete reasoning after reconnecting and expanding",
        )
        _tmux("send-keys", "-t", session_name, "-l", "follow-up after thinking")
        _tmux("send-keys", "-t", session_name, "Enter")
        follow_up = await _wait_for_tmux_screen(
            session_name,
            lambda screen: "follow-up after thinking" in screen
            and screen.count(REPLY) >= 2,
            description="a second turn following the streamed-thinking reply",
        )
        (captures / "follow-up-turn.txt").write_text(
            follow_up, encoding="utf-8"
        )
        assert any(
            line.lstrip().startswith("❯ follow-up after thinking")
            for line in follow_up.splitlines()
        ), "the follow-up user turn has the conversation marker at 80x24"
    finally:
        try:
            await _stop_tmux_tui(session_name)
        except AssertionError:
            pass
        try:
            _tmux("kill-session", "-t", session_name)
        except AssertionError:
            pass


@pytest.mark.parametrize(
    ("base_url", "same_frame"),
    [
        pytest.param("unicode_tool", False, id="long-output"),
        pytest.param("unicode_compact", True, id="args-and-result"),
    ],
    indirect=["base_url"],
)
async def test_real_cli_keeps_long_unicode_tool_payload_operable_at_80x24(
    real_client: XBotClient,
    base_url: str,
    same_frame: bool,
    tmp_path: Path,
) -> None:
    if shutil.which("tmux") is None:
        pytest.skip("tmux is required for the real TTY interaction smoke")

    session_name = f"xbot-unicode-{uuid.uuid4().hex[:10]}"
    repo_root = Path(__file__).resolve().parents[3]
    xbot = Path(sys.executable).with_name("xbot")
    captures = tmp_path / "unicode-pty-captures"
    captures.mkdir()
    command = shlex.join([
        str(xbot), "tui", "--server", base_url, "--no-plugins",
    ])
    try:
        _tmux(
            "new-session", "-d", "-s", session_name, "-x", "80", "-y", "24",
            "-c", str(repo_root), command,
        )
        _resize_tmux_window(session_name, 80, 24)
        await _wait_for_tmux_screen(
            session_name, lambda screen: pty_connected(screen),
            description="the Unicode payload TUI to connect",
        )
        _tmux("send-keys", "-t", session_name, "-l", "render 漢字🙂 and long code")
        _tmux("send-keys", "-t", session_name, "Enter")
        completed = await _wait_for_tmux_screen(
            session_name,
            lambda screen: (
                "Unicode complete" in screen
                and "streaming" not in screen
                and "✳ Thinking" not in screen
            ),
            description="the long Unicode tool turn to complete",
        )
        assert len(completed.splitlines()) == 24
        assert all(cell_len(line) <= 80 for line in completed.splitlines())
        assert "❯" in completed and "default/test" in completed
        (captures / "unicode-completed-80x24.txt").write_text(
            completed, encoding="utf-8"
        )

        _tmux("send-keys", "-t", session_name, "C-o")
        expanded = await _wait_for_tmux_screen(
            session_name,
            lambda screen: (
                "▾" in screen
                and "漢字" in screen
                and "printf" in screen and "Command" not in screen
                and (not same_frame or "STDOUT / STDERR" in screen)
            ),
            description="the Unicode tool disclosure to expand",
        )
        assert all(cell_len(line) <= 80 for line in expanded.splitlines())
        (captures / "unicode-tool-expanded-80x24.txt").write_text(
            expanded, encoding="utf-8"
        )
        if not same_frame:
            for _ in range(24):
                if "STDOUT / STDERR" in _capture_tmux_screen(session_name):
                    break
                _tmux("send-keys", "-t", session_name, "-H", *map("{:02x}".format, b"\x1b[<65;22;7M"))
                await asyncio.sleep(0.08)
            stdout = await _wait_for_tmux_screen(
                session_name, lambda screen: "STDOUT / STDERR" in screen and "漢字" in screen,
                description="mouse-wheel access to stdout in the same tool disclosure",
            )
            (captures / "unicode-stdout-80x24.txt").write_text(stdout, encoding="utf-8")
        if same_frame:
            # The expanded payload is taller than the transcript viewport. The
            # tool header is visible again after the reader folds the payload.
            _tmux("send-keys", "-t", session_name, "C-o")
            folded = await _wait_for_tmux_screen(
                session_name,
                lambda screen: "Ran printf" in screen
                and "▸" in screen
                and "Unicode complete" in screen,
                description="the Unicode tool disclosure to fold again",
            )
            assert all(cell_len(line) <= 80 for line in folded.splitlines())
            (captures / "unicode-tool-folded-80x24.txt").write_text(
                folded, encoding="utf-8"
            )

        sessions = await real_client.list_sessions()
        session_id = sessions.sessions[0].session_id
        history = await real_client.list_messages(session_id, THREAD_ID, limit=20)
        tools = [item for item in history.items if isinstance(item, ToolRecord)]
        assert len(tools) == 1
        assert tools[0].call.name == "shell"
        assert any(
            "漢字🙂" in getattr(part, "text", "")
            for part in tools[0].outcome.output.parts
        )
        await _stop_tmux_tui(session_name)
    finally:
        try:
            _tmux("kill-session", "-t", session_name)
        except AssertionError:
            pass


@pytest.mark.parametrize("base_url", ["minimax_thinking"], indirect=True)
@pytest.mark.parametrize(
    "terminal_size",
    [
        pytest.param((80, 24), id="80x24"),
        pytest.param((100, 28), id="100x28"),
        pytest.param((120, 40), id="120x40"),
    ],
)
async def test_minimax_thinking_runs_through_provider_server_and_textual_pty(
    base_url: str,
    tmp_path: Path,
    terminal_size: tuple[int, int],
) -> None:
    """Configured provider reasoning must survive the real client/server path."""
    if shutil.which("tmux") is None:
        pytest.skip("tmux is required for the real TTY interaction smoke")

    width, height = terminal_size
    session_name = f"xbot-m3-{width}-{height}-{uuid.uuid4().hex[:8]}"
    repo_root = Path(__file__).resolve().parents[3]
    xbot = Path(sys.executable).with_name("xbot")
    command = shlex.join([
        str(xbot),
        "tui",
        "--server",
        base_url,
        "--no-plugins",
    ])
    captures = tmp_path / "minimax-pty-captures" / f"{width}x{height}"
    captures.mkdir(parents=True)
    try:
        _tmux(
            "new-session",
            "-d",
            "-s",
            session_name,
            "-x",
            str(width),
            "-y",
            str(height),
            "-c",
            str(repo_root),
            command,
        )
        _resize_tmux_window(session_name, width, height)
        await _wait_for_tmux_screen(
            session_name,
            lambda screen: pty_connected(screen),
            description="the real client to attach to the MiniMax-configured server",
        )
        _tmux("send-keys", "-t", session_name, "/detail on", "Enter")
        await _wait_for_tmux_screen(
            session_name, lambda screen: "Live thinking expanded" in screen,
            description="the live thinking preference",
        )
        _tmux("send-keys", "-t", session_name, "-l", "explain the next step")
        _tmux("send-keys", "-t", session_name, "Enter")

        streaming = await _wait_for_tmux_screen(
            session_name,
            lambda screen: (
                "Think" in screen
                and "Checking the request." in screen
                and "MiniMax response." not in screen
            ),
            description="provider thinking before its final text arrives",
        )
        (captures / "streaming.txt").write_text(streaming, encoding="utf-8")

        completed = await _wait_for_tmux_screen(
            session_name,
            lambda screen: (
                "▸ Think" in screen
                and "MiniMax response." in screen
                and "explain the next step" in screen
                and "✳ Thinking" not in screen
            ),
            description="provider reasoning and final text in the completed turn",
        )
        (captures / "completed.txt").write_text(completed, encoding="utf-8")
        assert len(streaming.splitlines()) == height
        assert max(map(cell_len, streaming.splitlines()), default=0) <= width
        assert len(completed.splitlines()) == height
        assert max(map(cell_len, completed.splitlines()), default=0) <= width
        assert completed.count("▸ Think") == 1
        assert "✳ Thinking…" not in completed
        assert "explain the next step" in completed
        assert "▸ Think" in completed
        assert not any("█ █ ▸ Think" in line for line in completed.splitlines())

        _tmux("send-keys", "-t", session_name, "C-o")
        expanded = await _wait_for_tmux_screen(
            session_name,
            lambda screen: "▾ Think" in screen
            and "MiniMax response." in screen,
            description="the completed reasoning block expanded in the TTY",
        )
        expanded_lines = expanded.splitlines()
        think_line = next(
            index for index, line in enumerate(expanded_lines) if "▾ Think" in line
        )
        answer_line = next(
            index
            for index, line in enumerate(expanded_lines)
            if "MiniMax response." in line
        )
        assert "Checking the request." in expanded_lines[think_line + 1]
        assert answer_line - think_line == 2, (
            "one reasoning line uses one body row beneath its header; "
            "the block must not reserve the maximum-height window"
        )
        (captures / "think-expanded.txt").write_text(expanded, encoding="utf-8")
        _tmux("send-keys", "-t", session_name, "C-o")
        folded_again = await _wait_for_tmux_screen(
            session_name,
            lambda screen: "▸ Think" in screen
            and "explain the next step" in screen,
            description="the block folded again with the user prompt visible",
        )
        (captures / "think-folded-again.txt").write_text(
            folded_again, encoding="utf-8"
        )

        provider_request = json.loads(
            (tmp_path / "minimax-provider-request.json").read_text(encoding="utf-8")
        )
        assert provider_request["thinking"] == {"type": "adaptive"}
        assert "reasoning_effort" not in provider_request
    finally:
        try:
            await _stop_tmux_tui(session_name)
        except AssertionError:
            pass
        try:
            _tmux("kill-session", "-t", session_name)
        except AssertionError:
            pass


@pytest.mark.parametrize("base_url", ["thinking_activity"], indirect=True)
async def test_real_cli_tui_pty_shows_thinking_activity_without_reasoning(
    base_url: str,
    tmp_path: Path,
) -> None:
    """A slow ordinary turn shows activity without inventing reasoning text."""
    if shutil.which("tmux") is None:
        pytest.skip("tmux is required for the real TTY interaction smoke")

    session_name = f"xbot-work-{uuid.uuid4().hex[:10]}"
    repo_root = Path(__file__).resolve().parents[3]
    xbot = Path(sys.executable).with_name("xbot")
    command = shlex.join([
        str(xbot),
        "tui",
        "--server",
        base_url,
        "--no-plugins",
    ])
    captures = tmp_path / "thinking-activity-pty-captures"
    captures.mkdir()
    try:
        _tmux(
            "new-session",
            "-d",
            "-s",
            session_name,
            "-x",
            "80",
            "-y",
            "24",
            "-c",
            str(repo_root),
            command,
        )
        _resize_tmux_window(session_name, 80, 24)
        await _wait_for_tmux_screen(
            session_name,
            lambda screen: pty_connected(screen),
            description="the real CLI TUI to connect before the slow response",
        )
        _tmux("send-keys", "-t", session_name, "-l", "wait for a normal reply")
        _tmux("send-keys", "-t", session_name, "Enter")

        thinking = await _wait_for_tmux_screen(
            session_name,
            lambda screen: "Thinking" in screen and REPLY not in screen,
            description="a visible thinking activity before any provider text arrives",
        )
        assert "First, I am checking" not in thinking
        assert len(thinking.splitlines()) == 24
        assert max(map(len, thinking.splitlines()), default=0) <= 80
        (captures / "thinking-activity.txt").write_text(
            thinking, encoding="utf-8"
        )

        completed = await _wait_for_tmux_screen(
            session_name,
            lambda screen: REPLY in screen and "Thinking" not in screen,
            description="the normal answer to replace its transient thinking activity",
        )
        assert len(completed.splitlines()) == 24
        (captures / "completed.txt").write_text(completed, encoding="utf-8")
    finally:
        try:
            await _stop_tmux_tui(session_name)
        except AssertionError:
            pass
        try:
            _tmux("kill-session", "-t", session_name)
        except AssertionError:
            pass


@pytest.mark.parametrize("base_url", ["core"], indirect=True)
async def test_real_cli_settings_command_edits_reviews_and_saves_an_overlay(
    real_client: XBotClient,
    base_url: str,
    tmp_path: Path,
) -> None:
    """The command focuses source, previews a draft and saves through HTTP."""
    if shutil.which("tmux") is None:
        pytest.skip("tmux is required for the real TTY interaction smoke")
    await real_client.open_session(session_id=SESSION_ID, thread_id=THREAD_ID, mode="new")
    catalog = await real_client.list_configuration(SESSION_ID, THREAD_ID)
    resource = next(resource for resource in catalog.resources if resource.id == "config:overlay")
    scope = resource.scopes[0]
    original = await real_client.get_configuration(SESSION_ID, THREAD_ID, resource.id, scope=scope)
    comment = "# Edited from the terminal\n"
    name = f"xbot-settings-{uuid.uuid4().hex[:10]}"
    captures = tmp_path / "settings-pty-captures"
    captures.mkdir()
    command = shlex.join([
        str(Path(sys.executable).with_name("xbot")), "tui", "--server", base_url,
        "--session", SESSION_ID, "--no-plugins", "--data-dir", str(tmp_path / "client-data"),
    ])
    try:
        _tmux("new-session", "-d", "-s", name, "-x", "80", "-y", "24",
              "-c", str(Path(__file__).resolve().parents[3]), command)
        _resize_tmux_window(name, 80, 24)
        await _wait_for_tmux_screen(name, pty_connected, description="the client to attach")
        _tmux("send-keys", "-t", name, "-l", "/settings")
        _tmux("send-keys", "-t", name, "Enter")
        await _wait_for_tmux_screen(
            name, lambda screen: "Runtime variables" in screen and "Inherited" in screen,
            description="settings form with inherited values",
        )
        _tmux("send-keys", "-t", name, "Down", "Enter")
        await _wait_for_tmux_screen(
            name, lambda screen: "Read-only" in screen and "session_id" in screen,
            description="the read-only runtime variables page",
        )
        _tmux("send-keys", "-t", name, "Down", "Enter")
        opened = await _wait_for_tmux_screen(
            name, lambda screen: "Plugin overlay" in screen and "Edit plugin settings in YAML" in screen,
            description="the default editable configuration resource",
        )
        (captures / "opened.txt").write_text(opened, encoding="utf-8")
        assert original.source not in opened
        _tmux("set-buffer", "-b", name, "--", comment)
        _tmux("paste-buffer", "-p", "-r", "-d", "-b", name, "-t", name)
        await _wait_for_tmux_screen(
            name, lambda screen: "# Edited from the terminal" in screen,
            description="the bracketed paste applied to the editor",
        )
        _tmux("send-keys", "-t", name, "C-g")
        reviewed = await _wait_for_tmux_screen(
            name, lambda screen: "+# Edited from the terminal" in screen,
            description="the unsaved change in the review",
        )
        (captures / "reviewed.txt").write_text(reviewed, encoding="utf-8")
        _tmux("send-keys", "-t", name, "C-s")
        saved = await _wait_for_tmux_screen(
            name, lambda screen: "Saved." in screen,
            description="the persisted server configuration",
        )
        (captures / "saved.txt").write_text(saved, encoding="utf-8")
        document = await real_client.get_configuration(SESSION_ID, THREAD_ID, resource.id, scope=scope)
        assert document.content == comment + original.content
        _tmux("send-keys", "-t", name, "Escape")
        closed = await _wait_for_tmux_screen(
            name, lambda screen: "Edit plugin settings in YAML" not in screen and pty_connected(screen),
            description="returning to the conversation",
        )
        (captures / "closed.txt").write_text(closed, encoding="utf-8")
    finally:
        try:
            await _stop_tmux_tui(name)
        except AssertionError:
            pass
        finally:
            try:
                _tmux("kill-session", "-t", name)
            except AssertionError:
                pass

@pytest.mark.parametrize("base_url", ["queue_stream"], indirect=True)
async def test_real_cli_supports_all_three_delivery_modes(
    real_client: XBotClient,
    base_url: str,
) -> None:
    """The key gesture, server queue, and compact visible strip must agree."""
    if shutil.which("tmux") is None:
        pytest.skip("tmux is required for the real TTY interaction smoke")

    session_name = f"xbot-queue-{uuid.uuid4().hex[:10]}"
    repo_root = Path(__file__).resolve().parents[3]
    command = shlex.join([
        sys.executable, "-m", "XBotv2.main",
        "tui",
        "--server",
        base_url,
        "--session",
        SESSION_ID,
        "--no-plugins",
    ])
    try:
        await real_client.open_session(
            session_id=SESSION_ID,
            thread_id=THREAD_ID,
            mode="new",
        )
        _tmux(
            "new-session",
            "-d",
            "-s",
            session_name,
            "-x",
            "80",
            "-y",
            "24",
            "-c",
            str(repo_root),
            command,
        )
        _resize_tmux_window(session_name, 80, 24)
        await _wait_for_tmux_screen(
            session_name,
            lambda screen: pty_connected(screen),
            description="the real CLI TUI to connect before queueing",
        )
        _tmux("send-keys", "-t", session_name, "-l", "first request")
        _tmux("send-keys", "-t", session_name, "Enter")
        await _wait_for_tmux_screen(
            session_name,
            lambda screen: "Thinking" in screen,
            description="the first provider turn to be running",
        )

        _tmux("send-keys", "-t", session_name, "-l", "queued follow-up")
        _tmux("send-keys", "-t", session_name, "M-j")
        _tmux("send-keys", "-t", session_name, "-l", "second line")
        _tmux("send-keys", "-t", session_name, "Tab")
        strip = await _wait_for_tmux_screen(
            session_name,
            lambda screen: (
                "queued follow-up" in screen
                and "Next turn" in screen
                and "Thinking" in screen
            ),
            description="the queued prompt visible above the composer during the first turn",
        )
        pending = await real_client.list_pending_inputs(SESSION_ID, THREAD_ID)
        assert [item.content for item in pending.items] == ["queued follow-up\nsecond line"]
        assert "queued follow-up" in strip

        _tmux("send-keys", "-t", session_name, "-l", "next step request")
        _tmux("send-keys", "-t", session_name, "M-n")
        await _wait_for_tmux_screen(
            session_name,
            lambda screen: "next step request" in screen and "Next step" in screen,
            description="Alt+N holding a message until the next step",
        )
        pending = await real_client.list_pending_inputs(SESSION_ID, THREAD_ID)
        assert [(item.content, item.target) for item in pending.items] == [
            ("next step request", "next-step"),
            ("queued follow-up\nsecond line", "next-turn"),
        ]
        _tmux("send-keys", "-t", session_name, "-l", "steer request")
        _tmux("send-keys", "-t", session_name, "Enter")
        completed = await _wait_for_tmux_screen(
            session_name,
            lambda screen: (
                "redirected response" in screen
                and "queued follow-up complete" in screen
            ),
            description="steered reply and queued follow-up after Enter",
        )
        assert "now completing" not in completed
    finally:
        try:
            await _stop_tmux_tui(session_name)
        except AssertionError:
            pass
        try:
            _tmux("kill-session", "-t", session_name)
        except AssertionError:
            pass


@pytest.mark.parametrize("base_url", ["long_history_stream"], indirect=True)
async def test_real_cli_pages_long_history_without_tail_stream_or_resize_jumps(
    real_client: XBotClient,
    base_url: str,
    tmp_path: Path,
) -> None:
    """Exercise server paging and reader anchoring through the production PTY."""
    if shutil.which("tmux") is None:
        pytest.skip("tmux is required for the real TTY interaction smoke")

    session_id = "pty-long-history"
    opened = await real_client.open_session(
        session_id=session_id,
        thread_id=THREAD_ID,
        mode="new",
        history_limit=1,
    )
    cursor = opened.data.event_cursor
    for index in range(30):
        await real_client.send_message(
            session_id,
            THREAD_ID,
            f"history turn {index}",
            request_id=f"history-{index}",
        )
        async for frame in real_client.stream_events(
            session_id, THREAD_ID, after=cursor
        ):
            cursor = frame.sequence
            if frame.kind == "turn_ended":
                break

    session_name = f"xbot-history-{uuid.uuid4().hex[:10]}"
    repo_root = Path(__file__).resolve().parents[3]
    xbot = Path(sys.executable).with_name("xbot")
    command = shlex.join([
        str(xbot),
        "tui",
        "--server",
        base_url,
        "--no-plugins",
        "--session",
        session_id,
        "--thread",
        THREAD_ID,
    ])
    def at_earlier_turn(screen: str) -> bool:
        return re.search(r"history turn 1\b", screen) is not None

    captures = tmp_path / "long-history-pty-captures"
    captures.mkdir()
    try:
        _tmux(
            "new-session", "-d", "-s", session_name, "-x", "80", "-y", "24",
            "-c", str(repo_root), command,
        )
        _resize_tmux_window(session_name, 80, 24)
        tail = await _wait_for_tmux_screen(
            session_name,
            lambda screen: "history turn 29" in screen,
            description="the long-history TUI to attach at its tail",
        )
        (captures / "tail.txt").write_text(tail, encoding="utf-8")

        for _ in range(12):
            _tmux("send-keys", "-t", session_name, "-H", *map("{:02x}".format, b"\x1b[<64;25;9M"))
            await asyncio.sleep(0.035)
            if "history turn 29" not in _capture_tmux_screen(session_name):
                break
        await _wait_for_tmux_screen(
            session_name,
            lambda screen: "history turn" in screen and "history turn 29" not in screen,
            description="wheel scrolling away from the live tail",
        )

        for _ in range(16):
            _tmux("send-keys", "-t", session_name, "PageUp")
            await asyncio.sleep(0.12)
            if at_earlier_turn(_capture_tmux_screen(session_name)):
                break
        older = await _wait_for_tmux_screen(
            session_name,
            lambda screen: at_earlier_turn(screen) and "Jump to bottom" in screen,
            description="PageUp to the earlier history window",
        )
        (captures / "older-page.txt").write_text(older, encoding="utf-8")
        reader_prompt = re.search(r"❯ history turn \d+\b", older)
        assert reader_prompt is not None
        anchor = re.compile(re.escape(reader_prompt.group()) + r"\b")

        _tmux("send-keys", "-t", session_name, "C-o")
        expanded = await _wait_for_tmux_screen(
            session_name,
            lambda screen: anchor.search(screen) is not None and "▾" in screen,
            description="folded blocks to expand without losing the older page",
        )
        (captures / "older-expanded.txt").write_text(expanded, encoding="utf-8")

        _tmux("send-keys", "-t", session_name, "-l", "stream while reading history")
        _tmux("send-keys", "-t", session_name, "Enter")
        async with asyncio.timeout(8):
            while True:
                threads = (await real_client.list_threads(session_id)).threads
                if any(t.thread_id == THREAD_ID and t.turn_status == "running" for t in threads):
                    break
                await asyncio.sleep(0.02)
        streaming = await _wait_for_tmux_screen(
            session_name,
            lambda screen: (
                anchor.search(screen) is not None
                and "stream while reading history" not in screen
                and "Checking the long conversation" not in screen
            ),
            description="the older reader anchor while the off-screen tail streams",
        )
        (captures / "streaming-anchor-80x24.txt").write_text(
            streaming, encoding="utf-8"
        )

        _resize_tmux_window(session_name, 100, 28)
        resized = await _wait_for_tmux_screen(
            session_name,
            lambda screen: (
                anchor.search(screen) is not None
                and "stream while reading history" not in screen
                and max(map(cell_len, screen.splitlines()), default=0) == 100
            ),
            description="the reader anchor after a live resize",
        )
        assert all(cell_len(line) <= 100 for line in resized.splitlines())
        (captures / "streaming-anchor-100x28.txt").write_text(
            resized, encoding="utf-8"
        )
        _resize_tmux_window(session_name, 80, 24)
        assert _LONG_HISTORY_GATE is not None
        _LONG_HISTORY_GATE.set()
        async with asyncio.timeout(12):
            while True:
                threads = (await real_client.list_threads(session_id)).threads
                if any(t.thread_id == THREAD_ID and t.turn_status == "idle" for t in threads):
                    break
                await asyncio.sleep(0.02)

        completed_anchored = await _wait_for_tmux_screen(
            session_name,
            lambda screen: anchor.search(screen) is not None,
            description="the older reader anchor after streaming completes",
            seconds=12,
        )
        (captures / "completed-anchor-80x24.txt").write_text(
            completed_anchored, encoding="utf-8"
        )

        _tmux("send-keys", "-t", session_name, "Escape")
        live_tail = await _wait_for_tmux_screen(
            session_name,
            lambda screen: (
                "stream while reading history" in screen
                and REPLY in screen
                and "▸ Think · 1 line" in screen
                and "I am checking the request before answering." not in screen.rsplit("stream while reading history", 1)[-1]
                and "Jump to bottom" not in screen
            ),
            description="return to the settled collapsed live tail",
        )
        (captures / "returned-tail.txt").write_text(live_tail, encoding="utf-8")
    finally:
        try:
            await _stop_tmux_tui(session_name)
        finally:
            try:
                _tmux("kill-session", "-t", session_name)
            except AssertionError:
                pass


@pytest.mark.parametrize("base_url", ["core", "existing_state"], indirect=True)
async def test_two_real_cli_tuis_keep_sessions_isolated_and_resume_from_disk(
    real_client: XBotClient,
    base_url: str,
    tmp_path: Path,
) -> None:
    """Two installed TUI processes share one server without sharing a session."""
    if shutil.which("tmux") is None:
        pytest.skip("tmux is required for the real TTY interaction smoke")

    session_a = "pty-concurrent-a"
    session_b = "pty-concurrent-b"
    await real_client.open_session(
        session_id=session_a, thread_id=THREAD_ID, mode="new"
    )
    await real_client.open_session(
        session_id=session_b, thread_id=THREAD_ID, mode="new"
    )

    repo_root = Path(__file__).resolve().parents[3]
    xbot = Path(sys.executable).with_name("xbot")
    tmux_a = f"xbot-a-{uuid.uuid4().hex[:10]}"
    tmux_b = f"xbot-b-{uuid.uuid4().hex[:10]}"
    tmux_resumed = f"xbot-resume-{uuid.uuid4().hex[:10]}"
    live_tmux = {tmux_a, tmux_b}
    captures = tmp_path / "multi-pty-captures"
    captures.mkdir()

    def command(session_id: str) -> str:
        return shlex.join([
            str(xbot),
            "tui",
            "--server",
            base_url,
            "--session",
            session_id,
            "--thread",
            THREAD_ID,
            "--workspace",
            str(tmp_path / "workspace"),
            "--no-plugins",
        ])

    def launch(tmux_name: str, session_id: str) -> None:
        _tmux(
            "new-session",
            "-d",
            "-s",
            tmux_name,
            "-x",
            "120",
            "-y",
            "36",
            "-c",
            str(repo_root),
            command(session_id),
        )
        _resize_tmux_window(tmux_name, 120, 36)

    try:
        launch(tmux_a, session_a)
        launch(tmux_b, session_b)
        for name, session_id in ((tmux_a, session_a), (tmux_b, session_b)):
            screen = await _wait_for_tmux_screen(
                name,
                lambda value, session_id=session_id: (
                    pty_connected(value)
                ),
                description=f"{session_id} to attach to the shared server",
            )
            (captures / f"{session_id}-ready.txt").write_text(
                screen, encoding="utf-8"
            )

        _tmux("send-keys", "-t", tmux_a, "-l", "alpha first turn")
        _tmux("send-keys", "-t", tmux_a, "Enter")
        alpha = await _wait_for_tmux_screen(
            tmux_a,
            lambda screen: (
                "alpha first turn" in screen
                and REPLY in screen
                and "Think" in screen
            ),
            description="session A's first completed turn",
        )
        (captures / "session-a-turn-1.txt").write_text(alpha, encoding="utf-8")

        _tmux("send-keys", "-t", tmux_a, "C-o")
        expanded = await _wait_for_tmux_screen(
            tmux_a,
            lambda screen: "▾" in screen,
            description="the real reasoning block to expand",
        )
        (captures / "session-a-expanded.txt").write_text(
            expanded, encoding="utf-8"
        )
        _tmux("send-keys", "-t", tmux_a, "C-o")

        _tmux("send-keys", "-t", tmux_b, "-l", "beta independent turn")
        _tmux("send-keys", "-t", tmux_b, "Enter")
        beta = await _wait_for_tmux_screen(
            tmux_b,
            lambda screen: (
                "beta independent turn" in screen
                and REPLY in screen
            ),
            description="session B's independent turn",
        )
        (captures / "session-b-turn-1.txt").write_text(beta, encoding="utf-8")
        assert "beta independent turn" not in _capture_tmux_screen(tmux_a)
        assert "alpha first turn" not in beta

        await _stop_tmux_tui(tmux_a)
        live_tmux.discard(tmux_a)
        await real_client.close_session(session_a)
        listed = {item.session_id: item for item in (await real_client.list_sessions()).sessions}
        assert listed[session_a].status == "inactive"
        assert listed[session_b].status == "active"

        launch(tmux_resumed, session_a)
        live_tmux.add(tmux_resumed)
        resumed = await _wait_for_tmux_screen(
            tmux_resumed,
            lambda screen: (
                "alpha first turn" in screen
                and REPLY in screen
                and pty_connected(screen)
            ),
            description="a new TUI process to hydrate session A from disk",
        )
        (captures / "session-a-resumed.txt").write_text(
            resumed, encoding="utf-8"
        )

        _tmux("send-keys", "-t", tmux_resumed, "-l", "alpha after resume")
        _tmux("send-keys", "-t", tmux_resumed, "Enter")
        resumed_turn = await _wait_for_tmux_screen(
            tmux_resumed,
            lambda screen: (
                "alpha after resume" in screen
                and screen.count(REPLY) == 2
            ),
            description="continued conversation after disk resume",
        )
        (captures / "session-a-turn-2.txt").write_text(
            resumed_turn, encoding="utf-8"
        )
        assert resumed_turn.count("alpha after resume") == 1
        assert "sending…" not in resumed_turn
        beta_still_live = _capture_tmux_screen(tmux_b)
        (captures / "session-b-still-live.txt").write_text(
            beta_still_live, encoding="utf-8"
        )
        assert "beta independent turn" in beta_still_live
        assert "alpha after resume" not in beta_still_live

        history_a = await real_client.list_messages(session_a, THREAD_ID, limit=100)
        history_b = await real_client.list_messages(session_b, THREAD_ID, limit=100)
        assert [
            item.content for item in history_a.items if isinstance(item, HumanInputRecord)
        ] == ["alpha first turn", "alpha after resume"]
        assert [
            item.content for item in history_b.items if isinstance(item, HumanInputRecord)
        ] == ["beta independent turn"]
        assert sum(isinstance(item, AssistantRecord) for item in history_a.items) == 2
        assert sum(isinstance(item, AssistantRecord) for item in history_b.items) == 1

        await _stop_tmux_tui(tmux_resumed)
        live_tmux.discard(tmux_resumed)
        await _stop_tmux_tui(tmux_b)
        live_tmux.discard(tmux_b)
    finally:
        for name in live_tmux:
            try:
                _tmux("kill-session", "-t", name)
            except AssertionError:
                pass


@pytest.mark.parametrize("base_url", ["core"], indirect=True)
async def test_exiting_real_tui_before_input_does_not_persist_empty_session(
    real_client: XBotClient,
    tmp_path: Path,
) -> None:
    session_root = RuntimePaths.from_data_dir(tmp_path / "data").session(
        SESSION_ID
    ).root
    app = tui(real_client)

    async with app.run_test(size=(100, 24)) as pilot:
        await wait_for(pilot, lambda: connected_and_idle(app), description="Ready")
        assert not session_root.exists()
        await pilot.press("ctrl+c")

    assert not session_root.exists()
    listed = await real_client.list_sessions()
    assert SESSION_ID not in {summary.session_id for summary in listed.sessions}


async def test_the_real_client_connects_and_reports_ready(real_client: XBotClient) -> None:
    app = tui(real_client)
    async with app.run_test(size=(100, 24)) as pilot:
        await wait_for(pilot, lambda: connected_and_idle(app), description="Ready")
        assert app.controller is not None
        assert app.controller.state.session_id == SESSION_ID
        assert app.controller.state.thread_id == THREAD_ID


async def test_the_real_thread_read_is_the_authority_on_the_turn(
    real_client: XBotClient,
) -> None:
    app = tui(real_client)
    async with app.run_test(size=(100, 24)) as pilot:
        await wait_for(pilot, lambda: connected_and_idle(app), description="Ready")
        # The watchdog already read the thread; a second read must agree.
        assert app.controller is not None
        assert await app.controller.transport.watchdog_once() is True


# --- a real turn ----------------------------------------------------------


async def test_a_real_turn_arrives_on_screen(real_client: XBotClient) -> None:
    app = tui(real_client)
    async with app.run_test(size=(100, 24)) as pilot:
        await wait_for(pilot, lambda: connected_and_idle(app), description="Ready")
        composer = app.query_one("#composer", Composer)
        composer.load_text("say hello")
        await pilot.press("enter")
        await wait_for(
            pilot,
            lambda: REPLY in transcript_text(app),
            description="the model's reply",
        )
        assert "say hello" in transcript_text(app), "the prompt is shown too"
        assert app.controller is not None
        assert app.controller.state.timeline.get("") is None


@pytest.mark.parametrize("base_url", ["goal"], indirect=True)
async def test_real_goal_runs_two_executions_and_completes_on_screen(
    real_client: XBotClient,
    tmp_path: Path,
) -> None:
    app = tui(real_client)
    async with app.run_test(size=(80, 24)) as pilot:
        await wait_for(pilot, lambda: connected_and_idle(app), description="Ready")
        composer = app.query_one("#composer", Composer)
        composer.load_text("/goal verify the release")
        await pilot.press("enter")
        try:
            await wait_for(
                pilot,
                lambda: (
                    "complete · verify the release" in transcript_text(app)
                    and "goal complete · verify the release" in status_text(app)
                    and "Goal verification complete." in transcript_text(app)
                    # The model's closing line is the last thing to arrive; it
                    # doubles as the barrier that keeps this wait from returning
                    # before the second execution is fully rendered.
                    and "Verified through the real TUI flow." in transcript_text(app)
                    and connected_and_idle(app)
                ),
                description="the real goal to finish its second execution",
            )
        except AssertionError:
            status = await real_client.get_thread(SESSION_ID, THREAD_ID)
            pytest.fail(f"goal {status.status_slots!r}, transcript {transcript_text(app)!r}")
        rendered = transcript_text(app)
        assert "Goal set: verify the release" in rendered
        assert "Goal active · verify the release" not in rendered
        assert "Verified through the real TUI flow." in rendered
        assert "Approval Req" not in rendered
        assert "Permission required" not in rendered
        (tmp_path / "goal-complete-80x24.txt").write_text(
            f"{status_text(app)}\n\n{rendered}\n", encoding="utf-8"
        )
        (tmp_path / "goal-complete-80x24.svg").write_text(
            app.export_screenshot(title="Completed goal lifecycle"), encoding="utf-8"
        )

        history = await real_client.list_messages(SESSION_ID, THREAD_ID, limit=50)
        tools = [item.call.name for item in history.items if isinstance(item, ToolRecord)]
        assert tools == ["goal", "goal"]


@pytest.mark.parametrize("base_url", ["partial_retry"], indirect=True)
async def test_recovered_turn_replaces_failed_stream_over_sse(real_client: XBotClient) -> None:
    app = tui(real_client)
    async with app.run_test(size=(80, 24)) as pilot:
        await wait_for(pilot, lambda: connected_and_idle(app), description="Ready")
        app.query_one("#composer", Composer).load_text("recover automatically")
        await pilot.press("enter")
        await wait_for(pilot, lambda: REPLY in transcript_text(app) and connected_and_idle(app),
                       description="replacement response")
        assert "survived the failure" not in transcript_text(app)
        history = await real_client.list_messages(SESSION_ID, THREAD_ID, limit=50)
        assert [item.kind for item in history.items] == ["human_input", "assistant"]
        assert history.items[-1].content == REPLY


@pytest.mark.parametrize("base_url", ["partial_failure"], indirect=True)
async def test_partial_provider_failure_stays_visible_and_the_tui_recovers(
    real_client: XBotClient,
    tmp_path: Path,
) -> None:
    app = tui(real_client)
    async with app.run_test(size=(80, 24)) as pilot:
        await wait_for(pilot, lambda: connected_and_idle(app), description="Ready")
        composer = app.query_one("#composer", Composer)
        composer.load_text("fail after partial output")
        await pilot.press("enter")
        await wait_for(
            pilot,
            lambda: (
                "Partial answer survived the failure." in transcript_text(app)
                and "provider stream broke after partial output" in transcript_text(app)
                and connected_and_idle(app)
            ),
            description="the partial provider failure to settle visibly",
        )
        assert "▸ Think" in transcript_text(app)
        await pilot.press("ctrl+o")
        assert "Reasoning survived the failure." in transcript_text(app)
        (tmp_path / "partial-provider-failure.txt").write_text(
            f"{status_text(app)}\n\n{transcript_text(app)}\n", encoding="utf-8"
        )
        (tmp_path / "partial-provider-failure.svg").write_text(
            app.export_screenshot(title="Partial provider failure"), encoding="utf-8"
        )

        composer.load_text("continue after provider failure")
        await pilot.press("enter")
        await wait_for(
            pilot,
            lambda: REPLY in transcript_text(app) and connected_and_idle(app),
            description="a successful follow-up after provider failure",
        )
        assert "Partial answer survived the failure." in transcript_text(app)


@pytest.mark.parametrize("base_url", ["thinking_stream"], indirect=True)
async def test_partial_stream_survives_interrupt_and_follow_up(
    real_client: XBotClient,
    tmp_path: Path,
) -> None:
    app = tui(real_client)
    async with app.run_test(size=(80, 24)) as pilot:
        await wait_for(pilot, lambda: connected_and_idle(app), description="Ready")
        composer = app.query_one("#composer", Composer)
        composer.load_text("/detail on")
        await pilot.press("enter")
        composer.load_text("interrupt this stream")
        await pilot.press("enter")
        await wait_for(
            pilot,
            lambda: "First, I am checking" in transcript_text(app),
            description="the first streamed reasoning delta",
        )
        await pilot.press("escape")
        await wait_for(
            pilot,
            lambda: (
                "Turn interrupted" in transcript_text(app)
                and connected_and_idle(app)
            ),
            description="the interrupt terminal state",
        )
        if "▸ Think" in transcript_text(app):
            await pilot.press("ctrl+o")
        assert "First, I am checking" in transcript_text(app)
        (tmp_path / "partial-stream-interrupted.txt").write_text(
            f"{status_text(app)}\n\n{transcript_text(app)}\n", encoding="utf-8"
        )
        (tmp_path / "partial-stream-interrupted.svg").write_text(
            app.export_screenshot(title="Partial stream interrupted"), encoding="utf-8"
        )

        composer.load_text("continue after interrupt")
        await pilot.press("enter")
        await wait_for(
            pilot,
            lambda: REPLY in transcript_text(app) and connected_and_idle(app),
            description="a successful follow-up after interrupt",
        )
        assert "First, I am checking" in transcript_text(app)


@pytest.mark.parametrize("base_url", ["tool_failure"], indirect=True)
async def test_failed_tool_output_remains_visible_and_follow_up_works(
    real_client: XBotClient,
    tmp_path: Path,
) -> None:
    app = tui(real_client)
    async with app.run_test(size=(80, 24)) as pilot:
        await wait_for(pilot, lambda: connected_and_idle(app), description="Ready")
        composer = app.query_one("#composer", Composer)
        composer.load_text("run a failing tool")
        await pilot.press("enter")
        await wait_for(
            pilot,
            lambda: (
                "Recovered after the failed tool." in transcript_text(app)
                and connected_and_idle(app)
            ),
            description="the failed tool and recovered assistant reply",
        )
        assert "Error" in transcript_text(app), transcript_text(app)
        await pilot.press("ctrl+o")
        await wait_for(
            pilot,
            lambda: "partial-tool-output" in transcript_text(app),
            description="the failed tool output disclosure to expand",
        )
        (tmp_path / "failed-tool-output.txt").write_text(
            f"{status_text(app)}\n\n{transcript_text(app)}\n", encoding="utf-8"
        )
        (tmp_path / "failed-tool-output.svg").write_text(
            app.export_screenshot(title="Failed tool output"), encoding="utf-8"
        )

        history = await real_client.list_messages(SESSION_ID, THREAD_ID, limit=20)
        tool = next(item for item in history.items if isinstance(item, ToolRecord))
        assert tool.outcome.kind == "failed"
        assert "exit code 7" in tool.outcome.error.message
        assert any(part.text == "partial-tool-output" for part in tool.outcome.output.parts)
        assert not tool.outcome.output.artifacts

        composer.load_text("continue after tool failure")
        await pilot.press("enter")
        await wait_for(
            pilot,
            lambda: REPLY in transcript_text(app) and connected_and_idle(app),
            description="a successful follow-up after tool failure",
        )


@pytest.mark.parametrize("base_url", ["caption"], indirect=True)
async def test_caption_updates_the_real_tui_session(real_client: XBotClient) -> None:
    title = "plan a trip to Kyoto"
    app = tui(real_client)
    async with app.run_test(size=(100, 24)) as pilot:
        await wait_for(pilot, lambda: connected_and_idle(app), description="Ready")
        app.query_one("#composer", Composer).load_text(title)
        await pilot.press("enter")
        await wait_for(
            pilot,
            lambda: REPLY in transcript_text(app) and connected_and_idle(app),
            description="the model reply after captioning",
        )
        assert REPLY in transcript_text(app), (
            f"status={status_text(app)!r} transcript={transcript_text(app)!r}"
        )
        assert app.controller is not None
        assert await app.controller.transport.watchdog_once() is True
        await pilot.pause()

        assert app.controller.state.title == title

        # Switching away and back must adopt the persisted thread title.
        await real_client.open_session(
            session_id="other-caption-e2e", thread_id=THREAD_ID, mode="new"
        )
        app.query_one("#composer", Composer).load_text("/session other-caption-e2e")
        await pilot.press("enter")
        await wait_for(
            pilot,
            lambda: app.controller is not None
            and app.controller.state.session_id == "other-caption-e2e",
            description="switch away from the captioned session",
        )
        assert app.controller is not None
        assert app.controller.state.title == "other-caption-e2e"

        app.query_one("#composer", Composer).load_text(f"/session {SESSION_ID}")
        await pilot.press("enter")
        await wait_for(
            pilot,
            lambda: app.controller is not None
            and app.controller.state.session_id == SESSION_ID
            and app.controller.state.title == title,
            description="restore the persisted caption after switching back",
        )

    await real_client.close_session(SESSION_ID)
    stored = await real_client.get_session(SESSION_ID)
    assert stored.title == title
    resumed = await real_client.open_session(
        session_id=SESSION_ID,
        thread_id=THREAD_ID,
        mode="resume",
    )
    assert resumed.data.metadata.title == title


@pytest.mark.parametrize("base_url", ["caption_transient"], indirect=True)
async def test_transient_caption_failure_recovers_in_the_first_turn(real_client):
    app = tui(real_client)
    async with app.run_test(size=(80, 24)) as pilot:
        await wait_for(pilot, lambda: connected_and_idle(app), description="Ready")
        app.query_one(Composer).load_text("first question")
        await pilot.press("enter")
        await wait_for(
            pilot, lambda: REPLY in transcript_text(app) and connected_and_idle(app),
            description="answer after retrying the caption",
        )
        assert (await real_client.get_session(SESSION_ID)).title == CAPTION


@pytest.mark.parametrize("base_url", ["caption_retry"], indirect=True)
async def test_caption_retries_after_a_real_first_turn_provider_failure(
    real_client: XBotClient,
) -> None:
    app = tui(real_client)
    async with app.run_test(size=(100, 24)) as pilot:
        await wait_for(pilot, lambda: connected_and_idle(app), description="Ready")
        composer = app.query_one("#composer", Composer)
        composer.load_text("first question")
        await pilot.press("enter")
        await wait_for(
            pilot,
            lambda: REPLY in transcript_text(app) and connected_and_idle(app),
            description="first answer despite caption provider failure",
        )
        assert app.controller is not None
        assert app.controller.state.title == SESSION_ID

        composer.load_text("follow-up question")
        await pilot.press("enter")
        await wait_for(
            pilot,
            lambda: transcript_text(app).count(REPLY) == 2,
            description="follow-up answer after caption retry",
        )
        assert await app.controller.transport.watchdog_once() is True
        await pilot.pause()
        assert app.controller.state.title == CAPTION

    await real_client.close_session(SESSION_ID)
    stored = await real_client.get_session(SESSION_ID)
    assert stored.title == CAPTION
    resumed = await real_client.open_session(
        session_id=SESSION_ID,
        thread_id=THREAD_ID,
        mode="resume",
    )
    assert resumed.data.metadata.title == CAPTION


@pytest.mark.parametrize("base_url", ["permission"], indirect=True)
async def test_real_permission_request_can_be_approved_from_the_tui(
    real_client: XBotClient,
    tmp_path: Path,
) -> None:
    app = tui(real_client)
    async with app.run_test(size=(100, 24)) as pilot:
        await wait_for(pilot, lambda: connected_and_idle(app), description="Ready")
        composer = app.query_one("#composer", Composer)
        composer.load_text("write a file after asking permission")
        await pilot.press("enter")
        await wait_for(
            pilot,
            lambda: bool(app.controller and app.controller.state.pending_interactions),
            description="the edit permission request",
        )
        assert app.controller is not None
        request = next(iter(app.controller.state.pending_interactions.values()))
        assert isinstance(request, PermissionRequest)
        assert "Permission required · edit" not in transcript_text(app)
        from XBotv2.tui.impl.view.selection import SelectionPanel

        await wait_for(
            pilot,
            lambda: bool(app.query(SelectionPanel)),
            description="the permission chooser",
        )
        chooser = app.query_one(SelectionPanel)
        assert chooser.rendered_rows == (
            "▸ Allow once",
            "  Allow for this session",
            "  Deny",
        )
        await pilot.press("enter")
        await wait_for(
            pilot,
            lambda: REPLY in transcript_text(app),
            description="the model reply after permission approval",
        )
        assert not app.controller.state.pending_interactions
        assert (tmp_path / "workspace" / "approval.txt").read_text(
            encoding="utf-8"
        ) == "approved by the user"
        assert app.screen.focused is composer.input


@pytest.mark.parametrize("base_url", ["permission_review_unavailable"], indirect=True)
async def test_real_review_failure_denies_and_displays_the_reason(real_client, tmp_path):
    from XBotv2.tui.impl.view.selection import SelectionPanel

    app = tui(real_client)
    async with app.run_test(size=(68, 20)) as pilot:
        await wait_for(pilot, lambda: connected_and_idle(app), description="Ready")
        app.query_one("#composer", Composer).load_text("Write the sample once I approve it.")
        await pilot.press("enter")
        await wait_for(pilot, lambda: REPLY in transcript_text(app), description="reply after automatic denial")
        assert "Auto-review · edit · Denied" in transcript_text(app)
        assert "Review provider returned HTTP 503." in transcript_text(app)
        assert not app.query(SelectionPanel)
        assert not (tmp_path / "workspace" / "approval.txt").exists()


@pytest.mark.parametrize("base_url", ["permission_review_takeover"], indirect=True)
@pytest.mark.parametrize("reattach_before_escape", [False, True])
async def test_real_escape_takes_over_review_and_keeps_the_turn_running(
    real_client, tmp_path, reattach_before_escape,
):
    from XBotv2.tui.impl.view.selection import SelectionPanel

    app = tui(real_client)
    target = tmp_path / "workspace" / "approval.txt"
    reason = "Automatic review was interrupted for manual approval."
    async with app.run_test(size=(68, 20)) as pilot:
        await wait_for(pilot, lambda: connected_and_idle(app), description="Ready")
        app.query_one("#composer", Composer).load_text("Write the sample once I approve it.")
        await pilot.press("enter")
        await wait_for(pilot, lambda: "Esc for manual approval" in transcript_text(app), description="running review")
        assert app.controller is not None and app.controller.state.reviewing_permission is not None
        request_id = app.controller.state.reviewing_permission.interaction_id
        if not reattach_before_escape:
            await pilot.press("escape")
            await wait_for(pilot, lambda: bool(app.query(SelectionPanel)), description="manual approval")
            assert reason in app.query_one(SelectionPanel).description_text
            assert not target.exists()

    resumed = tui(real_client, mode="resume")
    async with resumed.run_test(size=(68, 20)) as pilot:
        if reattach_before_escape:
            await wait_for(
                pilot, lambda: bool(resumed.controller and resumed.controller.state.thread),
                description="reattached thread",
            )
            assert resumed.controller.state.reviewing_permission is None
            await pilot.press("escape")
        await wait_for(pilot, lambda: bool(resumed.query(SelectionPanel)), description="pending approval after reconnect")
        chooser = resumed.query_one(SelectionPanel)
        assert reason in chooser.description_text
        assert all(row.tooltip is None for row in chooser.query(".selection-row"))
        assert set(resumed.controller.state.pending_interactions) == {request_id}
        assert not await real_client.take_over_permission_review(SESSION_ID, THREAD_ID, request_id=request_id)
        await pilot.press("enter")
        await wait_for(pilot, lambda: REPLY in transcript_text(resumed), description="reply after manual approval")
        assert target.read_text(encoding="utf-8") == "approved by the user"


@pytest.mark.parametrize("base_url", ["permission_deny"], indirect=True)
async def test_real_permission_request_can_be_denied_from_the_tui(
    real_client: XBotClient,
    tmp_path: Path,
) -> None:
    app = tui(real_client)
    async with app.run_test(size=(100, 24)) as pilot:
        await wait_for(pilot, lambda: connected_and_idle(app), description="Ready")
        composer = app.query_one("#composer", Composer)
        composer.load_text("write only if the user approves")
        await pilot.press("enter")
        await wait_for(
            pilot,
            lambda: bool(app.controller and app.controller.state.pending_interactions),
            description="the edit permission request",
        )
        assert app.controller is not None
        request = next(iter(app.controller.state.pending_interactions.values()))
        assert isinstance(request, PermissionRequest)
        assert "Permission required · edit" not in transcript_text(app)
        from XBotv2.tui.impl.view.selection import SelectionPanel

        await wait_for(
            pilot,
            lambda: bool(app.query(SelectionPanel)),
            description="the permission chooser",
        )
        await pilot.press("down", "down", "enter")
        await wait_for(
            pilot,
            lambda: REPLY in transcript_text(app),
            description="the model reply after permission denial",
        )
        assert not app.controller.state.pending_interactions
        assert "→ denied" in transcript_text(app)
        assert not (tmp_path / "workspace" / "denied.txt").exists()
        assert app.screen.focused is composer.input


@pytest.mark.parametrize("base_url", ["interaction"], indirect=True)
@pytest.mark.parametrize(
    ("answer", "custom"),
    [("Thursday", False), ("After 22:00", True), ("", True), (None, False), (None, True)],
    ids=["suggestion", "custom", "empty", "skip", "skip-custom"],
)
async def test_real_user_input_request_can_be_answered_from_the_tui(
    real_client: XBotClient, answer: str | None, custom: bool,
) -> None:
    from textual.widgets import Input
    from XBotv2.tui.impl.view.interaction import InteractionInputPanel

    app = tui(real_client)
    async with app.run_test(size=(120, 40)) as pilot:
        await wait_for(pilot, lambda: connected_and_idle(app), description="Ready")
        composer = app.query_one("#composer", Composer)
        composer.load_text("ask me where to deploy")
        await pilot.press("enter")
        await wait_for(
            pilot,
            lambda: bool(app.controller and app.controller.state.pending_interactions),
            description="the permission request for ask_user",
        )
        assert app.controller is not None
        permission = next(iter(app.controller.state.pending_interactions.values()))
        assert isinstance(permission, PermissionRequest)
        assert "Permission required · ask_user" not in transcript_text(app)
        from XBotv2.tui.impl.view.selection import SelectionPanel

        await wait_for(
            pilot,
            lambda: bool(app.query(SelectionPanel)),
            description="the permission chooser for ask_user",
        )
        assert any(child.has_class("user") for child in app.view.transcript.container.children), "prompt before resize"
        await pilot.resize_terminal(80, 24)
        assert any(child.has_class("user") for child in app.view.transcript.container.children), "prompt after resize"
        await pilot.resize_terminal(120, 40)
        await pilot.press("ctrl+o", "ctrl+o")
        assert any(child.has_class("user") for child in app.view.transcript.container.children), "prompt after disclosure"
        await pilot.press("enter")
        await wait_for(
            pilot,
            lambda: any(
                isinstance(request, UserInputRequest)
                for request in app.controller.state.pending_interactions.values()
            ),
            description="the user-input question after approval",
        )
        assert "? Question" not in transcript_text(app)
        await wait_for(
            pilot,
            lambda: any(panel.title_text == "Question" for panel in app.query(SelectionPanel)),
            description="the user-input option chooser",
        )
        assert "Which deployment window?" in app.query_one(SelectionPanel).description_text
        assert any(child.has_class("user") for child in app.view.transcript.container.children), "prompt before question resize"
        session_id, thread_id = app.controller.state.session_id, app.controller.state.thread_id
        before = await real_client.open_session(session_id=session_id, thread_id=thread_id, mode="resume")
        await pilot.resize_terminal(80, 24)
        await pilot.resize_terminal(120, 40)
        if custom:
            await pilot.press("up", "enter")
            await wait_for(
                pilot, lambda: bool(app.query(InteractionInputPanel)),
                description="the custom answer editor",
            )
            editor = app.query_one("#interaction-input", Input)
            assert app.screen.focused is editor
            if answer is not None:
                editor.value = answer
        elif answer is not None:
            await pilot.press("down")
        await pilot.press("escape" if answer is None else "enter")
        await wait_for(
            pilot,
            lambda: REPLY in transcript_text(app),
            description="the model reply after receiving the answer",
        )
        assert not app.controller.state.pending_interactions
        assert app.screen.focused is composer.input
        assert not (await real_client.list_pending_interactions(session_id)).items
        async with asyncio.timeout(5), aclosing(real_client.stream_events(
            session_id, thread_id, after=before.data.event_cursor,
        )) as stream:
            async for event in stream:
                if event.kind == "user_input_recorded":
                    resolution = event.payload["resolution"]
                    if answer is None:
                        assert resolution["kind"] == "cancelled"
                    else:
                        assert resolution == {"kind": "answered", "answer": answer}
                    break
        await pilot.pause()
        scroll = app.query_one("#transcript", TranscriptScroll)
        prompts = list(app.query("EntryWidget.user"))
        assert prompts, "DOM: " + repr([
            (type(child).__name__, child.name, child.classes) for child in scroll.children
        ]) + "\nwindow: " + repr(app.view.transcript.window(app.controller.state))
        prompt = prompts[0]
        assert scroll.scroll_y == 0
        assert prompt.region.y >= scroll.region.y, (
            scroll.scroll_y, scroll.max_scroll_y, prompt.region, scroll.region,
            [(type(child).__name__, child.region) for child in scroll.children],
        )


async def test_real_reasoning_and_usage_reach_the_tui(real_client: XBotClient) -> None:
    app = tui(real_client)
    async with app.run_test(size=(120, 24)) as pilot:
        await wait_for(pilot, lambda: connected_and_idle(app), description="Ready")
        app.query_one("#composer", Composer).load_text("show reasoning and usage")
        await pilot.press("enter")
        await wait_for(
            pilot,
            lambda: REPLY in transcript_text(app),
            description="the completed answer",
        )

        assert "▸ Think" in transcript_text(app)
        await pilot.press("ctrl+o")
        transcript = transcript_text(app)
        assert "I am checking the request before answering." in transcript
        assert "Think" in transcript
        status = status_text(app)
        assert app.controller is not None
        counters = app.controller.state.usage.total_counters
        assert (counters.input, counters.output, counters.cache_read) == (120, 35, 30)
        assert "ctx ~" in status


@pytest.mark.parametrize("base_url", ["compact"], indirect=True)
async def test_real_tui_compact_command_renders_event_and_persists_summary_trajectory(
    real_client: XBotClient, base_url: str,
) -> None:
    """The TUI command, event stream, transcript and durable history agree."""
    client = XBotClient(base_url)
    app = tui(client)
    async with client, app.run_test(size=(120, 30)) as pilot:
        await wait_for(pilot, lambda: connected_and_idle(app), description="Ready")
        await wait_for(
            pilot,
            lambda: app.commands.get("compact") is not None,
            description="the server-owned compact command in the TUI catalogue",
        )

        composer = app.query_one("#composer", Composer)
        for index in range(5):
            composer.load_text(f"question {index}")
            await pilot.press("enter")
            try:
                await wait_for(
                    pilot,
                    lambda index=index: f"answer {index}" in transcript_text(app)
                    and connected_and_idle(app),
                    description=f"turn {index} to finish",
                )
            except AssertionError as exc:
                raise AssertionError(
                    f"{exc}; status={status_text(app)!r}; "
                    f"transcript={transcript_text(app)!r}"
                ) from exc

        assert app.view is not None
        entry_id = app.view.transcript.mounted_ids[0]
        original_entry = app.view.transcript.widget_for(entry_id)
        # Apply the short ordinary request deadline only for the command check.
        # Building a session can take longer on a busy runner.
        client._http.timeout = 0.25
        composer.load_text("/compact")
        await pilot.press("enter")
        await wait_for(
            pilot,
            lambda: app.controller is not None
            and app.controller.state.facts.compaction
            and "Compacting" in status_text(app)
            and "Compacting" not in composer.hint_text,
            description="a single compaction indicator in the status line",
        )
        assert app.controller is not None
        assert not composer_can_submit(app.controller.composer_model(), text="another turn")
        await pilot.press("x")
        assert composer.text == "x"
        await wait_for(
            pilot,
            lambda: "▸ Compacted" in transcript_text(app),
            description="a folded compaction summary",
        )
        assert "summary of the earlier discussion" not in transcript_text(app)
        await pilot.press("ctrl+o")
        await wait_for(
            pilot,
            lambda: "summary of the earlier discussion" in transcript_text(app),
            description="the live compaction event and summary in the transcript",
        )
        assert app.view.transcript.widget_for(entry_id) is original_entry
        assert not app.controller.state.facts.compaction
        assert "/compact failed" not in transcript_text(app)

        sessions = await real_client.list_sessions()
        assert len(sessions.sessions) == 1
        session_id = sessions.sessions[0].session_id
        trajectory = await real_client.list_trajectory(
            session_id, THREAD_ID, limit=100
        )
        replacements = [
            entry
            for entry in trajectory.page.items
            if isinstance(entry, SurfaceReplaced)
        ]
        summaries = [
            item
            for replacement in replacements
            for item in replacement.replacements
            if isinstance(item, CompactionSummaryMessage)
        ]
        assert len(summaries) == 1
        assert "summary of the earlier discussion" in summaries[0].summary


@pytest.mark.parametrize("base_url", ["compact"], indirect=True)
async def test_real_cli_compaction_survives_process_resume_and_continues(
    real_client: XBotClient,
    base_url: str,
    tmp_path: Path,
) -> None:
    """One terminal performs compaction; a new process resumes and continues."""
    if shutil.which("tmux") is None:
        pytest.skip("tmux is required for the real TTY interaction smoke")

    repo_root = Path(__file__).resolve().parents[3]
    xbot = Path(sys.executable).with_name("xbot")
    first = f"xbot-compact-{uuid.uuid4().hex[:10]}"
    resumed_name = f"xbot-compact-resume-{uuid.uuid4().hex[:10]}"
    live = {first}
    captures = tmp_path / "compact-resume-pty-captures"
    captures.mkdir()

    def command(session_id: str | None = None) -> str:
        values = [str(xbot), "tui", "--server", base_url, "--no-plugins", "--data-dir", str(tmp_path / "client")]
        if session_id is not None:
            values.extend(("--session", session_id, "--thread", THREAD_ID))
        return shlex.join(values)

    def launch(name: str, session_id: str | None = None) -> None:
        _tmux(
            "new-session", "-d", "-s", name, "-x", "120", "-y", "36",
            "-c", str(repo_root), command(session_id),
        )
        _resize_tmux_window(name, 120, 36)

    try:
        launch(first)
        await _wait_for_tmux_screen(
            first, lambda screen: pty_connected(screen),
            description="the compact TUI to attach",
        )
        for index in range(5):
            _tmux("send-keys", "-t", first, "-l", f"question {index}")
            _tmux("send-keys", "-t", first, "Enter")
            await _wait_for_tmux_screen(
                first,
                lambda screen, index=index: (
                    "Worked for" in screen.partition(f"answer {index}")[2]
                ),
                description=f"turn {index + 1} before compaction",
            )

        _tmux("send-keys", "-t", first, "-l", "/compact")
        _tmux("send-keys", "-t", first, "Enter")
        compacted = await _wait_for_tmux_screen(
            first,
            lambda screen: (
                "▸ Compacted" in screen
                and "summary of the earlier discussion" not in screen
            ),
            description="the compacted transcript in the first TUI process",
        )
        assert "ctx ~" in compacted and "malformed payload" not in compacted
        (captures / "compacted.txt").write_text(compacted, encoding="utf-8")

        sessions = await real_client.list_sessions()
        session_id = sessions.sessions[0].session_id
        await _stop_tmux_tui(first)
        live.discard(first)
        await real_client.close_session(session_id)

        launch(resumed_name, session_id)
        live.add(resumed_name)
        resumed = await _wait_for_tmux_screen(
            resumed_name,
            lambda screen: (
                "question 4" in screen
                and "▸ Compacted" in screen
                and "summary of the earlier discussion" not in screen
                and pty_connected(screen)
            ),
            description="the preserved transcript and compaction summary after resume",
        )
        assert resumed.count("Compacted") == 1
        assert "ctx 100% left" not in resumed
        _tmux("send-keys", "-t", resumed_name, "Up")
        await _wait_for_tmux_screen(
            resumed_name, lambda screen: "/compact" in screen,
            description="the last slash command after restart",
        )
        _tmux("send-keys", "-t", resumed_name, "Up")
        await _wait_for_tmux_screen(
            resumed_name, lambda screen: screen.count("question 4") == 2,
            description="the previous user input in the composer after restart",
        )
        _tmux("send-keys", "-t", resumed_name, "Down", "Down")
        _tmux("send-keys", "-t", resumed_name, "C-o")
        await _wait_for_tmux_screen(
            resumed_name, lambda screen: "summary of the earlier discussion" in screen,
            description="the saved summary after expanding the block",
        )
        (captures / "resumed.txt").write_text(resumed, encoding="utf-8")

        _tmux("send-keys", "-t", resumed_name, "-l", "continue after compact")
        _tmux("send-keys", "-t", resumed_name, "Enter")
        continued = await _wait_for_tmux_screen(
            resumed_name,
            lambda screen: (
                "answer after compact resume" in screen
            ),
            description="a completed turn after compact process resume",
        )
        (captures / "continued.txt").write_text(continued, encoding="utf-8")

        history = await real_client.list_messages(session_id, THREAD_ID, limit=100)
        assert any(
            isinstance(item, HumanInputRecord)
            and item.content == "continue after compact"
            for item in history.items
        )
        assert any(
            isinstance(item, AssistantRecord)
            and item.content == "answer after compact resume"
            for item in history.items
        )
        trajectory = await real_client.list_trajectory(session_id, THREAD_ID, limit=100)
        assert any(isinstance(item, SurfaceReplaced) for item in trajectory.page.items)

        await _stop_tmux_tui(resumed_name)
        live.discard(resumed_name)
    finally:
        for name in live:
            try:
                _tmux("kill-session", "-t", name)
            except AssertionError:
                pass


async def test_a_real_turn_ends_ready_and_shows_no_pending_marker(
    real_client: XBotClient,
) -> None:
    app = tui(real_client)
    async with app.run_test(size=(100, 24)) as pilot:
        await wait_for(pilot, lambda: connected_and_idle(app), description="Ready")
        composer = app.query_one("#composer", Composer)
        composer.load_text("say hello")
        await pilot.press("enter")
        await wait_for(pilot, lambda: REPLY in transcript_text(app), description="reply")
        await wait_for(
            pilot,
            lambda: connected_and_idle(app),
            description="the turn to finish",
        )
        assert connected_and_idle(app), (
            f"status={status_text(app)!r} transcript={transcript_text(app)!r}"
        )
        assert app.controller is not None
        assert "sending" not in transcript_text(app), (
            transcript_text(app)
            + "\nSTATE="
            + repr([(e.id, e.kind.value, getattr(e, "content", "")) for e in app.controller.state.timeline])
        )


async def test_the_real_transcript_is_ordered(real_client: XBotClient) -> None:
    """Prompt, then reply -- and the reply is not written into the prompt."""
    app = tui(real_client)
    async with app.run_test(size=(100, 24)) as pilot:
        await wait_for(pilot, lambda: connected_and_idle(app), description="Ready")
        composer = app.query_one("#composer", Composer)
        composer.load_text("first question")
        await pilot.press("enter")
        await wait_for(pilot, lambda: REPLY in transcript_text(app), description="reply")
        rendered = transcript_text(app)
        assert rendered.index("first question") < rendered.index(REPLY)
        assert app.controller is not None
        assert [
            getattr(entry, "content", "")
            for entry in app.controller.state.timeline
            if getattr(entry, "content", "")
        ] == ["first question", REPLY]


async def test_the_real_sequence_has_no_gaps(real_client: XBotClient) -> None:
    """A real stream must arrive complete: no gap notice, no rejected frame."""
    from XBotv2.tui.impl.timeline import ErrorEntry, NoticeEntry

    app = tui(real_client)
    async with app.run_test(size=(100, 24)) as pilot:
        await wait_for(pilot, lambda: connected_and_idle(app), description="Ready")
        assert app.controller is not None
        composer = app.query_one("#composer", Composer)
        composer.load_text("say hello")
        await pilot.press("enter")
        await wait_for(pilot, lambda: REPLY in transcript_text(app), description="reply")
        await wait_for(
            pilot,
            lambda: connected_and_idle(app),
            description="the turn to finish",
        )
        timeline = app.controller.state.timeline
        assert not [e for e in timeline if isinstance(e, ErrorEntry)]
        assert not [
            e for e in timeline
            if isinstance(e, NoticeEntry) and e.notice_kind == "stream_gap"
        ]


async def test_public_sse_reports_a_naturally_expired_cursor(
    real_client: XBotClient,
) -> None:
    """Prove the recovery trigger without reaching into the server runtime."""
    session_id = "tui-natural-cursor-expiry"
    opened = await real_client.open_session(
        session_id=session_id, thread_id=THREAD_ID, mode="new"
    )
    stale_cursor = opened.data.event_cursor
    cursor = stale_cursor

    # Completed turns are the ordinary public producer of session events. Keep
    # making them until they have naturally moved beyond the server's bounded
    # SSE replay window; no event-stream internals or test-only API are used.
    for index in range(100):
        await real_client.send_message(
            session_id,
            THREAD_ID,
            f"cursor turn {index}",
            request_id=f"cursor-{index}",
        )
        async for frame in real_client.stream_events(
            session_id, THREAD_ID, after=cursor
        ):
            cursor = frame.sequence
            if frame.kind == "turn_ended":
                break
        if cursor - stale_cursor > 512:
            break
    assert cursor - stale_cursor > 512

    with pytest.raises(XBotClientError) as raised:
        async for _frame in real_client.stream_events(
            session_id, THREAD_ID, after=stale_cursor
        ):
            pass
    assert raised.value.status_code == 409
    assert raised.value.code == "session_event_cursor_expired"
    assert raised.value.retryable is True
    assert int(raised.value.details["oldest_sequence"]) > stale_cursor


async def test_two_real_turns_in_a_row(real_client: XBotClient) -> None:
    """The second turn must not reuse the first turn's entry."""
    app = tui(real_client)
    async with app.run_test(size=(100, 24)) as pilot:
        await wait_for(pilot, lambda: connected_and_idle(app), description="Ready")
        composer = app.query_one("#composer", Composer)
        for index in (1, 2):
            composer.load_text(f"question {index}")
            await pilot.press("enter")
            await wait_for(
                pilot,
                lambda: transcript_text(app).count(REPLY) >= index,
                description=f"reply {index}",
            )
        assert app.controller is not None
        contents = [
            getattr(entry, "content", "")
            for entry in app.controller.state.timeline
            if getattr(entry, "content", "")
        ]
        assert contents == ["question 1", REPLY, "question 2", REPLY]

        composer.load_text("/help status")
        await pilot.press("enter")
        await pilot.pause()
        composer.load_text("unsent draft")
        for key, expected in (
            ("up", "/help status"), ("up", "question 2"),
            ("down", "/help status"), ("down", "unsent draft"),
        ):
            await pilot.press(key)
            await pilot.pause()
            assert composer.text == expected


@pytest.mark.parametrize("base_url", ["resume_history"], indirect=True)
async def test_switching_sessions_swaps_the_transcript_and_keeps_chatting(
    real_client: XBotClient,
) -> None:
    """The capability the deleted transport test covered: resume another session
    mid-run over a real socket and continue the conversation there."""
    from XBotv2.tui.impl.view.selection import SelectionPanel

    app = tui(real_client)
    async with app.run_test(size=(100, 24)) as pilot:
        await wait_for(pilot, lambda: connected_and_idle(app), description="Ready")
        composer = app.query_one("#composer", Composer)

        # A turn in the session the TUI attached to.
        composer.load_text("hello A")
        await pilot.press("enter")
        await wait_for(pilot, lambda: REPLY in transcript_text(app), description="reply A")
        assert "hello A" in transcript_text(app)

        # A second session with its own history, created through the same client.
        opened = await real_client.open_session(
            session_id="other-e2e", thread_id=THREAD_ID, mode="new"
        )
        await real_client.send_message(
            "other-e2e", THREAD_ID, "hello B", request_id="b-1"
        )
        async for frame in real_client.stream_events(
            "other-e2e", THREAD_ID, after=opened.data.event_cursor
        ):
            if frame.kind == "turn_ended":
                break
        stored = await real_client.list_display_messages("other-e2e", THREAD_ID)
        assistant = next(item for item in stored.items if item.kind == "assistant")
        assert assistant.fields["content"].length > len(assistant.fields["content"].preview)
        assert RESUMED_REPLY_END not in assistant.fields["content"].preview

        # Switch from the TUI.
        composer.load_text("/session")
        await pilot.press("enter")
        await wait_for(pilot, lambda: bool(app.query(SelectionPanel)), description="the session chooser")
        await pilot.press(*"other")
        assert app.query_one(SelectionPanel).model.current.value == "other-e2e"
        await pilot.press("enter")
        await wait_for(
            pilot,
            lambda: app.controller.state.session_id == "other-e2e",
            description="the selected session to attach",
        )
        await wait_for(
            pilot,
            lambda: RESUMED_REPLY_END in transcript_text(app),
            description="the other session's full archived answer beyond preview length",
        )
        assert app.controller is not None
        assert app.controller.state.session_id == "other-e2e"
        assert "hello B" in transcript_text(app)
        assert "hello A" not in transcript_text(app), "the transcript was replaced"
        assert "Switched to other-e2e" in transcript_text(app)

        # And keep chatting in the new session.
        composer.load_text("and again")
        await pilot.press("enter")
        await wait_for(
            pilot,
            lambda: transcript_text(app).count(REPLY) >= 2,
            description="a reply in the new session",
        )
        assert transcript_text(app).count(REPLY) == 2


async def test_an_attached_image_reaches_the_real_server(
    real_client: XBotClient, tmp_path: Path
) -> None:
    """Attaching is only useful if the bytes arrive: check the stored message."""
    path = tmp_path / "shot.png"
    path.write_bytes(PNG_BYTES)
    app = tui(real_client)
    async with app.run_test(size=(100, 24)) as pilot:
        await wait_for(pilot, lambda: connected_and_idle(app), description="Ready")
        composer = app.query_one("#composer", Composer)
        composer.load_text(f"/attach {path}")
        await pilot.press("enter")
        await wait_for(
            pilot,
            lambda: f"Attached {path.name}" in transcript_text(app),
            description="the attachment to be held",
        )
        composer.load_text("what is this")
        await pilot.press("enter")
        await wait_for(pilot, lambda: REPLY in transcript_text(app), description="reply")
        stored = await real_client.list_messages(SESSION_ID, THREAD_ID)
        user = [item for item in stored.items if item.kind == "human_input"]
        assert len(user) == 1, "one prompt was sent"
        assert user[0].content == "what is this"
        assert [image.media_type for image in user[0].media] == ["image/png"]


async def screen_text(app: TuiApp) -> str:
    """Everything the current screen is showing (the picker, usually)."""
    parts: list[str] = []
    for widget in app.screen.query("Static"):
        content = getattr(widget, "content", None)
        parts.append(str(getattr(content, "plain", "") or ""))
    return "\n".join(parts)


# --- Session and thread pickers over HTTP -------------------------------


async def test_the_real_session_picker_archives_restores_and_deletes(real_client: XBotClient) -> None:
    from XBotv2.tui.impl.view.selection import SelectionPanel

    app = tui(real_client)
    async with app.run_test(size=(49, 22)) as pilot:
        await wait_for(pilot, lambda: connected_and_idle(app), description="Connected")
        composer = app.query_one("#composer", Composer)
        target = "saved-session"
        opened = await real_client.open_session(session_id=target, thread_id=THREAD_ID, mode="new")
        await real_client.send_message(target, THREAD_ID, "Save a recoverable conversation")
        async with aclosing(real_client.stream_events(target, THREAD_ID, after=opened.data.event_cursor)) as events:
            async for event in events:
                if event.kind == "turn_ended":
                    break

        async def choose(value: str, *, key: str = "enter") -> None:
            await wait_for(
                pilot,
                lambda: any(option.value == value for panel in app.query(SelectionPanel) for option in panel.model.options),
                description=f"Picker containing {value!r}",
            )
            panel = app.query_one(SelectionPanel)
            options = panel.model.options
            index = next(i for i, option in enumerate(options) if option.value == value)
            await pilot.press(*(["down"] * ((index - panel.model.index) % len(options))), key)

        async def command(text: str) -> None:
            composer.load_text(text)
            await pilot.press("enter")

        await command("/session")
        await choose(target, key="d")
        await choose("archive")
        await wait_for(pilot, lambda: f"Archived {target}" in transcript_text(app), description="Archive confirmation")
        assert (await real_client.list_archived_sessions()).archived_session_ids == [target]

        await command("/session")
        await wait_for(pilot, lambda: bool(app.query("#selection-links Button")), description="archive link")
        await pilot.click(list(app.query("#selection-links Button"))[-1])
        await choose(target, key="d")
        await choose("restore")
        await wait_for(pilot, lambda: f"Restored {target}" in transcript_text(app), description="Restore confirmation")
        assert not (await real_client.list_archived_sessions()).sessions

        await command(f"/session {target}")
        await wait_for(pilot, lambda: app.controller.state.session_id == target, description="Resume the restored session")
        await command("/session")
        await choose(target, key="d")
        await choose("delete")
        await choose("cancel")
        assert (await real_client.get_session(target)).session_id == target
        await command("/session")
        await choose(target, key="d")
        await choose("delete")
        await wait_for(
            pilot,
            lambda: any(option.value == "cancel" for panel in app.query(SelectionPanel) for option in panel.model.options),
            description="Permanent delete confirmation",
        )
        await choose("delete")
        await wait_for(pilot, lambda: f"Deleted {target}" in transcript_text(app), description="Delete confirmation")
        assert app.controller.state.session_id != target
        with pytest.raises(XBotClientError) as missing:
            await real_client.get_session(target)
        assert missing.value.status_code == 404


async def test_the_real_thread_picker_lists_the_sessions_threads(
    real_client: XBotClient,
) -> None:
    from XBotv2.tui.impl.view.selection import SelectionPanel

    app = tui(real_client)
    async with app.run_test(size=(100, 24)) as pilot:
        await wait_for(pilot, lambda: connected_and_idle(app), description="Ready")
        composer = app.query_one("#composer", Composer)
        composer.load_text("/thread")
        await pilot.press("enter")
        await wait_for(
            pilot,
            lambda: bool(app.query(SelectionPanel)),
            description="the thread picker",
        )
        assert THREAD_ID in await screen_text(app)
        assert "Main" in await screen_text(app), "the picker says which thread is main"


async def test_switching_to_the_real_main_thread_keeps_the_client_writable(
    real_client: XBotClient,
) -> None:
    """A thread switch is a re-attach, not a second view: the client keeps working."""
    app = tui(real_client)
    async with app.run_test(size=(100, 24)) as pilot:
        await wait_for(pilot, lambda: connected_and_idle(app), description="Ready")
        composer = app.query_one("#composer", Composer)
        composer.load_text("/thread main")
        await pilot.press("enter")
        await wait_for(
            pilot,
            lambda: "Back on the main thread" in transcript_text(app),
            description="the switch notice",
        )
        assert "subagent:" not in status_text(app), "the main thread is not a subagent view"
        composer.load_text("still talking")
        await pilot.press("enter")
        await wait_for(pilot, lambda: REPLY in transcript_text(app), description="reply")
        stored = await real_client.list_messages(SESSION_ID, THREAD_ID)
        assert [item.content for item in stored.items if item.kind == "human_input"] == [
            "still talking"
        ]


@pytest.mark.parametrize("base_url", ["subagent"], indirect=True)
async def test_real_subagent_can_be_inspected_read_only_and_returns_to_main(
    real_client: XBotClient,
) -> None:
    from XBotv2.tui.impl.view.selection import SelectionPanel

    app = tui(real_client)
    async with app.run_test(size=(100, 28)) as pilot:
        await wait_for(pilot, lambda: connected_and_idle(app), description="Ready")
        composer = app.query_one("#composer", Composer)
        composer.load_text("Delegate this review and wait for the result")
        await pilot.press("enter")
        await wait_for(
            pilot,
            lambda: "The delegated review is complete." in transcript_text(app),
            description="the parent completion after the subagent",
        )

        child_id = ""
        deadline = asyncio.get_running_loop().time() + 8
        while asyncio.get_running_loop().time() < deadline:
            threads = (await real_client.list_threads(SESSION_ID)).threads
            child = next((item for item in threads if item.kind == "subagent"), None)
            if child is not None:
                child_id = child.thread_id
                break
            await asyncio.sleep(0.02)
        assert child_id, "the production subagent created a public child thread"

        from XBotv2.session.api.records import RuntimeNoticeRecord
        from XBotv2.tui.impl.view.blocks import ClampedBlock

        history = await real_client.list_messages(SESSION_ID, THREAD_ID)
        notices = [item for item in history.items if isinstance(item, RuntimeNoticeRecord)]
        assert notices, "subagent completion must reach the canonical model context"
        assert app.view is not None
        for notice in notices:
            await wait_for(
                pilot,
                lambda: app.view.transcript.widget_for(notice.id) is not None,
                description=f"context injection {notice.source}/{notice.event}",
            )
            widget = app.view.transcript.widget_for(notice.id)
            assert widget is not None
            block = widget.query_one(ClampedBlock)
            assert f"context({notice.source}) · {notice.event}" in block.head_text
            assert block.shown_text == ""
            block.toggle()
            await pilot.pause()
            assert block.shown_text == notice.content
            block.toggle()

        composer.load_text("parent draft survives inspection")
        await pilot.press("ctrl+t")
        await wait_for(
            pilot,
            lambda: bool(app.query(SelectionPanel)),
            description="the agent thread picker",
        )
        child_index = next(
            index
            for index, option in enumerate(app.query_one(SelectionPanel).model.options)
            if option.value == child_id
        )
        for _ in range(child_index):
            await pilot.press("down")
        assert child_id in await screen_text(app)
        await pilot.press("enter")
        await wait_for(
            pilot,
            lambda: "The reviewer found no blocking issue." in transcript_text(app),
            description="the child transcript",
        )

        assert app.controller is not None
        assert app.controller.state.thread_id == child_id
        assert app.controller.state.read_only
        assert composer.text == "parent draft survives inspection"
        assert f"subagent:{child_id}" in status_text(app)

        await pilot.press("escape")
        await wait_for(
            pilot,
            lambda: app.controller is not None and not app.controller.state.read_only,
            description="returning to the main thread",
        )
        assert app.controller.state.thread_id == THREAD_ID
        assert composer.text == "parent draft survives inspection"
        assert "The delegated review is complete." in transcript_text(app)

    resumed = tui_app(
        real_client,
        config=TransportConfig(
            session_id=SESSION_ID,
            thread_id=THREAD_ID,
            mode="resume",
            reconnect_delays=(0.05, 0.1, 0.25),
        ),
        render_interval=0.01,
    )
    async with resumed.run_test(size=(100, 28)) as pilot:
        await wait_for(
            pilot,
            lambda: connected_and_idle(resumed),
            description="the resumed main thread",
        )
        assert "The delegated review is complete." in transcript_text(resumed)

        await pilot.press("ctrl+t")
        await wait_for(
            pilot,
            lambda: bool(resumed.query(SelectionPanel)),
            description="the resumed agent thread picker",
        )
        child_index = next(
            index
            for index, option in enumerate(resumed.query_one(SelectionPanel).model.options)
            if option.value == child_id
        )
        for _ in range(child_index):
            await pilot.press("down")
        await pilot.press("enter")
        await wait_for(
            pilot,
            lambda: "The reviewer found no blocking issue." in transcript_text(resumed),
            description="the resumed child transcript",
        )
        assert resumed.controller is not None
        assert resumed.controller.state.read_only
        assert resumed.controller.state.thread_id == child_id


@pytest.mark.parametrize("base_url", ["subagent_running"], indirect=True)
async def test_second_real_tui_hydrates_an_already_running_subagent(
    real_client: XBotClient,
) -> None:
    from XBotv2.tui.impl.view.selection import SelectionPanel

    first = tui(real_client)
    async with first.run_test(size=(100, 28)) as first_pilot:
        await wait_for(
            first_pilot,
            lambda: connected_and_idle(first),
            description="the first TUI",
        )
        first.query_one("#composer", Composer).load_text("Delegate this in background")
        await first_pilot.press("enter")
        await wait_for(
            first_pilot,
            lambda: "The delegated review is running in the background."
            in transcript_text(first),
            description="the live background subagent",
        )
        async with asyncio.timeout(8):
            while True:
                threads = (await real_client.list_threads(SESSION_ID, kind="subagent")).threads
                running = next((thread for thread in threads if thread.turn_status == "running"), None)
                if running is not None:
                    break
                await first_pilot.pause()
        running_id = running.thread_id

        second = tui_app(
            real_client,
            config=TransportConfig(
                session_id=SESSION_ID,
                thread_id=THREAD_ID,
                mode="resume",
                reconnect_delays=(0.05, 0.1, 0.25),
            ),
            render_interval=0.01,
        )
        async with second.run_test(size=(100, 28)) as second_pilot:
            await wait_for(second_pilot, lambda: connected_and_idle(second),
                           description="the second TUI to attach")
            assert second.controller is not None
            await second_pilot.press("ctrl+t")
            await wait_for(second_pilot, lambda: bool(second.query(SelectionPanel)),
                           description="the second TUI's thread picker")
            options = second.query_one(SelectionPanel).model.options
            index = next(index for index, option in enumerate(options) if option.value == running_id)
            assert "working" in options[index].detail
            for _ in range(index):
                await second_pilot.press("down")
            await second_pilot.press("enter")
            await wait_for(second_pilot, lambda: second.controller.state.thread_id == running_id,
                           description="the running child thread")
            assert second.controller.state.read_only
            assert second.controller.state.thread.turn_status == "running"


@pytest.mark.parametrize("base_url", ["subagent"], indirect=True)
async def test_real_cli_subagent_thread_is_read_only_and_survives_process_resume(
    real_client: XBotClient,
    base_url: str,
    tmp_path: Path,
) -> None:
    if shutil.which("tmux") is None:
        pytest.skip("tmux is required for the real TTY interaction smoke")

    await real_client.open_session(
        session_id=SESSION_ID,
        thread_id=THREAD_ID,
        mode="new",
    )
    repo_root = Path(__file__).resolve().parents[3]
    xbot = Path(sys.executable).with_name("xbot")
    first_tmux = f"xbot-subagent-{uuid.uuid4().hex[:10]}"
    resumed_tmux = f"xbot-subagent-resume-{uuid.uuid4().hex[:10]}"
    live_tmux = {first_tmux}
    captures = tmp_path / "subagent-pty-captures"
    captures.mkdir()

    command = shlex.join([
        str(xbot),
        "tui",
        "--server",
        base_url,
        "--session",
        SESSION_ID,
        "--thread",
        THREAD_ID,
        "--workspace",
        str(tmp_path / "workspace"),
    ])

    def launch(name: str) -> None:
        _tmux(
            "new-session",
            "-d",
            "-s",
            name,
            "-x",
            "100",
            "-y",
            "28",
            "-c",
            str(repo_root),
            command,
        )
        _resize_tmux_window(name, 100, 28)

    async def open_child(name: str, child_id: str, child_index: int) -> str:
        _tmux("send-keys", "-t", name, "C-t")
        await _wait_for_tmux_screen(
            name,
            lambda screen: "Threads" in screen,
            description="the real agent thread picker",
        )
        for _ in range(child_index):
            _tmux("send-keys", "-t", name, "Down")
        await _wait_for_tmux_screen(
            name, lambda screen: child_id in screen,
            description="the selected thread identity",
        )
        _tmux("send-keys", "-t", name, "Enter")
        return await _wait_for_tmux_screen(
            name,
            lambda screen: (
                "The reviewer found no blocking issue." in screen
                and f"subagent:{child_id}" in screen
                and "read-only" in screen
            ),
            description="the read-only child transcript",
        )

    try:
        launch(first_tmux)
        await _wait_for_tmux_screen(
            first_tmux,
            lambda screen: pty_connected(screen),
            description="the first real TUI attach",
        )
        _tmux(
            "send-keys",
            "-t",
            first_tmux,
            "-l",
            "Delegate this review and wait for the result",
        )
        _tmux("send-keys", "-t", first_tmux, "Enter")
        parent = await _wait_for_tmux_screen(
            first_tmux,
            lambda screen: "The delegated review is complete." in screen,
            description="the parent completion after delegation",
        )
        assert "<runtime_event" not in parent
        assert '"kind": "job_completed"' not in parent
        assert "ctx ~over limit" in parent
        (captures / "parent-complete.txt").write_text(parent, encoding="utf-8")

        threads = (await real_client.list_threads(SESSION_ID)).threads
        child = next(item for item in threads if item.kind == "subagent")
        child_index = next(
            index
            for index, item in enumerate(threads)
            if item.thread_id == child.thread_id
        )
        child_screen = await open_child(first_tmux, child.thread_id, child_index)
        (captures / "child-read-only.txt").write_text(
            child_screen, encoding="utf-8"
        )

        _tmux("send-keys", "-t", first_tmux, "Escape")
        await _wait_for_tmux_screen(
            first_tmux,
            lambda screen: (
                "The delegated review is complete." in screen
                and f"subagent:{child.thread_id}" not in screen
            ),
            description="returning to the parent transcript",
        )
        await _stop_tmux_tui(first_tmux)
        live_tmux.discard(first_tmux)
        await real_client.close_session(SESSION_ID)

        launch(resumed_tmux)
        live_tmux.add(resumed_tmux)
        resumed_parent = await _wait_for_tmux_screen(
            resumed_tmux,
            lambda screen: (
                "The delegated review is complete." in screen
                and pty_connected(screen)
            ),
            description="the parent transcript in a new TUI process",
        )
        assert "<runtime_event" not in resumed_parent
        assert '"kind": "job_completed"' not in resumed_parent
        assert "ctx ~over limit" in resumed_parent
        (captures / "parent-resumed.txt").write_text(
            resumed_parent, encoding="utf-8"
        )
        resumed_child = await open_child(
            resumed_tmux, child.thread_id, child_index
        )
        (captures / "child-resumed.txt").write_text(
            resumed_child, encoding="utf-8"
        )
        await _stop_tmux_tui(resumed_tmux)
        live_tmux.discard(resumed_tmux)
    finally:
        for name in live_tmux:
            try:
                _tmux("kill-session", "-t", name)
            except AssertionError:
                pass


async def test_a_fresh_attach_with_no_session_id_comes_up_ready(
    real_client: XBotClient,
) -> None:
    """The ``xbot tui`` default: no ``--session``, so the server picks the id.

    This is the path a user actually starts with, and it used to end on
    ``Disconnected`` after two 404s: the client kept the empty id it had, read
    ``list_threads("")`` and rejected every frame of its own new session.
    """
    app = tui_app(
        real_client,
        config=TransportConfig(session_id="", thread_id=THREAD_ID, mode="new"),
        render_interval=0.01,
    )
    async with app.run_test(size=(100, 24)) as pilot:
        await wait_for(pilot, lambda: connected_and_idle(app), description="Ready")
        assert "Disconnected" not in status_text(app)
        assert app.controller is not None
        assert app.controller.state.session_id, "the assigned session id is adopted"
        composer = app.query_one("#composer", Composer)
        composer.load_text("first question")
        await pilot.press("enter")
        await wait_for(pilot, lambda: REPLY in transcript_text(app), description="reply")


# --- server commands, discovered from the real endpoint -------------------


async def test_the_real_catalogue_is_discovered_not_hardcoded(
    real_client: XBotClient,
) -> None:
    """The client exposes the server catalogue and its command help."""
    app = tui(real_client)
    async with app.run_test(size=(100, 24)) as pilot:
        await wait_for(pilot, lambda: connected_and_idle(app), description="Ready")
        assert app.controller is not None
        server_catalog = await app.controller.transport.list_commands()
        assert any(spec.name == "status" for spec in server_catalog)
        assert app.commands.client_command("status") is not None
        assert app.commands.get("status") is not None
        composer = app.query_one("#composer", Composer)
        composer.load_text("/help")
        await pilot.press("enter")
        await wait_for(pilot, lambda: "/status" in transcript_text(app), description="help")
        composer.load_text("/help undo")
        await pilot.press("enter")
        await wait_for(
            pilot,
            lambda: "Usage: /undo [count]" in transcript_text(app),
            description="server command help",
        )
        rendered = transcript_text(app)
        assert "Remove recent conversation turns" in rendered
        assert "Unknown command" not in rendered


async def test_a_real_server_command_runs_and_answers(real_client: XBotClient) -> None:
    from XBotv2.tui.impl.timeline import UserEntry

    app = tui(real_client)
    async with app.run_test(size=(100, 24)) as pilot:
        await wait_for(pilot, lambda: connected_and_idle(app), description="Ready")
        assert app.controller is not None
        composer = app.query_one("#composer", Composer)
        composer.load_text("/status verbose")
        await pilot.press("enter")
        await wait_for(
            pilot,
            lambda: "Usage: /status" in transcript_text(app),
            description="the server's answer on screen",
        )
        assert not [
            entry for entry in app.controller.state.timeline if isinstance(entry, UserEntry)
        ], "a server command is not a chat message"


# --- the client-side report and the pickers, over real HTTP ---------------


async def test_status_transcript_reports_the_attached_thread_over_http(real_client: XBotClient) -> None:
    app = tui(real_client)
    async with app.run_test(size=(100, 24)) as pilot:
        await wait_for(pilot, lambda: connected_and_idle(app), description="connected")
        opened = await real_client.open_session(
            session_id=SESSION_ID, thread_id=THREAD_ID, mode="resume", include_history=False,
        )
        await real_client.send_message(SESSION_ID, THREAD_ID, "inspect the request")
        await wait_for(pilot, lambda: REPLY in transcript_text(app), description="a completed request")
        async with asyncio.timeout(5), aclosing(real_client.stream_events(
            SESSION_ID, THREAD_ID, after=opened.data.event_cursor,
        )) as stream:
            async for event in stream:
                if event.kind == "model_step_started":
                    context = event.payload["context"]
                    assert context["turn"] == context["step"] == 1
                    assert sum(context["token_breakdown"].values()) == context["estimated_tokens"]
                    break
        app.query_one("#composer", Composer).load_text("/status")
        await pilot.press("enter")
        await wait_for(
            pilot, lambda: "Latest model request" in transcript_text(app),
            description="status output in the conversation",
        )
        report = transcript_text(app)
        assert app._active_panel is None
        assert "▸ Thread usage" in report
        assert "Thread" in report and THREAD_ID in report
        assert "main · main" not in report
        await pilot.press("ctrl+o")
        await wait_for(pilot, lambda: "Output budget" in transcript_text(app), description="expanded usage")
        report = transcript_text(app)
        assert SESSION_ID in report
        assert "Latest model request" in report and "Turn 1 · Step 1" in report
        assert "Instructions" in report and "Conversation" in report and "Output budget" in report
        assert "Last turn" in report


@pytest.mark.parametrize("base_url", ["turn_metrics"], indirect=True)
async def test_real_cli_reports_turn_usage_and_rates_at_narrow_width(
    base_url: str, tmp_path: Path, real_client: XBotClient,
) -> None:
    if shutil.which("tmux") is None:
        pytest.skip("tmux is required for the real TTY interaction smoke")
    name = f"xbot-metrics-{uuid.uuid4().hex[:8]}"
    run = shlex.join([sys.executable, "-m", "XBotv2.main", "tui", "--server", base_url, "--no-plugins"])
    try:
        _tmux("new-session", "-d", "-s", name, "-x", "64", "-y", "26", run)
        _resize_tmux_window(name, 64, 26)
        await _wait_for_tmux_screen(name, pty_connected, description="the narrow terminal to attach")
        _tmux("send-keys", "-t", name, "-l", "show a measured answer")
        _tmux("send-keys", "-t", name, "Enter")
        completed = await _wait_for_tmux_screen(
            name, lambda screen: "100 in / 24 out" in screen and "30% cache hit" in screen,
            description="the completed live turn summary",
        )
        assert completed.count("Worked for") == 1
        assert "A measured answer" in completed
        (tmp_path / "turn-summary.txt").write_text(completed, encoding="utf-8")

        _tmux("send-keys", "-t", name, "-l", "measure a different request")
        _tmux("send-keys", "-t", name, "Enter")
        second = await _wait_for_tmux_screen(
            name, lambda screen: "103 in / 6 out" in screen and "93% cache hit" in screen,
            description="only the second turn's reported model usage",
        )
        assert "A second measured answer" in second
        assert "203 in / 30 out" not in second

        _tmux("send-keys", "-t", name, "-l", "/sta")
        await _wait_for_tmux_screen(
            name, lambda screen: "/statusline" in screen and "/status " in screen,
            description="the two aligned slash matches",
        )
        _tmux("send-keys", "-t", name, "Enter")
        report = await _wait_for_tmux_screen(
            name, lambda screen: "Throughput" in screen and "out t/s" in screen,
            description="the status report in the transcript",
        )
        assert "in t/s" in report
        (tmp_path / "status-rates.txt").write_text(report, encoding="utf-8")
        _tmux("send-keys", "-t", name, "-l", "/statusline")
        await _wait_for_tmux_screen(
            name, lambda screen: "❯ /statusline" in screen,
            description="the composer to receive the statusline command",
        )
        _tmux("send-keys", "-t", name, "Enter")
        picker = await _wait_for_tmux_screen(
            name, lambda screen: "Status line" in screen and "Space toggle" in screen,
            description="the status line item picker and preview on the real terminal",
        )
        assert "Model with reasoning" in picker and "Workspace" in picker
        (tmp_path / "statusline-picker.txt").write_text(picker, encoding="utf-8")
        session_id = (await real_client.list_sessions()).sessions[0].session_id
        _tmux("send-keys", "-t", name, "Escape")
        await _stop_tmux_tui(name)
        resume = f"{run} --session {shlex.quote(session_id)}"
        _tmux("new-session", "-d", "-s", name, "-x", "64", "-y", "26", resume)
        _resize_tmux_window(name, 64, 26)
        archived = await _wait_for_tmux_screen(
            name, lambda screen: "103 in / 6 out" in screen and "93% cache hit" in screen,
            description="the second turn's summary after opening a fresh TUI",
        )
        assert "A second measured answer" in archived
        assert "203 in / 30 out" not in archived
        await _stop_tmux_tui(name)
    finally:
        try:
            _tmux("kill-session", "-t", name)
        except AssertionError:
            pass


async def test_provider_commands_use_the_real_catalogue(real_client: XBotClient) -> None:
    app = tui(real_client)
    async with app.run_test(size=(100, 24)) as pilot:
        await wait_for(pilot, lambda: connected_and_idle(app), description="Ready")
        assert app.controller is not None
        provider = app.controller.state.provider
        assert provider
        composer = app.query_one("#composer", Composer)
        composer.load_text("/provider list")
        await pilot.press("enter")
        await wait_for(
            pilot,
            lambda: "Providers:" in transcript_text(app) and provider in transcript_text(app),
            description="the provider catalogue",
        )
        composer.load_text(f"/provider use {provider}")
        await pilot.press("enter")
        await wait_for(
            pilot,
            lambda: f"Provider switched to {provider}" in transcript_text(app),
            description="the provider selection",
        )


@pytest.mark.parametrize("base_url", ["catalog_effort"], indirect=True)
async def test_model_commands_use_the_real_catalogue(real_client: XBotClient) -> None:
    app = tui(real_client)
    async with app.run_test(size=(100, 24)) as pilot:
        await wait_for(pilot, lambda: connected_and_idle(app), description="Ready")
        assert app.controller is not None
        provider, model = app.controller.state.provider, app.controller.state.model
        assert provider and model
        composer = app.query_one("#composer", Composer)
        composer.load_text("/model list")
        await pilot.press("enter")
        await wait_for(
            pilot,
            lambda: "Models:" in transcript_text(app) and f"{provider}: {model}" in transcript_text(app),
            description="the model catalogue",
        )
        composer.load_text(f"/model use {model}")
        await pilot.press("enter")
        await wait_for(
            pilot,
            lambda: f"Model switched to {provider} ({model})" in transcript_text(app),
            description="the model selection",
        )
        composer.load_text("/effort high")
        await pilot.press("enter")
        await wait_for(
            pilot,
            lambda: f"{provider}/{model} (high)" in status_text(app),
            description="the live reasoning effort in the footer",
        )


# --- the window: bounded attach and paging against the real server --------

@pytest.mark.asyncio
async def test_a_real_window_pages_back_and_names_the_same_nodes(
    real_client: XBotClient,
) -> None:
    """The whole point, against a real server and a real screen.

    The client attaches with a one-record window, is told there is more, loads
    the page before it, and gets the records it did not hold -- each under the
    same identity the server reports for that message.
    """
    app = tui_app(
        real_client,
        config=TransportConfig(
            session_id=SESSION_ID,
            thread_id=THREAD_ID,
            mode="new",
            history_window=1,
        ),
        render_interval=0.01,
    )
    async with app.run_test(size=(100, 24)) as pilot:
        await wait_for(pilot, lambda: connected_and_idle(app), description="Ready")
        composer = app.query_one("#composer", Composer)
        composer.load_text("first question")
        await pilot.press("enter")
        await wait_for(pilot, lambda: REPLY in transcript_text(app), description="answer")
        await wait_for(
            pilot,
            lambda: connected_and_idle(app),
            description="the turn to finish",
        )
        controller = app.controller
        assert controller is not None

        # Re-attach to the same thread: the live window is replaced by the
        # server's bounded one, which is the point of asking for a window.
        await controller.switch_session(SESSION_ID, THREAD_ID)
        await pilot.pause()

        assert len(controller.state.timeline) == 1, controller.state.timeline.ids()
        assert controller.state.older.__class__.__name__ == "HistoryAvailable"

        page = await real_client.list_messages(SESSION_ID, THREAD_ID, limit=2)
        assert len(page.items) == 2
        first_id, last_id = (item.id for item in page.items)
        assert controller.state.timeline.ids() == (last_id,)
        assert await controller.page_older()
        await wait_for(pilot, lambda: "first question" in transcript_text(app),
                       description="the older server record")
        assert app.view is not None
        assert app.view.transcript.widget_for(first_id) is not None
        assert controller.state.timeline.ids() == (last_id,)
        jump = app.query_one("#jump-to-bottom")
        assert jump.display
        await pilot.press("escape")
        await wait_for(pilot, lambda: REPLY in transcript_text(app),
                       description="return to the live record")
        assert not jump.display
        assert app.view.transcript.widget_for(last_id) is not None


# --- a rewrite, then a page back: ids must not fork -----------------------


@pytest.mark.asyncio
async def test_a_real_regenerate_leaves_one_prompt_and_one_answer(
    real_client: XBotClient,
) -> None:
    """The one operation where a live id and a record id could meet.

    Regenerating removes the last human turn and re-accepts it. The client is
    told about the rewrite *and* about the accepted input, so this is where a
    second copy of the prompt would show up if the two named the same message
    differently -- and where paging back afterwards would expose it.
    """
    app = tui_app(
        real_client,
        config=TransportConfig(
            session_id=SESSION_ID,
            thread_id=THREAD_ID,
            mode="new",
            history_window=2,
        ),
        render_interval=0.01,
    )
    async with app.run_test(size=(100, 24)) as pilot:
        await wait_for(pilot, lambda: connected_and_idle(app), description="Ready")
        composer = app.query_one("#composer", Composer)
        composer.load_text("first question")
        await pilot.press("enter")
        await wait_for(pilot, lambda: REPLY in transcript_text(app), description="answer")
        await wait_for(
            pilot,
            lambda: connected_and_idle(app),
            description="the turn to finish",
        )

        await real_client.regenerate_message(
            SESSION_ID, THREAD_ID, request_id="regenerate-1"
        )
        await wait_for(
            pilot,
            lambda: connected_and_idle(app)
            and app.controller is not None
            and any(entry.id == "regenerate-1"
                    and getattr(entry, "content", "") == "first question"
                    for entry in app.controller.state.timeline)
            and transcript_text(app).count("first question") == 1
            and transcript_text(app).count(REPLY) == 1,
            description="one prompt and one answer after regenerating",
        )

        controller = app.controller
        assert controller is not None
        prompts = [
            entry
            for entry in controller.state.timeline
            if getattr(entry, "content", "") == "first question"
        ]
        assert len(prompts) == 1, [entry.id for entry in controller.state.timeline]

        # Paging back must not re-deliver a record the client already holds
        # under a different name.
        while True:
            before = len(controller.state.timeline)
            await controller.page_older()
            await pilot.pause()
            if len(controller.state.timeline) == before:
                break
        ids = [entry.id for entry in controller.state.timeline]
        assert len(ids) == len(set(ids)), ids
        assert sum(
            1
            for entry in controller.state.timeline
            if getattr(entry, "content", "") == "first question"
        ) == 1, ids


@pytest.mark.parametrize("base_url", ["transcript_product"], indirect=True)
async def test_real_tui_can_open_long_tool_arguments_before_the_result(real_client):
    from XBotv2.tui.impl.view.blocks import ClampedBlock

    app = tui(real_client)
    async with app.run_test(size=(100, 30)) as pilot:
        await wait_for(pilot, lambda: connected_and_idle(app), description="Ready")
        app.query_one("#composer", Composer).load_text("run the shell tool")
        await pilot.press("enter")
        await wait_for(pilot, lambda: "Running sleep 3" in transcript_text(app), description="the running tool")
        block = app.query_one(".tool-call", ClampedBlock)
        assert await pilot.click(block.head_widget)
        await wait_for(pilot, lambda: "-INPUT-END" in block.shown_text, description="the full live input")
        assert "Running" in block.head_text
        assert block.shown_text.startswith("sleep 3")
        assert "STDOUT / STDERR" not in block.shown_text
        assert block.head_widget.tooltip is None

        with pytest.raises(XBotClientError) as missing:
            await real_client.read_display_body(SESSION_ID, THREAD_ID, "slow-shell", field="args")
        assert (missing.value.status_code, missing.value.code) == (404, "message_not_found")

        await wait_for(pilot, lambda: "STDOUT / STDERR\nshell-complete" in block.shown_text, description="the output in the open tool block")
        assert app.query_one(".tool-call", ClampedBlock) is block
        assert block.expanded
        history = await real_client.list_display_messages(SESSION_ID, THREAD_ID)
        shell = next(item for item in history.items if item.tool_name == "shell")
        body = await real_client.read_display_body(SESSION_ID, THREAD_ID, shell.id, field="argument:command")
        assert body.content.startswith("sleep 3") and "-INPUT-END" in body.content


@pytest.mark.parametrize("base_url", ["transcript_product"], indirect=True)
async def test_real_cli_fullscreen_transcript_stream_and_tool_progress(base_url, tmp_path):
    """The terminal shows a tool's own progress through a streamed turn."""
    if shutil.which("tmux") is None:
        pytest.skip("tmux is required for the real TTY interaction smoke")
    name = f"xbot-transcript-{uuid.uuid4().hex[:10]}"
    captures = tmp_path / "transcript-captures"
    captures.mkdir()
    command = shlex.join([
        str(Path(sys.executable).with_name("xbot")), "tui", "--server", base_url,
        "--no-plugins", "--data-dir", str(tmp_path / "client-data"),
    ])
    try:
        _tmux("new-session", "-d", "-s", name, "-x", "100", "-y", "35",
              "-c", str(Path(__file__).resolve().parents[3]), command)
        _resize_tmux_window(name, 100, 35)
        ready = await _wait_for_tmux_screen(
            name, pty_connected,
            description="the default fullscreen client",
        )
        assert len(ready.splitlines()) == 35
        assert _tmux("display-message", "-p", "-t", name, "#{alternate_on}").strip() == "1"
        (captures / "ready.txt").write_text(ready, encoding="utf-8")
        _tmux("send-keys", "-t", name, "/detail on", "Enter")
        await _wait_for_tmux_screen(
            name, lambda screen: "Live thinking expanded" in screen,
            description="the live thinking preference",
        )
        _tmux("send-keys", "-t", name, "-l", "check the complete transcript")
        _tmux("send-keys", "-t", name, "Enter")
        thinking = await _wait_for_tmux_screen(
            name, lambda screen: "REASONING-TAIL" in screen,
            description="reasoning beyond the old preview limit, while still streaming",
        )
        assert "Live preview" not in thinking
        (captures / "thinking.txt").write_text(thinking, encoding="utf-8")
        tool = await _wait_for_tmux_screen(
            name, lambda screen: "Running sleep 3" in screen,
            description="the running shell command",
        )
        assert "turn:1" not in tool
        assert "✳ Thinking" not in tool
        (captures / "tool-running.txt").write_text(tool, encoding="utf-8")
        complete = await _wait_for_tmux_screen(
            name, lambda screen: REPLY in screen and "Ran sleep 3" in screen,
            description="the completed turn",
        )
        assert "shell-output.txt" not in complete
        (captures / "completed.txt").write_text(complete, encoding="utf-8")

        def think_heading(screen, marker):
            return next(
                (line.index("Think") + 1, number)
                for number, line in enumerate(screen.splitlines(), 1)
                if f"{marker} Think" in line
            )

        def click_cell(x, y):
            _tmux("send-keys", "-t", name, "-l", f"\x1b[<0;{x};{y}M\x1b[<0;{x};{y}m")

        click_cell(*think_heading(complete, "▸"))
        expanded = await _wait_for_tmux_screen(
            name, lambda screen: "▾ Think" in screen, description="the clicked Think heading",
        )
        x, y = think_heading(expanded, "▾")
        _tmux("send-keys", "-t", name, "-l", f"\x1b[<65;{x};{y + 2}M" * 12)
        scrolled = await _wait_for_tmux_screen(
            name, lambda screen: "REASONING-TAIL" in screen and "▾ Think" in screen,
            description="the end of the Think body alongside its heading",
        )
        assert think_heading(scrolled, "▾") == (x, y)
        click_cell(x, y)
        await _wait_for_tmux_screen(
            name, lambda screen: "▸ Think" in screen and REPLY in screen,
            description="the Think body folded by clicking its heading after scrolling",
        )

        _resize_tmux_window(name, 80, 45)
        _tmux("send-keys", "-t", name, "-l", "draft after resize")
        resized = await _wait_for_tmux_screen(
            name, lambda screen: "draft after resize" in screen.splitlines()[-3],
            description="the composer at the bottom of the resized fullscreen PTY",
        )
        assert len(resized.splitlines()) == 45
        assert "default/test" in resized.splitlines()[-1]
        assert resized.splitlines()[-1].rstrip().endswith("? Shortcuts")
        (captures / "resized.txt").write_text(resized, encoding="utf-8")
    finally:
        try:
            await _stop_tmux_tui(name)
        finally:
            try:
                _tmux("kill-session", "-t", name)
            except AssertionError:
                pass


async def test_resume_workspace_picker_and_cd_keep_the_same_live_session(real_client, tmp_path):
    from XBotv2.tui.api.service import LocalSessionNavigation
    from XBotv2.tui.impl.view.selection import SelectionPanel

    old = tmp_path / "original"
    launch = tmp_path / "launch"
    new = launch / "next directory"
    old.mkdir()
    new.mkdir(parents=True)
    opened = await real_client.open_session(session_id=SESSION_ID, workspace_root=str(old))
    await real_client.send_message(SESSION_ID, THREAD_ID, "remember this turn", request_id="workspace-turn")
    async with aclosing(real_client.stream_events(SESSION_ID, THREAD_ID, after=opened.data.event_cursor)) as events:
        async for frame in events:
            if frame.kind == "turn_ended":
                break

    def resume():
        return tui_app(
            real_client,
            config=TransportConfig(session_id=SESSION_ID, thread_id=THREAD_ID, mode="resume"),
            local_navigation=LocalSessionNavigation(launch_workspace=launch),
        )

    app = resume()
    async with app.run_test(size=(105, 27)) as pilot:
        await wait_for(pilot, lambda: bool(app.query(SelectionPanel)), description="workspace choice")
        await pilot.press("escape")
        await wait_for(pilot, lambda: connected_and_idle(app), description="saved workspace")
        assert app.workspace == str(old)

    app = resume()
    async with app.run_test(size=(105, 27)) as pilot:
        await wait_for(pilot, lambda: bool(app.query(SelectionPanel)), description="workspace choice")
        await pilot.press("down", "enter")
        await wait_for(pilot, lambda: app.workspace == str(launch), description="current directory")
        await wait_for(pilot, lambda: connected_and_idle(app), description="ready in current directory")
        assert "remember this turn" in transcript_text(app)
        composer = app.query_one("#composer", Composer)
        composer.load_text('/cd "next directory"')
        await pilot.press("enter")
        try:
            await wait_for(pilot, lambda: app.workspace == str(new), description="relative directory changed")
        except AssertionError as error:
            raise AssertionError(transcript_text(app)) from error
        assert app.controller.state.session_id == SESSION_ID
        assert "remember this turn" in transcript_text(app)

        composer.load_text("/pwd")
        await pilot.press("enter")
        await wait_for(pilot, lambda: str(new) in transcript_text(app), description="workspace printed")
        composer.load_text("continue in the new workspace")
        await pilot.press("enter")
        await wait_for(pilot, lambda: transcript_text(app).count(REPLY) == 2, description="second reply")

    assert (await real_client.get_thread(SESSION_ID, THREAD_ID)).workspace_root == str(new)
