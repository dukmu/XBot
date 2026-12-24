"""Exercise the installed example through the real XBot runtime and mock provider."""

import asyncio
from dataclasses import replace
from importlib.metadata import entry_points
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory

from XBotv2.agentloop.api.contracts import AGENT_LOOP, TOOLS
from XBotv2.agentloop.api.events import Events, ModelRequestReady
from XBotv2.agentloop.api.outputs import ExecutionEnded, ToolCompleted
from XBotv2.commands.api.contracts import COMMANDS, EXECUTE_COMMAND, ExecuteCommand
from XBotv2.core.api.parts import TextPart
from XBotv2.core.api.paths import RuntimePaths
from XBotv2.core.api.provider import ProviderSystem, ProviderUser
from XBotv2.core.api.tools import ToolSucceeded
from XBotv2.runtime import open_runtime
from XBotv2.session.api.contracts import SESSIONS, THREAD_EVENTS, OpenSession, OpenThread
from xbot_release_note.api import RELEASE_NOTE_SAVED, ReleaseNoteSaved


SAVED_TEXT = "Fix release notes in the wheel."
SOURCE = "example.release-note"


async def turn(scope, request_id: str) -> list[tuple[str, str]]:
    tools = []
    subscription = scope.require(THREAD_EVENTS).subscribe()
    try:
        async with asyncio.timeout(15):
            await scope.require(AGENT_LOOP).send_message(
                "Save the release note.", request_id, delivery="queue",
            )
            async for frame in subscription:
                if isinstance(frame.event, ToolCompleted):
                    message = frame.event.execution.message
                    assert isinstance(message.outcome, ToolSucceeded), message.outcome
                    content = "".join(
                        part.text for part in message.outcome.output.parts
                        if isinstance(part, TextPart)
                    )
                    tools.append((message.call.name, content))
                if isinstance(frame.event, ExecutionEnded):
                    assert frame.event.execution.status == "completed", frame.event.execution
                    return tools
    finally:
        await subscription.aclose()
    raise AssertionError("The thread closed before completing the turn")


async def verify(base: Path) -> None:
    installed, = entry_points(group="xbot.plugins.v1", name=SOURCE)
    assert installed.value == "xbot_release_note.plugin"
    workspace = base / "workspace"
    workspace.mkdir()
    paths = RuntimePaths.from_data_dir(base / "data")
    paths.config_dir.mkdir(parents=True)
    copyfile(Path(__file__).with_name("plugins.yaml"), paths.config_dir / "plugins.yaml")
    opening = OpenSession(
        session_id="release-note-example", thread_id="main", workspace_root=str(workspace),
        provider_name="mock", mode="new", no_plugins=False, interactive=False,
    )
    root = await open_runtime(paths=paths)
    try:
        scope = await root.require(SESSIONS).open(opening)
        events: list[ReleaseNoteSaved] = []
        root_events: list[ReleaseNoteSaved] = []
        descendant_events: list[ReleaseNoteSaved] = []
        requests: list[ModelRequestReady] = []
        root.on(RELEASE_NOTE_SAVED, root_events.append)
        root.on(RELEASE_NOTE_SAVED, descendant_events.append, descendants=True)
        scope.on(RELEASE_NOTE_SAVED, events.append)
        scope.on(Events.MODEL_REQUEST_READY, requests.append)

        first = await turn(scope, "save-note-first")
        assert [name for name, _ in first] == ["discover_tools", "save_release_note"], first
        assert first[1][1] == "Release note saved."
        assert await turn(scope, "save-note-again") == [
            ("save_release_note", "Release note unchanged.")
        ]
        assert events == [ReleaseNoteSaved(len(SAVED_TEXT))]
        assert descendant_events == events and not root_events
        assert len(requests) == 5
        initial, discovered, after_save, next_turn, after_duplicate = [
            event.request for event in requests
        ]
        assert "save_release_note" not in {tool.name for tool in initial.tools}
        assert initial.tools == discovered.tools
        assert '"name":"save_release_note"' in discovered.messages[-1].parts[0].text
        assert discovered.tools == after_save.tools == next_turn.tools == after_duplicate.tools
        assert all(
            isinstance(request.request.messages[0], ProviderSystem)
            and request.request.messages[0] == initial.messages[0]
            for request in requests
        )
        assert SOURCE in initial.messages[0].parts[0].text
        note = after_save.messages[-1]
        assert isinstance(note, ProviderUser)
        assert f'Saved release note: {len(SAVED_TEXT)} characters.' in note.parts[0].text
        assert SOURCE in note.parts[0].text
        assert SAVED_TEXT not in note.parts[0].text
        history_prefix = after_save.messages
        assert next_turn.messages[:len(history_prefix)] == history_prefix

        child = await root.require(SESSIONS).open_thread(OpenThread(
            session_id=opening.session_id, thread_id="example-child", parent_thread_id="main",
            workspace_root=str(workspace), provider_name="mock", mode="new",
            no_plugins=False, selected_agent="Explorer",
        ))
        assert "save_release_note" not in child.require(TOOLS).registered_names()
        assert child.require(COMMANDS).get("release-note") is None

        disabled = await root.require(SESSIONS).open(replace(
            opening, session_id="disabled-release-note", no_plugins=True,
            plugin_configs={"llm": {"providers": {"mock": {"models": [{
                "model": "mock", "max_output_tokens": 4096,
                "mock_responses": [{"content": "Plain reply."}],
            }]}}}},
        ))
        assert "save_release_note" not in disabled.require(TOOLS).registered_names()
        assert disabled.require(COMMANDS).get("release-note") is None
        disabled_requests: list[ModelRequestReady] = []
        disabled.on(Events.MODEL_REQUEST_READY, disabled_requests.append)
        assert await turn(disabled, "disabled-request") == []
        disabled_request, = disabled_requests
        assert all(SOURCE not in part.text for part in disabled_request.request.messages[0].parts)
        fork_id = await root.require(SESSIONS).fork_session(opening.session_id)
    finally:
        await root.close()

    root = await open_runtime(paths=paths)
    try:
        for session_id in (opening.session_id, fork_id):
            scope = await root.require(SESSIONS).open(replace(
                opening, session_id=session_id, mode="resume",
            ))
            result = await scope.require(AGENT_LOOP).invoke(
                EXECUTE_COMMAND, ExecuteCommand("release-note", "server", "", True),
            )
            assert result.status == "ok" and result.message == SAVED_TEXT
    finally:
        await root.close()


if __name__ == "__main__":
    with TemporaryDirectory(prefix="xbot-release-note-") as temporary:
        asyncio.run(verify(Path(temporary)))
    print("Verified tool discovery, execution, events, request stability and restart.")
