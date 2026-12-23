from __future__ import annotations

import os
import shutil
import socket
import tempfile
from collections.abc import AsyncIterator, Mapping
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import anyio
from harnessbench.usage_proxy import UsageProxy, register_routes
from inspect_ai.agent import AgentState, SandboxAgentBridge, sandbox_agent_bridge
from inspect_ai.solver import TaskState
from inspect_ai.util import sandbox

from ..harnessbench import HarnessBenchRuntime

_BRIDGE_PORTS: set[int] = set()
_BRIDGE_START_LOCK = anyio.Lock()


@dataclass
class PreparedSample:
    sandbox_root: Path
    workspace: Path
    prompts: list[str]
    runtime: HarnessBenchRuntime | None

    @classmethod
    async def create(cls, state: TaskState) -> PreparedSample:
        result = await sandbox().exec(["pwd"])
        if not result.success:
            raise RuntimeError(f"Cannot resolve Inspect workspace: {result.stderr}")
        sandbox_root = Path(result.stdout.strip()).resolve()
        workspace = (sandbox_root / state.metadata.get("workspace_dir", "")).resolve()
        runtime = None
        if case_dir := state.metadata.get("case_dir"):
            runtime = HarnessBenchRuntime(Path(case_dir), sandbox_root, workspace)
            runtime.prepare()
        return cls(
            sandbox_root=sandbox_root,
            workspace=workspace,
            prompts=[
                str(state.input_text),
                *(str(item) for item in state.metadata.get("followups", [])),
            ],
            runtime=runtime,
        )

    @property
    def environment(self) -> dict[str, str]:
        return {
            "WORKSPACE": str(self.workspace),
            **(self.runtime.variables if self.runtime else {}),
        }

    @asynccontextmanager
    async def recorded_bridge(
        self, state: TaskState, agent: AgentState
    ) -> AsyncIterator[tuple[SandboxAgentBridge, str]]:
        async with local_agent_bridge(agent, port=allocate_bridge_port()) as bridge:
            upstream = f"http://127.0.0.1:{bridge.port}"
            if not self.runtime or not state.metadata.get("process_grading"):
                yield bridge, upstream
                return
            task = self.runtime.task.task_id
            results = Path(os.environ["XBOT_EVAL_RESULTS"])
            root = results / "traces" / task
            root.mkdir(parents=True, exist_ok=True)
            attempt = Path(tempfile.mkdtemp(dir=root))
            state.metadata["trace_dir"] = str(attempt.relative_to(results))
            trace = attempt / "usage-proxy"
            (self.sandbox_root / "usage-proxy").symlink_to(trace, target_is_directory=True)
            routes = trace / "routes.json"
            adapter = os.environ["XBOT_EVAL_ADAPTER"]
            register_routes(
                routes,
                {"/inspect": {"framework": adapter, "provider": "inspect", "upstream": upstream}},
            )
            proxy = UsageProxy(
                routes,
                trace / "requests.jsonl",
                trace / "responses",
                task,
                attempt.name,
                adapter,
            )
            # Only the bridge's placeholder credential crosses this recorder.
            # Server shutdown waits for its poll loop. Keep Inspect's UI responsive.
            stack = ExitStack()
            stack.enter_context(proxy)
            try:
                yield bridge, proxy.base_url + "/inspect"
            finally:
                with anyio.CancelScope(shield=True):
                    await anyio.to_thread.run_sync(stack.close)

    def cleanup(self) -> None:
        if self.runtime:
            self.runtime.cleanup()


def allocate_bridge_port() -> int:
    while True:
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        if port not in _BRIDGE_PORTS:
            _BRIDGE_PORTS.add(port)
            return port


@asynccontextmanager
async def local_agent_bridge(
    state: AgentState,
    *,
    port: int,
) -> AsyncIterator[SandboxAgentBridge]:
    """Start an Inspect bridge without racing its shared local tool install."""

    async with AsyncExitStack() as stack:
        async with _BRIDGE_START_LOCK:
            bridge = await stack.enter_async_context(
                sandbox_agent_bridge(state, sandbox="local", port=port)
            )
        yield bridge


def resolve_provider(provider: Mapping[str, Any]) -> dict[str, Any]:
    """Resolve an llm catalog provider entry to its default model settings.

    The llm plugin tree stores providers as adapter instances: ``protocol`` +
    endpoint + ``default_model`` + a ``models`` catalog.  Evaluation adapters
    consume the flat view of the default model (``provider`` = protocol,
    ``model`` = default model, plus that model's sampling/capacity fields).
    """
    entry = dict(provider)
    protocol = str(entry.get("protocol") or "openai")
    default_model = str(entry.get("default_model") or "")
    selected = None
    for candidate in entry.get("models") or []:
        if isinstance(candidate, Mapping) and candidate.get("model") == default_model:
            selected = dict(candidate)
            break
    if selected is None:
        raise ValueError(f"Provider has no default model {default_model!r} in its models catalog")
    resolved = {
        "provider": protocol,
        "model": selected["model"],
        "base_url": entry.get("base_url"),
        "api_key_env": entry.get("api_key_env"),
        "api_key": entry.get("api_key"),
        "max_context_tokens": selected.get("max_context_tokens", 32_000),
        "max_output_tokens": selected.get("max_output_tokens"),
        "temperature": selected.get("temperature"),
        "reasoning_effort": selected.get("reasoning_effort"),
        "thinking": selected.get("thinking"),
        "input_modalities": selected.get("input_modalities") or ["text"],
    }
    return {key: value for key, value in resolved.items() if value is not None}


def resolve_command(command: str | None, default: str | Path | None) -> str:
    candidate = command or (str(default) if default is not None else "")
    if not candidate:
        raise RuntimeError("Agent executable not found; use --agent-command")
    if Path(candidate).parent != Path("."):
        path = Path(candidate).resolve()
        if path.is_file():
            return str(path)
    elif found := shutil.which(candidate):
        return str(Path(found).resolve())
    raise RuntimeError(f"Agent executable not found: {candidate}")
