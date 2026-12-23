"""The settings client edits resources without knowing their owners."""
from __future__ import annotations

import copy

import pytest
from textual.app import App, ComposeResult
from textual.widgets import Button, Checkbox, Input, OptionList, Select, Static, TextArea

from XBotv2.client import XBotClientError
from XBotv2.protocol.api.models import ErrorResponse
from XBotv2.config.api.resources import ConfigurationCatalog, ConfigurationDocument, ConfigurationResource
from XBotv2.tui.impl.view.settings import SettingsPanel


class Backend:
    def __init__(self):
        self.catalog = ConfigurationCatalog(resources=(
            ConfigurationResource(id="new:one", title="First resource", scopes=("global", "workspace"), format="json", description="Applies on reload"),
            ConfigurationResource(id="new:two", title="Second resource", scopes=("session",), format="markdown", description="Applies immediately"),
        ))
        self.documents = {
            ("new:one", "global"): ConfigurationDocument(id="new:one", scope="global", revision="r1", content={"active": True, "count": 2, "extra": {"keep": True}}, config_schema={"type": "object", "properties": {"active": {"type": "boolean"}, "count": {"type": "integer"}, "items": {"type": "array", "items": {"type": "string"}}}}),
            ("new:one", "workspace"): ConfigurationDocument(id="new:one", scope="workspace", revision="r2", content={"count": 3}, config_schema={"type": "object", "properties": {"count": {"type": "integer"}}}),
            ("new:two", "session"): ConfigurationDocument(id="new:two", scope="session", revision="r3", content="original"),
        }
        self.calls = []
        self.conflict = False
        self.error = False

    async def read(self, resource_id, *, scope):
        self.calls.append(("read", resource_id, scope))
        return self.documents[(resource_id, scope)].model_copy(deep=True)

    async def save(self, document):
        self.calls.append(("save", document.id, document.scope, copy.deepcopy(document.content), document.revision))
        if self.conflict:
            raise XBotClientError(409, ErrorResponse(code="configuration_conflict", message="stale"))
        if self.error:
            raise ValueError("invalid content")
        updated = document.model_copy(update={"revision": "new"}, deep=True)
        self.documents[(document.id, document.scope)] = updated
        return updated


class Harness(App):
    def __init__(self, backend, *, read_only=False):
        super().__init__()
        self.panel = SettingsPanel(backend.catalog, read=backend.read, save=backend.save, read_only=read_only)
        self.result = []
        self.panel.on_result = self.result.append

    def compose(self) -> ComposeResult:
        yield Static("Conversation")
        yield self.panel


async def test_find_literals_in_the_unsaved_yaml_and_keep_the_exact_edit_position():
    backend = Backend()
    resource = ConfigurationResource(
        id="config:overlay", title="Plugin overlay", scopes=("global",), format="yaml"
    )
    backend.catalog = ConfigurationCatalog(resources=(resource,))
    backend.documents[(resource.id, "global")] = ConfigurationDocument(
        id=resource.id, scope="global", revision="r1", content="plugins: []\n"
    )
    app = Harness(backend)
    async with app.run_test(size=(75, 25)) as pilot:
        await pilot.pause()
        editor = app.query_one("#settings-text", TextArea)
        draft = "# 中文 待查[1]\nplugins: [ {id: '待查[1]'}\n"
        editor.load_text(draft)
        editor.focus()
        await pilot.press("ctrl+f")
        app.query_one("#settings-find", Input).value = "待查[1]"
        await pilot.pause()
        await pilot.press("enter")
        assert editor.cursor_location == (0, 5)
        await pilot.press("enter")
        assert editor.cursor_location == (1, 17)
        await pilot.press("enter")
        assert editor.cursor_location == (0, 5)
        await pilot.press("up")
        assert editor.cursor_location == (1, 17)
        await pilot.press("escape")
        assert not app.query("#settings-find")
        assert app.focused is editor
        assert editor.text == draft
        assert backend.calls == [("read", resource.id, "global")]


