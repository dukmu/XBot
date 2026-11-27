"""The hosted Python core works from the same session API as the product."""

import asyncio
import sys
import textwrap

import pytest
import yaml
from XBotv2.agentloop.api.contracts import AGENT_LOOP
from XBotv2.agentloop.api.storage import ARCHIVE
from XBotv2.core.api.artifacts import ArtifactKind
from XBotv2.core.api.paths import RuntimePaths
from XBotv2.llm.impl.mock import MockLLM
from XBotv2.loader.api.contracts import PluginTree
from XBotv2.loader.api.tree import DEFAULT_TREE
from XBotv2.runtime import CORE_PLUGINS, open_runtime
from XBotv2.session.api.contracts import SESSIONS, OpenSession


async def _send(thread, content, input_id):
    loop = thread.require(AGENT_LOOP)
    await loop.send_message(content, input_id)
    async with asyncio.timeout(5):
        while loop.busy:
            await asyncio.sleep(0.01)


@pytest.mark.parametrize(
    ("core_only", "no_plugins", "expected"),
    [(False, False, True), (False, True, False), (True, False, False)],
)
async def test_workspace_instructions_respect_runtime_profiles(tmp_path, core_only, no_plugins, expected):
    (tmp_path / "AGENTS.md").write_text("Workspace profile marker.", encoding="utf-8")
    root = await open_runtime(
        paths=RuntimePaths.from_data_dir(tmp_path / "data"), core_only=core_only,
    )
    provider = MockLLM(responses=[{"content": "fixture"}] * 3)
    try:
        thread = await root.require(SESSIONS).open(OpenSession(
            "instructions", "main", str(tmp_path), "mock", "new", no_plugins,
            model_override=provider,
        ))
        await _send(thread, "hello", "fixture")
        main_request = provider.request_history[-1]
        system = main_request.messages[0].parts[0].text
        assert ("Workspace profile marker." in system) is expected
    finally:
        await root.close()


async def test_embedded_media_access_is_configured_through_thread_hooks(tmp_path, monkeypatch):
    import base64
    from types import SimpleNamespace
    import httpx

    from XBotv2.agentloop.api.contracts import TOOLS
    from XBotv2.core.api.tools import ToolCall, ToolFailed, ToolSucceeded
    from XBotv2.coretools.api.execution import CHECK_NETWORK_ACCESS
    from XBotv2.coretools.impl import filesystem

    payload = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9Y9ZQmcAAAAASUVORK5CYII="
    )
    fetched = []

    def response(request):
        fetched.append(str(request.url))
        return httpx.Response(200, content=payload, headers={"content-type": "image/png"})

    monkeypatch.setattr(
        filesystem,
        "httpx",
        SimpleNamespace(
            AsyncClient=lambda **kwargs: httpx.AsyncClient(
                transport=httpx.MockTransport(response), **kwargs
            ),
        ),
    )
    root = await open_runtime(paths=RuntimePaths.from_data_dir(tmp_path / "data"), core_only=True)
    try:
        thread = await root.require(SESSIONS).open(
            OpenSession(
                "network-policy",
                "main",
                str(tmp_path),
                "mock",
                "new",
                True,
                interactive=False,
            )
        )
        tools = thread.require(TOOLS)
        url = "https://example.com/cat.png"

        async def fetch(call_id):
            [record] = await tools.execute_all(
                [ToolCall(id=call_id, name="read", args={"path": "", "mode": "media", "url": url})]
            )
            return record.message.outcome

        assert isinstance(await fetch("default"), ToolFailed)
        assert not fetched
        thread.on(CHECK_NETWORK_ACCESS, lambda access: access.allow())
        assert isinstance(await fetch("allowed"), ToolSucceeded)
        assert fetched == [url]
        thread.on(CHECK_NETWORK_ACCESS, lambda access: access.deny("Denied by thread policy"))
        denied = await fetch("denied")
        assert isinstance(denied, ToolFailed) and denied.error.code == "network_disabled"
        assert fetched == [url]
    finally:
        await root.close()


