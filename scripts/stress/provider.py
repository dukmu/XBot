"""Loopback OpenAI-compatible provider used by the stress infrastructure."""

from __future__ import annotations

import asyncio
import json
import re
import socket
from collections import deque
from typing import Any

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse


class LoopbackServer:
    """Own a uvicorn listener, including cleanup when startup fails."""

    def __init__(self, app: Any) -> None:
        self.server = uvicorn.Server(uvicorn.Config(
            app, host="127.0.0.1", port=0, log_level="warning", lifespan="off",
        ))
        self.task: asyncio.Task[None] | None = None
        self.socket: socket.socket | None = None
        self.base_url = ""

    async def __aenter__(self) -> "LoopbackServer":
        try:
            self.socket = socket.socket()
            self.socket.bind(("127.0.0.1", 0))
            self.socket.setblocking(False)
            self.task = asyncio.create_task(self.server.serve(sockets=[self.socket]))
            async with asyncio.timeout(10):
                while not self.server.started:
                    if self.task.done():
                        await self.task
                        raise RuntimeError("loopback server exited before startup")
                    await asyncio.sleep(0.01)
            port = self.socket.getsockname()[1]
            self.base_url = f"http://127.0.0.1:{port}"
            return self
        except BaseException:
            await self.__aexit__()
            raise

    async def __aexit__(self, *exc_info: object) -> None:
        self.server.should_exit = True
        try:
            if self.task is not None:
                await self.task
        finally:
            if self.socket is not None:
                self.socket.close()