async def test_yaml_nodes_follow_the_unsaved_source_and_jump_to_the_key():
    backend = Backend()
    backend.catalog = ConfigurationCatalog(
        resources=(
            ConfigurationResource(
                id="config:overlay", title="Plugin overlay", scopes=("global",), format="yaml"
            ),
            *backend.catalog.resources,
        )
    )
    backend.documents[("config:overlay", "global")] = ConfigurationDocument(
        id="config:overlay",
        scope="global",
        revision="r1",
        content="plugins: []\n",
    )
    app = Harness(backend)
    async with app.run_test(size=(75, 25)) as pilot:
        await pilot.pause()
        editor = app.query_one("#settings-text", TextArea)
        draft = "# keep this comment\nplugins: [{名: true, endpoint: 'draft'}]\n"
        editor.load_text(draft)
        editor.focus()
        await pilot.press("ctrl+o")
        await pilot.pause()
        listing = app.query_one("#settings-outline", OptionList)
        listing.highlighted = 3
        await pilot.press("enter")
        await pilot.pause()
        editor = app.query_one("#settings-text", TextArea)
        assert editor.text == draft
        assert editor.cursor_location == (1, draft.splitlines()[1].index("endpoint"))
        assert backend.calls == [("read", "config:overlay", "global")]

        await pilot.press("ctrl+o")
        await pilot.pause()
        app.query_one("#settings-outline", OptionList).highlighted = 3
        await pilot.press("e")
        await pilot.pause()
        field = app.query_one("#settings-scalar-input", Input)
        assert field.value == "'draft'"
        field.value = "bare, outside: true"
        await pilot.press("enter")
        await pilot.pause()
        assert editor.text == draft
        assert field.has_focus
        field.value = "'新值, # same scalar'"
        await pilot.press("enter")
        await pilot.pause()
        updated = draft.replace("'draft'", "'新值, # same scalar'")
        assert editor.text == updated
        assert backend.calls == [("read", "config:overlay", "global")]
        await pilot.press("ctrl+s")
        await pilot.pause()
        assert backend.calls[-1] == ("save", "config:overlay", "global", updated, "r1")


async def test_yaml_lists_edit_the_draft_and_preserve_comments_until_explicit_save():
    backend = Backend()
    backend.catalog = ConfigurationCatalog(
        resources=(
            ConfigurationResource(
                id="config:overlay", title="Plugin overlay", scopes=("global",), format="yaml"
            ),
        )
    )
    top = "# user configuration\nmodels:\n"
    first = "  - name: first # follows first\n    limit: 2\n"
    gap = "  # stays between the entries\n"
    second = "  - name: second\n    limit: 3\n"
    tail = "mode: 'draft'"
    backend.documents[("config:overlay", "global")] = ConfigurationDocument(
        id="config:overlay",
        scope="global",
        revision="r1",
        content=top + first + gap + second + tail,
    )
    app = Harness(backend)

    async def select_node(pilot, editor, index):
        editor.focus()
        await pilot.press("ctrl+o")
        await pilot.pause()
        app.query_one("#settings-outline", OptionList).highlighted = index

    async with app.run_test(size=(90, 25)) as pilot:
        await pilot.pause()
        editor = app.query_one("#settings-text", TextArea)
        await select_node(pilot, editor, 4)
        await pilot.press("alt+up")
        await pilot.pause()
        assert editor.text == top + second + gap + first + tail

        await select_node(pilot, editor, 1)
        await pilot.press("d")
        await pilot.pause()
        assert editor.text == top + gap + first + tail

        await select_node(pilot, editor, 0)
        await pilot.press("a")
        await pilot.pause()
        app.query_one("#settings-scalar-input", Input).value = "{name: third, limit: 4}"
        await pilot.press("enter")
        await pilot.pause()
        updated = top + gap + first + "  - {name: third, limit: 4}\n" + tail
        assert editor.text == updated
        assert backend.calls == [("read", "config:overlay", "global")]
        await pilot.press("ctrl+s")
        await pilot.pause()
        assert backend.calls[-1] == ("save", "config:overlay", "global", updated, "r1")


