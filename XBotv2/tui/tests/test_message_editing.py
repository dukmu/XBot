from XBotv2.agentloop.api.models import PendingInputData
from XBotv2.core.api.domain import InboxTarget
from XBotv2.session.api.records import DisplayBodyPage
from XBotv2.tui.impl.view.composer import Composer
from XBotv2.tui.tests.factories import ScriptedBackend, history_page, human_record, snapshot, tui_app


async def pause(pilot):
    await pilot.pause()
    await pilot.app.controller.flush()
    await pilot.pause()


async def test_queue_edit_saves_and_cancel_restores_draft():
    item = PendingInputData(message_id="q", content="original", target=InboxTarget.NEXT_TURN)
    backend = ScriptedBackend(session=snapshot(pending_inputs=(item,)))
    calls = []
    async def update(*args, **kwargs):
        calls.append((args, kwargs))
    backend.update_pending_input = update
    app = tui_app(backend)
    async with app.run_test(size=(100, 30)) as pilot:
        await pause(pilot)
        composer = app.query_one(Composer)
        composer.load_text("draft")
        await pilot.press("ctrl+q", "enter")
        await pause(pilot)
        await pilot.press("down", "enter")
        await pause(pilot)
        assert composer.text == "original"
        composer.load_text("changed")
        await pilot.press("escape")
        assert composer.text == "draft"
        assert not calls
        await pilot.press("ctrl+q", "enter")
        await pause(pilot)
        await pilot.press("down", "enter")
        await pause(pilot)
        composer.load_text("updated")
        await pilot.press("enter")
        await pause(pilot)
        assert calls[0][1] == {"action": "edit", "content": "updated"}
        assert composer.text == "draft"


async def test_recall_reads_complete_message_body():
    content = "abc" * 500
    backend = ScriptedBackend(session=snapshot(history=[human_record("u1", content)]))
    async def body(session, thread, message, *, field, offset=0, limit=4096):
        return DisplayBodyPage(content=content[offset:], offset=offset, total=len(content), next_offset=None)
    backend.read_display_body = body
    app = tui_app(backend)
    async with app.run_test(size=(100, 30)) as pilot:
        await pause(pilot)
        await pilot.press("up")
        await pause(pilot)
        assert app.query_one(Composer).text == content
        assert not backend.sent


async def test_input_history_walks_messages_and_commands_and_restores_the_draft():
    backend = ScriptedBackend()
    app = tui_app(backend)
    async with app.run_test(size=(100, 30)) as pilot:
        await pause(pilot)
        composer = app.query_one(Composer)
        composer.load_text("/help status")
        await pilot.press("enter")
        await pause(pilot)
        composer.load_text("a message\nwith two lines")
        await pilot.press("enter")
        await pause(pilot)
        composer.load_text("draft")

        for key, expected in (
            ("up", "a message\nwith two lines"), ("up", "/help status"),
            ("down", "a message\nwith two lines"), ("down", "draft"),
        ):
            await pilot.press(key)
            await pause(pilot)
            assert composer.text == expected
        assert [message["content"] for message in backend.sent] == ["a message\nwith two lines"]


async def test_recalled_conversation_text_does_not_execute_a_slash_command():
    backend = ScriptedBackend(session=snapshot(history=[human_record("u1", "/status")]))
    app = tui_app(backend)
    async with app.run_test(size=(100, 30)) as pilot:
        await pause(pilot)
        composer = app.query_one(Composer)
        await pilot.press("up")
        await pause(pilot)
        assert composer.text == "/status"
        await pilot.press("enter")
        await pause(pilot)
        assert backend.sent[0]["content"] == "/status"


async def test_failed_queue_edit_preserves_text_and_original_draft():
    item = PendingInputData(message_id="q", content="original", target=InboxTarget.NEXT_TURN)
    backend = ScriptedBackend(session=snapshot(pending_inputs=(item,)))
    async def update(*args, **kwargs):
        raise RuntimeError("already claimed")
    backend.update_pending_input = update
    app = tui_app(backend)
    async with app.run_test(size=(100, 30)) as pilot:
        await pause(pilot)
        composer = app.query_one(Composer)
        composer.load_text("draft")
        await pilot.press("ctrl+q", "enter")
        await pause(pilot)
        await pilot.press("down", "enter")
        await pause(pilot)
        composer.load_text("my edit")
        await pilot.press("enter")
        await pause(pilot)
        assert composer.text == "my edit"
        await pilot.press("escape")
        assert composer.text == "draft"


