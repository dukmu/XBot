import asyncio
from uuid import uuid4

from XBotv2.agentloop.api.context import BuiltContext, HistoryComponent
from XBotv2.agentloop.api.contracts import AGENT_LOOP
from XBotv2.agentloop.api.events import Events, ReplaceRequest
from XBotv2.agentloop.api.rollout import (
    HistoryEdited, HistorySpan, MessagesCommitted, RequestHeaderChanged, RequestStarted,
    RolloutBatch, SystemPromptChanged,
)
from XBotv2.agentloop.api.state import LOOP_STATE
from XBotv2.agentloop.impl.context_builder import ContextBuilder
from XBotv2.core.api.messages import CompactionSummaryMessage
from XBotv2.core.api.parts import TextPart
from XBotv2.core.api.paths import RuntimePaths
from XBotv2.core.api.provider import ModelRequest, ProviderSystem, ProviderUser
from XBotv2.llm.impl.mock import MockLLM
from XBotv2.tests.runtime import thread_scope


async def send(scope, text):
    loop = scope.require(AGENT_LOOP)
    await loop.send_message(text, uuid4().hex)
    async with asyncio.timeout(8):
        while loop.busy:
            await asyncio.sleep(0.005)


def replay(events):
    history = []
    system = ()
    header = None
    for event in events:
        match event:
            case MessagesCommitted():
                history.extend(event.messages)
            case HistoryEdited():
                first = next(i for i, message in enumerate(history) if message.id == event.source_ids[0])
                stop = first + len(event.source_ids)
                assert tuple(message.id for message in history[first:stop]) == event.source_ids
                history[first:stop] = event.messages
            case RequestHeaderChanged():
                header = event
            case SystemPromptChanged(message=message):
                system = (message,) if message is not None else ()
            case RequestStarted():
                assert header is not None
                messages = list(system)
                for component in event.context:
                    if isinstance(component, HistorySpan):
                        messages.extend(ContextBuilder.messages_from_components(BuiltContext([
                            HistoryComponent(message) for message in history[component.start:component.stop]
                        ])))
                    else:
                        messages.append(component.message)
                yield ModelRequest(messages=tuple(messages), tools=header.tools, selection=header.selection)


async def test_request_rollout_records_changes_and_replays_actual_requests(tmp_path):
    paths = RuntimePaths.from_data_dir(tmp_path / "data")
    workspace = tmp_path / "workspace"
    skill = workspace / ".agents" / "skills" / "rollout-probe"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: rollout-probe\ndescription: A tool schema for the rollout probe.\n---\nReview.\n",
        encoding="utf-8",
    )
    model = MockLLM([
        *({"content": "done"} for _ in range(4)),
        {"tool_calls": [{"id": "disclose", "name": "discover_tools", "args": {"query": "rollout-probe"}}]},
        {"content": "skill disclosed"},
        {"content": "changed request"},
        {"content": "after compact"},
        {"content": "after resume"},
        {"content": "after second resume"},
    ])
    scope = await thread_scope(
        paths=paths, session_id="rollout", workspace_root=workspace, llm_override=model,
        extra_plugins=[
            {"id": "caption", "config": {"auto": False}},
            {"id": "permissions", "config": {"default_decision": "allow", "rules": []}},
        ],
    )
    log = paths.session("rollout").thread("main").rollout_file
    try:
        for index in range(4):
            await send(scope, f"stable message {index}")
        assert model.request_history[0].messages[1] is model.request_history[3].messages[1]
        prefix = log.read_bytes()
        assert prefix.count(b'"kind":"request_header_changed"') == 1
        assert prefix.count(b'"kind":"system_prompt_changed"') == 1
        assert b"stable message 0" not in b"\n".join(
            line for line in prefix.splitlines() if b'"kind":"request_started"' in line
        )

        await send(scope, "Find the rollout probe")
        assert "rollout-probe" not in {tool.name for tool in model.request_history[4].tools}
        assert "rollout-probe" in {tool.name for tool in model.request_history[5].tools}

        async def replace_request(event):
            request = event.request
            messages = tuple(message.model_copy(deep=True) for message in request.messages[1:])
            return ReplaceRequest(request.model_copy(update={
                "selection": request.selection.model_copy(update={
                    "route": request.selection.route.model_copy(update={"model": "rollout-variant"}),
                }),
                "messages": (
                    ProviderSystem(parts=(TextPart(text="Changed instructions"),)),
                    *messages[:2],
                    ProviderUser(parts=(TextPart(text="One request note"),)),
                    *messages[2:],
                ),
            }))

        remove = scope.on(Events.BEFORE_MODEL_REQUEST, replace_request, prepend=True)
        await send(scope, "Use the changed request")
        remove()
        await scope.require(LOOP_STATE).history.replace_range(
            0, 4, [CompactionSummaryMessage(id="summary", summary="Four entries summarized")],
            operation="compact", preserve_transcript=True,
        )
        await send(scope, "After compaction")
    finally:
        await scope.root.close()

    for index in (1, 2):
        before_resume = log.read_bytes()
        scope = await thread_scope(paths=paths, session_id="rollout", llm_override=model, mode="resume")
        try:
            await send(scope, f"After reopening {index}")
        finally:
            await scope.root.close()
        recorded = log.read_bytes()
        assert recorded.startswith(before_resume)

    tail = recorded[len(before_resume):]
    assert b'"kind":"request_header_changed"' not in tail
    assert b'"kind":"system_prompt_changed"' not in tail
    assert b'"kind":"model_requested"' not in recorded
    events = [event for line in recorded.splitlines() for event in RolloutBatch.model_validate_json(line).events]
    assert len(model.request_history) == 10
    assert tuple(replay(events)) == model.request_history
    changed = [event for event in events if isinstance(event, RequestStarted)][6]
    literals = [component.message for component in changed.context if not isinstance(component, HistorySpan)]
    assert literals == [ProviderUser(parts=(TextPart(text="One request note"),))]
    assert sum(isinstance(component, HistorySpan) for component in changed.context) == 2