async def test_yaml_mapping_add_sibling_retains_field_on_duplicate():
    backend = Backend()
    backend.catalog = ConfigurationCatalog(
        resources=(
            ConfigurationResource(
                id="config:overlay",
                title="Plugin overlay",
                scopes=("global",),
                format="yaml",
            ),
        )
    )
    source = "providers: {primary: {url: example}} # keep\n"
    backend.documents[("config:overlay", "global")] = ConfigurationDocument(
        id="config:overlay",
        scope="global",
        revision="r1",
        content=source,
    )
    app = Harness(backend)
    async with app.run_test(size=(95, 25)) as pilot:
        await pilot.pause()
        editor = app.query_one("#settings-text", TextArea)
        editor.focus()
        await pilot.press("ctrl+o")
        await pilot.pause()
        app.query_one("#settings-outline", OptionList).highlighted = 1
        await pilot.press("shift+m")
        await pilot.pause()
        field = app.query_one("#settings-scalar-input", Input)
        field.value = "'primary': {}"
        await pilot.press("enter")
        await pilot.pause()
        assert editor.text == source
        assert field.has_focus
        field.value = "secondary: {url: candidate}"
        await pilot.press("enter")
        await pilot.pause()
        assert (
            editor.text
            == "providers: {primary: {url: example}, secondary: {url: candidate}} # keep\n"
        )
        assert backend.calls == [("read", "config:overlay", "global")]


async def test_generic_form_saves_changed_values_and_preserves_unknown_keys():
    backend = Backend()
    app = Harness(backend)
    async with app.run_test(size=(80, 30)) as pilot:
        await pilot.pause()
        assert backend.calls == [("read", "new:one", "global")]
        assert "Applies on reload" in str(app.query_one("#settings-description", Static).content)
        app.query_one("#settings-field-0", Checkbox).value = False
        app.query_one("#settings-field-1", Input).value = "7"
        await pilot.pause()
        app.query_one("#settings-save", Button).focus()
        await pilot.press("enter")
        await pilot.pause()
        assert backend.calls[-1] == ("save", "new:one", "global", {"active": False, "count": 7, "extra": {"keep": True}}, "r1")


async def test_resources_filter_scope_and_source_document():
    backend = Backend()
    app = Harness(backend)
    async with app.run_test(size=(60, 24)) as pilot:
        await pilot.pause()
        app.query_one("#settings-scope", Select).value = "workspace"
        await pilot.pause()
        assert backend.calls[-1] == ("read", "new:one", "workspace")
        app.query_one("#settings-filter", Input).value = "second"
        await pilot.pause()
        listing = app.query_one("#settings-list", OptionList)
        listing.focus()
        await pilot.press("enter")
        await pilot.pause()
        assert backend.calls[-1] == ("read", "new:two", "session")
        app.query_one("#settings-text", TextArea).load_text("updated")
        await pilot.pause()
        app.query_one("#settings-save", Button).focus()
        await pilot.press("enter")
        await pilot.pause()
        assert backend.calls[-1] == ("save", "new:two", "session", "updated", "r3")


async def test_conflict_retains_draft_until_explicit_discard():
    backend = Backend()
    app = Harness(backend)
    async with app.run_test(size=(80, 28)) as pilot:
        await pilot.pause()
        app.query_one("#settings-field-1", Input).value = "8"
        await pilot.pause()
        backend.conflict = True
        app.query_one("#settings-save", Button).focus()
        await pilot.press("enter")
        await pilot.pause()
        assert app.query_one("#settings-field-1", Input).value == "8"
        assert app.query_one("#settings-save", Button).disabled
        assert "Draft retained" in str(app.query_one("#settings-message", Static).content)
        backend.documents[("new:one", "global")].content["count"] = 9
        backend.documents[("new:one", "global")].revision = "r4"
        app.query_one("#settings-reload", Button).focus()
        await pilot.press("enter")
        await pilot.pause()
        assert app.query_one("#settings-field-1", Input).value == "9"
        assert app.panel.document.revision == "r4"