@pytest.mark.parametrize("with_usage", (False, True))
async def test_core_runtime_reads_tools_and_reopens_durable_thread(tmp_path, with_usage):
    paths = RuntimePaths.from_data_dir(tmp_path / "data")
    workspace = tmp_path / "work"
    workspace.mkdir()
    if with_usage:
        enabled = {*CORE_PLUGINS, "usage"}
        paths.config_dir.mkdir(parents=True)
        disabled = [
            {"id": entry.id, "disabled": True}
            for entry in PluginTree.from_yaml(DEFAULT_TREE).entries
            if entry.id not in enabled
        ]
        (paths.config_dir / "plugins.yaml").write_text(yaml.safe_dump(disabled), encoding="utf-8")
    (workspace / "note.txt").write_text("workspace marker", encoding="utf-8")
    model = MockLLM(
        [
            {"tool_calls": [{"id": "read-note", "name": "read", "args": {"path": "note.txt"}}]},
            {
                "content": "Read complete.",
                "usage_metadata": {"input_tokens": 9, "output_tokens": 4},
            },
        ]
    )
    root = await open_runtime(paths=paths, core_only=not with_usage)
    try:
        thread = await root.require(SESSIONS).open(
            OpenSession(
                session_id="embedded",
                thread_id="main",
                mode="new",
                no_plugins=False,
                workspace_root=str(workspace),
                provider_name="mock",
                model_override=model,
                interactive=False,
            )
        )
        await _send(thread, "Read note.txt", "input-1")
        archive = root.require(ARCHIVE)
        execution = await archive.execution_for_input("embedded", "main", "input-1")
        assert execution.status == "completed"
        messages = await archive.surface("embedded", "main")
        assert any(
            part.text.find("workspace marker") >= 0
            for message in messages
            if message.kind == "tool"
            for part in message.outcome.output.parts
        )
        ref = await thread.artifacts.put(
            ArtifactKind.ATTACHMENT, b"saved attachment", media_type="text/plain", name="notes.txt"
        )

        async def rejected_data():
            yield b"discarded attachment"

        with pytest.raises(ValueError, match="rejected"):
            async with thread.artifacts.prepare_stream(
                ArtifactKind.ATTACHMENT, rejected_data()
            ) as rejected:
                raise ValueError("rejected")
        assert not await thread.artifacts.exists(rejected)
        assert not paths.session("embedded").thread("main").artifact_file(rejected.id).exists()
    finally:
        await root.close()

    reopened = await open_runtime(paths=paths, core_only=not with_usage)
    try:
        archive = reopened.require(ARCHIVE)
        assert await archive.execution_for_input("embedded", "main", "input-1") == execution
        page = await archive.message_page("embedded", "main", limit=2)
        assert page.items[-1].id == execution.final_message_id
        payload = await archive.artifact("embedded", "main", ref.id, offset=6)
        assert b"".join([chunk async for chunk in payload.content]) == b"attachment"
        if with_usage:
            from XBotv2.usage.api.service import USAGE_ARCHIVE

            usage = await reopened.require(USAGE_ARCHIVE).read("embedded", "main")
            assert usage.total_counters.output == 4
            assert usage.latest_turn_observation is not None
        else:
            assert not reopened.has("usage_archive")
        thread = await reopened.require(SESSIONS).open(
            OpenSession(
                session_id="embedded",
                thread_id="main",
                mode="resume",
                no_plugins=False,
                workspace_root=None,
                provider_name=None,
                model_override=MockLLM([{"content": "Continued."}]),
                interactive=False,
            )
        )
        await _send(thread, "Continue", "input-2")
        result = await archive.execution_for_input("embedded", "main", "input-2")
        assert result.status == "completed"
        assert await archive.turn_count("embedded", "main") == 2
    finally:
        await reopened.close()


@pytest.mark.parametrize("projected", (False, True))
async def test_reopen_after_process_exit_recovers_interrupted_input(tmp_path, projected):
    from XBotv2.agentloop.api.protocol import ReadRecoveryDraft
    from XBotv2.agentloop.impl.client_http import InputOperations, WaitInputRequest
    from XBotv2.protocol.api.models import OperationThreadScope

    data = tmp_path / "data"
    workspace = tmp_path / "work"
    workspace.mkdir()
    message = "Please recover this" if not projected else "保留原稿 " * 12000
    producer = textwrap.dedent("""
        import asyncio
        import os
        import sys

        from XBotv2.agentloop.api.contracts import AGENT_LOOP
        from XBotv2.agentloop.api.storage import ARCHIVE
        from XBotv2.core.api.paths import RuntimePaths
        from XBotv2.llm.impl.mock import MockLLM
        from XBotv2.runtime import open_runtime
        from XBotv2.session.api.contracts import SESSIONS, OpenSession

        async def run():
            projected = sys.argv[3] == "long"
            message = "保留原稿 " * 12000 if projected else "Please recover this"
            root = await open_runtime(paths=RuntimePaths.from_data_dir(sys.argv[1]), core_only=not projected)
            model = MockLLM([{"content": "never delivered", "chunks": ["later"], "chunk_delay_ms": 30000}])
            thread = await root.require(SESSIONS).open(OpenSession(
                "interrupted", "main", sys.argv[2], "mock", "new", True,
                model_override=model, interactive=False,
            ))
            await thread.require(AGENT_LOOP).send_message(message, "input-1")
            async with asyncio.timeout(5):
                while not model.call_count:
                    await asyncio.sleep(0.01)
            archive = root.require(ARCHIVE)
            item, state = await archive.input_for_id("interrupted", "main", "input-1")
            assert state.status == "consumed"
            assert (item.input.content != message) == projected
            os._exit(0)

        asyncio.run(run())
    """)
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        producer,
        str(data),
        str(workspace),
        "long" if projected else "short",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(15):
            _, stderr = await child.communicate()
        assert child.returncode == 0, stderr.decode()
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()

    reopened = await open_runtime(paths=RuntimePaths.from_data_dir(data), core_only=not projected)
    try:
        sessions = reopened.require(SESSIONS)
        await sessions.open(
            OpenSession(
                "interrupted",
                "main",
                None,
                None,
                "resume",
                True,
                interactive=False,
            )
        )
        owner = InputOperations(sessions, reopened.require(ARCHIVE))
        scope = OperationThreadScope(session_id="interrupted", thread_id="main")
        completion = await owner.wait(
            WaitInputRequest(
                scope=scope,
                message_id="input-1",
                timeout_seconds=1,
            )
        )
        assert completion.error.code == "execution_interrupted"
        listing = await owner.list_recovery(scope)
        assert [draft.preview for draft in listing.items] == [message[:160]]
        draft = await owner.read_recovery(ReadRecoveryDraft(scope=scope, message_id="input-1"))
        assert draft.content == message
    finally:
        await reopened.close()