async def test_queue_with_unidentified_artifacts_cannot_be_edited():
    item = PendingInputData(message_id="q", content="preview", target=InboxTarget.NEXT_TURN, artifact_count=1)
    backend = ScriptedBackend(session=snapshot(pending_inputs=(item,)))
    app = tui_app(backend)
    async with app.run_test(size=(100, 30)) as pilot:
        await pause(pilot)
        composer = app.query_one(Composer)
        composer.load_text("draft")
        await pilot.press("ctrl+q", "enter")
        await pause(pilot)
        await pilot.press("down", "enter")
        await pause(pilot)
        assert composer.text == "draft"
        assert app._queue_edit is None


async def test_recall_reads_externalized_original():
    from XBotv2.core.api.artifacts import ArtifactKind, ArtifactRef

    ref = ArtifactRef(id="context/original.txt", name="original-user-input.txt", kind=ArtifactKind.CONTEXT)
    message = human_record("u1", "externalized preview").model_copy(update={"artifacts": (ref,)})
    backend = ScriptedBackend(session=snapshot(history=[message]))
    reads = []
    async def read_artifact(session, thread, artifact_id):
        reads.append(artifact_id)
        return "complete 原文".encode("utf-8")
    backend.read_artifact = read_artifact
    app = tui_app(backend)
    async with app.run_test(size=(100, 30)) as pilot:
        await pause(pilot)
        await pilot.press("up")
        await pause(pilot)
        assert app.query_one(Composer).text == "complete 原文"
        assert reads == [ref.id]


async def test_editing_hint_is_persistent_and_preserves_attached_draft_image():
    from XBotv2.agentloop.api.models import MediaInput

    item = PendingInputData(message_id="q", content="original", target=InboxTarget.NEXT_TURN)
    backend = ScriptedBackend(session=snapshot(pending_inputs=(item,)))
    calls = []
    async def update(*args, **kwargs):
        calls.append(kwargs)
    backend.update_pending_input = update
    app = tui_app(backend)
    async with app.run_test(size=(80, 24)) as pilot:
        await pause(pilot)
        composer = app.query_one(Composer)
        image = MediaInput(data="abc", media_type="image/png", name="x.png")
        app.controller.attach(image)
        composer.load_text("draft")
        await pilot.press("ctrl+q", "enter")
        await pause(pilot)
        await pilot.press("down", "enter")
        await pause(pilot)
        assert "Editing queued input" in composer.hint_text
        assert not composer.input.may_submit_empty
        app.controller._invalidate()
        await pause(pilot)
        assert "Editing queued input" in composer.hint_text
        composer.load_text("edit")
        await pilot.press("enter")
        await pause(pilot)
        assert calls == [{"action": "edit", "content": "edit"}]
        assert composer.text == "draft"
        assert app.controller.attachments == (image,)
        assert "Editing queued input" not in composer.hint_text




async def test_up_after_restart_loads_earlier_inputs_and_commands_without_scrolling(tmp_path):
    path = tmp_path / "history.json"
    app = tui_app(ScriptedBackend(), history_path=path, new_input_id=lambda: "u1")
    async with app.run_test(size=(100, 30)) as pilot:
        await pause(pilot)
        for text in ("/help status", "the original request", "/help"):
            app.query_one(Composer).load_text(text)
            await pilot.press("enter")
            await pause(pilot)
    assert "the original request" not in path.read_text()
    backend = ScriptedBackend(
        session=snapshot(history_cursor="older"),
        pages=[history_page(older_cursor="first"), history_page(human_record("u1", "the original request"))],
    )
    reopened = tui_app(backend, history_path=path)
    async with reopened.run_test(size=(100, 30)) as pilot:
        await pause(pilot)
        composer = reopened.query_one(Composer)
        composer.load_text("draft")
        before = reopened.controller.state.timeline.ids()
        for key, expected in (
            ("up", "/help"), ("up", "the original request"), ("up", "/help status"),
            ("down", "the original request"), ("down", "/help"), ("down", "draft"),
        ):
            await pilot.press(key)
            await pause(pilot)
            assert composer.text == expected
        assert reopened.controller.state.timeline.ids() == before
        assert not backend.sent