async def test_override_starts_from_inherited_value_and_reset_restores_inheritance():
    backend = Backend()
    document = backend.documents[("new:one", "global")]
    document.content.pop("count")
    document.inherited_config = {"count": 42}
    app = Harness(backend)
    async with app.run_test(size=(90, 26)) as pilot:
        await pilot.pause()
        values = app.query(".settings-field-value")
        assert "Inherited  42" in {str(value.content) for value in values.results(Static)}
        app.query_one("#settings-field-action-1", Button).focus()
        await pilot.press("enter")
        editor = app.query_one("#settings-field-1", Input)
        assert editor.value == "42" and editor.has_focus
        editor.value = "73"
        await pilot.pause()
        assert app.panel.has_draft
        app.query_one("#settings-field-action-1", Button).focus()
        await pilot.press("enter")
        assert not app.panel.has_draft
        assert "Inherited  42" in {
            str(value.content) for value in app.query(".settings-field-value").results(Static)
        }


async def test_review_shows_form_changes_and_saves_only_on_request():
    backend = Backend()
    app = Harness(backend)
    async with app.run_test(size=(80, 28)) as pilot:
        field = app.query_one("#settings-field-1", Input)
        field.value = "8"
        field.focus()
        await pilot.pause()
        await pilot.press("ctrl+g")
        preview = app.query_one("#settings-preview", TextArea)
        assert preview.read_only
        added = next(i for i, line in enumerate(preview.text.splitlines()) if line.startswith("+ "))
        assert any(str(span.style) == "green" for span in preview.get_line(added).spans)
        assert '-  "count": 2,' in preview.text
        assert '+  "count": 8,' in preview.text
        assert backend.calls == [("read", "new:one", "global")]

        await pilot.press("escape")
        assert field.has_focus and field.value == "8"
        assert app.result == []

        await pilot.press("ctrl+g", "ctrl+s")
        assert backend.documents[("new:one", "global")].content["count"] == 8
        assert backend.calls[-1][-1] == "r1"


async def test_complex_field_uses_the_entire_right_editor_and_keeps_its_draft():
    backend = Backend()
    document = backend.documents[("new:one", "global")]
    document.inherited_config = {"providers": {"example": {"models": [{"name": "original"}]}}}
    del document.config_schema["properties"]["items"]
    document.config_schema["properties"]["providers"] = {
        "type": "object", "additionalProperties": {"$ref": "#/$defs/Provider"},
    }
    document.config_schema["$defs"] = {
        "Provider": {"type": "object", "properties": {
            "models": {"type": "array", "items": {"$ref": "#/$defs/Model"}},
        }},
        "Model": {"type": "object", "properties": {"name": {"type": "string"}}},
    }
    app = Harness(backend)
    async with app.run_test(size=(120, 36)) as pilot:
        async def press_button(id):
            app.query_one(f"#{id}", Button).focus()
            await pilot.press("enter")

        await press_button("settings-field-action-2")
        assert "providers" in str(app.query_one("#settings-heading").content).casefold()
        await press_button("settings-field-action-0")
        assert "example" in str(app.query_one("#settings-heading").content).casefold()
        await press_button("settings-field-action-0")
        pane = app.query_one("#settings-editor")
        assert pane.region.height >= 24
        assert app.query_one("#settings-list", OptionList).region.width > 0
        await press_button("settings-field-0")
        name = app.query_one("#settings-field-0", Input)
        assert name.value == "original"
        name.value = "updated"
        await pilot.press("escape")
        await press_button("settings-add")
        await press_button("settings-field-1")
        await press_button("settings-field-action-0")
        app.query_one("#settings-field-0", Input).value = "added"
        await pilot.press("escape", "escape", "escape")
        key = app.query_one("#settings-add-key", Input)
        key.value = "new-provider"
        key.focus()
        await pilot.press("enter")
        await press_button("settings-field-action-1")
        await pilot.press("escape")
        assert app.focused.id == "settings-field-2"
        assert not app.query("#settings-text")
        assert app.panel.has_draft
        await pilot.press("ctrl+s")
        assert backend.documents[("new:one", "global")].content["providers"] == {
            "example": {"models": [{"name": "updated"}, {"name": "added"}]},
        }