class NetworkMockLLM:
    """Generate deterministic SSE on demand, through a real provider socket.

    Faults affect only the first request. Recent request bodies are bounded so
    the probe can inspect the wire contract without retaining a whole run.
    """

    def __init__(
        self,
        *,
        mock_tools: bool = False,
        fault: str = "",
        chunk_delay_ms: float = 50,
        jitter_ms: float = 0,
        timeout_delay_seconds: float = 0.2,
        tool_steps: int = 1,
        capture_requests: bool = True,
        product_workload: bool = False,
        shell_command: str = "printf stress-tool",
    ) -> None:
        if fault not in {"", "disconnect", "http_error", "invalid_json", "invalid_utf8", "timeout"}:
            raise ValueError(f"unknown network provider fault: {fault}")
        if chunk_delay_ms < 0 or not 0 <= jitter_ms <= chunk_delay_ms:
            raise ValueError("delay and jitter must satisfy 0 <= jitter <= delay")
        self.mock_tools = mock_tools
        self.tool_steps = tool_steps
        self.capture_requests = capture_requests
        self.product_workload = product_workload
        self.shell_command = shell_command
        self.tool_responses = 0
        self.tool_calls = 0
        self.agent_requests = 0
        self.auxiliary_requests = 0
        self.product_notice_requests = 0
        self.fault = fault
        self.chunk_delay_ms = chunk_delay_ms
        self.jitter_ms = jitter_ms
        self.timeout_delay_seconds = timeout_delay_seconds
        self.requests: deque[dict[str, Any]] = deque(maxlen=8)
        self.request_count = 0
        self.app = FastAPI()
        self.app.post("/v1/chat/completions")(self.complete)
        self.listener = LoopbackServer(self.app)
        self.base_url = ""

    async def __aenter__(self) -> "NetworkMockLLM":
        await self.listener.__aenter__()
        self.base_url = f"{self.listener.base_url}/v1"
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.listener.__aexit__(*exc_info)

    async def complete(self, request: Request):
        payload = await request.json()
        if not payload.get("model") or payload.get("stream") is not True or not payload.get("messages"):
            return JSONResponse({"error": {"message": "expected model, messages and stream=true"}}, status_code=400)
        if self.capture_requests:
            self.requests.append(payload)
        for message in reversed(payload["messages"]):
            role = message.get("role")
            if role == "tool":
                self.tool_responses += 1
                break
            if role == "assistant":
                break
            if role == "user":
                content = message.get("content", "")
                if not self.product_workload or "Product workload turn " in str(content):
                    break
        # Compaction retains the agent's schemas for prompt caching.
        final = payload["messages"][-1]
        summary = final.get("role") == "user" and "<summary_request>" in str(final.get("content"))
        if payload.get("tools") and not summary:
            self.agent_requests += 1
        else:
            self.auxiliary_requests += 1
        self.request_count += 1
        request_id = self.request_count
        fault = self.fault if request_id == 1 else ""
        if fault == "http_error":
            return JSONResponse({"error": {"message": "injected provider HTTP error"}}, status_code=503)
        if fault == "timeout":
            await asyncio.sleep(self.timeout_delay_seconds)
        return StreamingResponse(self.stream(payload, request_id, fault, summary), media_type="text/event-stream")

    async def stream(self, payload: dict[str, Any], request_id: int, fault: str, summary: bool):
        frame_index = 0

        async def frame(delta: dict[str, Any], finish_reason: str | None = None) -> bytes:
            nonlocal frame_index
            # Alternating jitter is reproducible and never changes the payload.
            delay = self.chunk_delay_ms + (self.jitter_ms if frame_index % 2 else -self.jitter_ms)
            frame_index += 1
            await asyncio.sleep(delay / 1000)
            return self.encode(payload, request_id, [{
                "index": 0, "delta": delta, "finish_reason": finish_reason,
            }])

        yield await frame({"role": "assistant", "reasoning_content": "stress "})
        if fault == "disconnect":
            # Raising after headers leaves an incomplete HTTP chunked body.
            raise ConnectionError("injected provider stream failure after partial output")
        if fault == "invalid_json":
            yield b"data: {invalid json}\n\n"
            return
        if fault == "invalid_utf8":
            yield b"data: \xff\xfe\n\n"
            return
        yield await frame({"reasoning_content": "reasoning"})
        recent_tools = 0
        discovery_attempted = False
        number = None
        turn_text = ""
        saw_notice = False
        for message in reversed(payload["messages"]):
            role = message.get("role")
            if role == "tool":
                if message.get("tool_call_id", "").startswith("stress-discover_tools-"):
                    discovery_attempted = True
                else:
                    recent_tools += 1
            if role != "user":
                continue
            if not self.product_workload:
                break
            content = message.get("content", "")
            if isinstance(content, list):
                content = " ".join(
                    part.get("text", "") for part in content if isinstance(part, dict)
                )
            match = re.search(r"Product workload turn (\d+)", str(content))
            if match:
                number = int(match.group(1))
                turn_text = str(content)
                break
            saw_notice = True
        if self.product_workload and payload.get("tools") and not summary:
            if number is None:
                raise ValueError("product turn marker missing from provider request")
            if saw_notice:
                self.product_notice_requests += 1
        available = {tool["function"]["name"] for tool in (payload.get("tools") or ())} if not summary else set()
        required = {"todo", "team"}
        discover = self.product_workload and available and not required <= available
        if discover and discovery_attempted:
            raise ValueError(f"Missing tools after discovery: {sorted(required - available)}")
        if self.mock_tools and available and (discover or recent_tools < self.tool_steps):
            self.tool_calls += 1
            name = "shell"
            arguments_data = {"command": self.shell_command}
            if discover:
                name, arguments_data = "discover_tools", {"query": "todo team"}
            elif self.product_workload:
                team = re.search(r"team_id=([0-9a-f]+)", turn_text)
                actions = []
                if number == 1:
                    actions.extend(("todo", {"action": "add", "subject": f"Workload task {i}"}) for i in range(1, 6))
                target = re.search(r"complete_task=([A-Za-z0-9._-]+)", turn_text)
                if target:
                    actions.append(("todo", {"action": "update", "id": target.group(1), "status": "completed"}))
                if team:
                    team_id = team.group(1)
                    actions.append(("team", {"action": "publish", "team_id": team_id, "text": f"update {number}", "notify": "none"}))
                    if "read_board=1" in turn_text:
                        actions.append(("team", {"action": "read", "team_id": team_id, "selection": {"mode": "latest", "count": 3}}))
                if recent_tools < len(actions):
                    name, arguments_data = actions[recent_tools]
            arguments = json.dumps(arguments_data)
            yield await frame({"tool_calls": [{
                "index": 0, "id": f"stress-{name}-{request_id}", "type": "function",
                "function": {"name": name, "arguments": arguments[:7]},
            }]})
            yield await frame({"tool_calls": [{
                "index": 0, "function": {"arguments": arguments[7:19]},
            }]})
            yield await frame({"tool_calls": [{
                "index": 0, "function": {"arguments": arguments[19:]},
            }]})
            yield await frame({}, "tool_calls")
        else:
            yield await frame({"content": "stress "})
            yield await frame({"content": "response"})
            yield await frame({}, "stop")
        yield self.encode(payload, request_id, [], usage={
            "prompt_tokens": 12, "completion_tokens": 4, "total_tokens": 16,
        })
        yield b"data: [DONE]\n\n"

    @staticmethod
    def encode(payload: dict[str, Any], request_id: int, choices: list, **extra: Any) -> bytes:
        chunk = {
            "id": f"stress-{request_id}", "object": "chat.completion.chunk",
            "created": 1, "model": payload["model"], "choices": choices, **extra,
        }
        return f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode("utf-8")
