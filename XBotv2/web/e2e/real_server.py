"""Disposable XBot HTTP server for the real-browser WebUI smoke test."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from pathlib import Path
from tempfile import TemporaryDirectory
import uvicorn
import yaml
from XBotv2.runtime import open_runtime
from XBotv2.loader.api.contracts import PluginOverlay
from XBotv2.llm.api.contracts import LLM
from XBotv2.core.api.paths import RuntimePaths
from XBotv2.core.api.provider import ModelRequest
from XBotv2.core.api.providers import ProviderCapabilities
from XBotv2.core.api.runtime_logging import runtime_log_context
from XBotv2.llm.impl.mock import MockLLM


class ThreadMock:
    """Keep each thread's scripted replies independent in one real test server."""

    capabilities = ProviderCapabilities(frozenset({"text", "image"}))

    def __init__(self, responses):
        self._threads = defaultdict(lambda: MockLLM(responses, input_modalities=["text", "image"]))

    def astream(self, request: ModelRequest):
        context = runtime_log_context()
        return self._threads[context["session_id"], context["thread_id"]].astream(request)


async def main() -> None:
    with TemporaryDirectory(prefix="xbot-web-e2e-") as temporary:
        root = Path(temporary)
        data_dir = root / "data"
        config_dir = data_dir / "config"
        workspace = root / "workspace"
        config_dir.mkdir(parents=True)
        workspace.mkdir()
        (workspace / "sample.txt").write_text("browser tool result", encoding="utf-8")
        (config_dir / "plugins.yaml").write_text(
            yaml.safe_dump(
                [
                    {
                        "id": "llm",
                        "name": "llm",
                        "config": {
                            "default_provider": "default",
                            "providers": {
                                "default": {
                                    "protocol": "openai",
                                    "base_url": "http://test",
                                    "api_key": "test",
                                    "default_model": "test",
                                    "models": [
                                        {
                                            "model": "test",
                                            "max_context_tokens": 4096,
                                            "max_output_tokens": 1024,
                                            "input_modalities": ["text", "image"],
                                        }
                                    ],
                                }
                            },
                        },
                    },
                    {
                        "id": "config",
                        "name": "config",
                        "config": {
                            "user": {
                                "user_id": "web-e2e",
                                "user_name": "Web E2E",
                                "platform": "web",
                                "session_type": "interactive",
                            }
                        },
                    },
                    {
                        "id": "sandbox",
                        "name": "sandbox",
                        "config": {"enabled": False, "resources": []},
                    },
                ],
                sort_keys=False,
            ),
            encoding="utf-8",
        )

        application = await open_runtime(
            paths=RuntimePaths.from_data_dir(data_dir),
            overrides=PluginOverlay.parse([{"id": "permissions", "config": {"default_decision": "allow"}}, {"id": "session", "config": {
                "provider_name": "default", "workspace_root": str(workspace), "no_plugins": True,
            }}]),
        )
        responses = [
            {
                "tool_calls": [{
                    "id": "browser-read", "name": "read",
                    "args": {"path": str(workspace / "sample.txt")},
                }],
            },
            {
                "content": "A real MockLLM response through the XBot HTTP stream.",
                "reasoning": "I am checking the real transport before replying.",
                "chunks": [
                    {"reasoning": "I am checking the real "},
                    {"reasoning": "transport before replying. "},
                    {"content": "A real MockLLM response "},
                    {"content": "through the XBot HTTP stream."},
                ],
                "chunk_delay_ms": 1500,
                "usage_metadata": {"input_tokens": 12, "output_tokens": 10, "total_tokens": 22},
            },
            {
                "content": "The clipboard image reached the real MockLLM.",
                "chunks": [{"content": "The clipboard image reached "}, {"content": "the real MockLLM."}],
                "chunk_delay_ms": 90,
            },
            {
                "content": "The second real turn stayed aligned with the first.",
                "reasoning": "I am comparing both persisted turns.",
                "chunks": [
                    {"reasoning": "I am comparing both persisted turns. "},
                    {"content": "The second real turn stayed "},
                    {"content": "aligned with the first."},
                ],
                "chunk_delay_ms": 90,
            },
        ]
        llm = application.require(LLM)
        llm.unregister("openai")
        llm.register("openai", lambda *_: ThreadMock(responses))
        server = uvicorn.Server(
            uvicorn.Config(
                application.server,
                host="127.0.0.1",
                port=4097,
                log_level="warning",
            )
        )
        try:
            await server.serve()
        finally:
            await application.close()


if __name__ == "__main__":
    asyncio.run(main())