@pytest.mark.parametrize("read_only", [False, True])
async def test_narrow_view_supports_keyboard_and_read_only(read_only):
    backend = Backend()
    app = Harness(backend, read_only=read_only)
    async with app.run_test(size=(40, 14)) as pilot:
        await pilot.pause()
        assert app.query_one("#settings-field-1", Input).disabled == read_only
        assert app.query_one("#settings-save", Button).disabled
        await pilot.press("escape")
        assert app.result == [None]


async def test_json_mode_and_invalid_draft_are_preserved_on_save_error():
    backend = Backend()
    app = Harness(backend)
    async with app.run_test(size=(80, 28)) as pilot:
        await pilot.pause()
        app.query_one("#settings-mode", Button).focus()
        await pilot.press("enter")
        await pilot.pause()
        editor = app.query_one("#settings-text", TextArea)
        editor.load_text('{"active": false, "count": 5, "extra": [1, 2]}')
        await pilot.pause()
        backend.error = True
        app.query_one("#settings-save", Button).focus()
        await pilot.press("enter")
        await pilot.pause()
        assert editor.text == '{"active": false, "count": 5, "extra": [1, 2]}'
        assert "invalid content" in str(app.query_one("#settings-message", Static).content)
        editor.load_text('{"broken":')
        await pilot.pause()
        assert app.query_one("#settings-save", Button).disabled
        app.query_one("#settings-mode", Button).focus()
        await pilot.press("enter")
        await pilot.pause()
        assert app.query_one("#settings-text", TextArea).text == '{"broken":'


async def test_dirty_draft_blocks_scope_change():
    backend = Backend()
    app = Harness(backend)
    async with app.run_test(size=(80, 28)) as pilot:
        await pilot.pause()
        app.query_one("#settings-field-1", Input).value = "10"
        await pilot.pause()
        app.query_one("#settings-scope", Select).value = "workspace"
        await pilot.pause()
        assert backend.calls == [("read", "new:one", "global")]
        assert app.query_one("#settings-field-1", Input).value == "10"
        assert app.query_one("#settings-scope", Select).value == "global"


async def test_narrow_view_can_edit_and_save_by_keyboard():
    backend = Backend()
    app = Harness(backend)
    async with app.run_test(size=(40, 14)) as pilot:
        await pilot.pause()
        editor = app.query_one("#settings-editor")
        assert editor.region.height > 0
        field = app.query_one("#settings-field-1", Input)
        field.focus()
        await pilot.press("home", "delete", "8")
        await pilot.pause()
        app.query_one("#settings-save", Button).focus()
        await pilot.press("enter")
        await pilot.pause()
        assert backend.calls[-1][0] == "save"
        assert backend.calls[-1][3]["count"] == 8


async def test_copy_uses_inherited_fields_and_keeps_list_items_independent():
    backend = Backend()
    doc = backend.documents[("new:one", "global")]
    doc.config_schema = {"type": "object", "additionalProperties": {
        "type": "array", "items": {"type": "object", "properties": {"name": {"type": "string"}}},
    }}
    doc.content = {}
    doc.inherited_config = {"models": [{"name": "first"}]}
    app = Harness(backend)
    async with app.run_test(size=(84, 24)) as pilot:
        await pilot.pause()
        assert await pilot.click("#settings-copy-0")
        await pilot.pause()
        assert app.panel.content == {"models-copy": [{"name": "first"}]}
        assert await pilot.click("#settings-field-1")
        await pilot.pause()
        assert await pilot.click("#settings-copy-0")
        await pilot.pause()
        items = app.panel.content["models-copy"]
        assert items == [{"name": "first"}, {"name": "first"}]
        assert items[0] is not items[1]
        await pilot.press("ctrl+s")
        assert backend.documents[("new:one", "global")].content["models-copy"] == items
