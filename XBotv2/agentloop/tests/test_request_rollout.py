import asyncio
from uuid import uuid4

from scripts.request_prefix import diagnose, read_events

from XBotv2.agentloop.api.contracts import AGENT_LOOP
from XBotv2.agentloop.api.events import Events, ReplaceRequest
from XBotv2.agentloop.api.rollout import (
    HistorySpan, InputPromoted, LiteralContext, LiteralSpan, RequestStarted, RolloutBatch,
)
from XBotv2.agentloop.api.state import LOOP_STATE
from XBotv2.agentloop.impl.rollout_replay import replay_requests
from XBotv2.core.api.messages import CompactionSummaryMessage
from XBotv2.core.api.parts import TextPart
from XBotv2.core.api.paths import RuntimePaths
from XBotv2.core.api.provider import ProviderSystem, ProviderUser
from XBotv2.llm.impl.mock import MockLLM
from XBotv2.tests.runtime import thread_scope


async def send(scope, text):
    loop = scope.require(AGENT_LOOP)
    await loop.send_message(text, uuid4().hex)
    async with asyncio.timeout(8):
        while loop.busy:
            await asyncio.sleep(0.005)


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
        {"tool_calls": [{"id": "disclose", "name": "discover_tools", "args": {"query": "skill"}}]},
        {"content": "skill disclosed"},
        {"content": "changed request"},
        {"content": "reused request context"},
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
        assert prefix.count(b"stable message 0") == 1
        assert prefix.count(b'"kind":"input_promoted"') == 4
        assert b"stable message 0" not in b"\n".join(
            line for line in prefix.splitlines() if b'"kind":"request_started"' in line
        )

        await send(scope, "Find the rollout probe")
        assert "skill" not in {tool.name for tool in model.request_history[4].tools}
        assert model.request_history[4].tools == model.request_history[5].tools
        assert '"name":"skill"' in model.request_history[5].messages[-1].parts[0].text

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
        await send(scope, "Reuse the request note")
        remove()
        await scope.require(LOOP_STATE).history.replace_range(
            0, 4, [CompactionSummaryMessage(id="summary", summary="Four entries summarized")],
            operation="compact:example", preserve_transcript=True,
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
    assert len(model.request_history) == 11
    assert any(isinstance(event, InputPromoted) for event in events)
    assert tuple(request for _, request in replay_requests(events)) == model.request_history
    changed, repeated = [event for event in events if isinstance(event, RequestStarted)][6:8]
    literals = [component.message for component in changed.context if isinstance(component, LiteralContext)]
    assert recorded.count(b"One request note") == 1
    assert any(isinstance(component, LiteralSpan) for component in repeated.context)
    assert literals == [ProviderUser(parts=(TextPart(text="One request note"),))]
    assert sum(isinstance(component, HistorySpan) for component in changed.context) == 2

    reports = list(diagnose(read_events(log)))
    assert len(reports) == len(model.request_history)
    assert all(row["status"] == "completed" for row in reports)
    assert reports[0]["changes"] == ["initial"]
    assert all(not row["changes"] for row in reports[1:5])
    assert not reports[5]["changes"]
    assert {"model_route", "system", "body_reordered_or_replaced"} <= set(reports[6]["changes"])
    assert not reports[7]["changes"]
    assert "compaction" in reports[8]["changes"]
    assert not reports[-1]["changes"]
    assert "One request note" not in str(reports)


async def test_context_updates_append_once_across_steps_turns_and_reopen(tmp_path):
    from XBotv2.agentloop.api.context_events import CONTEXT_COMPONENTS_BUILT

    paths = RuntimePaths.from_data_dir(tmp_path / "data")
    model = MockLLM([
        {"tool_calls": [{"id": "search", "name": "discover_tools", "args": {}}]},
        *({"content": "ok"} for _ in range(6)),
    ])
    current = "version one"

    def contribute(context):
        context.append("example.status", current)

    for mode in ("new", "resume"):
        scope = await thread_scope(
            paths=paths, session_id="updates", mode=mode, llm_override=model,
            extra_plugins=[{"id": "caption", "config": {"auto": False}}],
        )
        try:
            scope.on(CONTEXT_COMPONENTS_BUILT, contribute)
            await send(scope, "Check")
            if mode == "resume":
                current = "version two"
                await send(scope, "Update")
                current = ""
                await send(scope, "Clear")
                await send(scope, "Check again")
        finally:
            await scope.root.close()

    requests = model.request_history
    assert len(requests) == 6
    for before, after in zip(requests, requests[1:]):
        assert before.tools == after.tools
        assert after.messages[:len(before.messages)] == before.messages
    notes = [p.text for m in requests[-1].messages for p in m.parts
             if isinstance(p, TextPart) and "example.status" in p.text]
    assert len(notes) == 3
    assert "version one" in notes[0] and "version two" in notes[1] and "no longer" in notes[2]
    log = paths.session("updates").thread("main").rollout_file
    assert log.read_bytes().count(b"version one") == 1
    assert tuple(req for _, req in replay_requests(read_events(log))) == requests
