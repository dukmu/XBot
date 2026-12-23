"""Generic editor for configuration resources published by the server."""

from __future__ import annotations

import copy
import json
import math
import re
from collections.abc import Awaitable, Callable
from difflib import unified_diff
from typing import ClassVar, TYPE_CHECKING, Any

from rich.text import Text
from textual import on
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.events import Resize
from textual.widget import Widget
from textual.widgets import Button, Checkbox, DataTable, Input, OptionList, Select, Static, TextArea

from XBotv2.client import XBotClientError
from XBotv2.core.api.domain import merge_json_objects
from XBotv2.config.api.outline import OutlineEdit, OutlineNode, document_outline, edit_outline_value
from XBotv2.config.api.protocol import ListEditRequest, MappingEditRequest
from XBotv2.config.api.collection_edit import edit_outline_list, edit_outline_mapping
from XBotv2.tui.impl.view.display import diff_style, terminal_body, terminal_label
from XBotv2.tui.impl.view.panel import Panel, panel_heading
from XBotv2.tui.impl.view.plugin_config import FieldKey, SchemaField, collection_item, schema_field, schema_fields

if TYPE_CHECKING:
    from XBotv2.config.api.resources import ConfigurationCatalog, ConfigurationDocument


SETTINGS_CSS = """
SettingsPanel { width: 100%; height: 1fr; }
#settings { width: 100%; height: 100%; padding: 0 1; }
#settings-body { height: 1fr; }
#settings-resources { width: 26%; min-width: 20; max-width: 28; height: 1fr; }
#settings-filter { height: 1; margin: 1 0; border: none; padding: 0 1; }
#settings-filter:focus { border: none; }
#settings-list { height: 1fr; }
#settings-list > .option-list--option { text-wrap: nowrap; text-overflow: ellipsis; }
#settings-content { width: 1fr; height: 1fr; padding-left: 1; }
#settings-toolbar { height: 1; margin: 1 0; }
#settings-heading { width: 1fr; height: 1; text-style: bold; text-overflow: ellipsis; }
#settings-scope { width: 17; height: 1; }
#settings-scope-label { width: auto; height: 1; color: $text-muted; }
#settings-description { height: auto; max-height: 2; color: $text-muted; }
#settings-editor { height: 1fr; }
#settings-editor TextArea { width: 100%; height: 1fr; min-height: 6; border: none; padding: 0 1; }
#settings-editor TextArea:focus { border: none; }
#settings-table { height: 1fr; }
#settings-find { height: 3; }
#settings-outline { height: 1fr; min-height: 4; }
#settings-scalar { height: auto; }
.settings-field { height: auto; margin-bottom: 1; }
.settings-field-header { height: 1; }
.settings-field-label { width: 1fr; height: 1; text-style: bold; }
.settings-field-help { height: auto; max-height: 2; color: $text-muted; }
.settings-field-value { height: 1; color: $text-muted; }
.settings-field-action { height: 1; min-width: 5; border: none !important; }
.settings-field-open { height: 1; width: auto; border: none !important; }
#settings-add-row { height: 1; margin: 1 0; }
#settings-add-row Button { height: 1; min-width: 9; border: none !important; }
#settings-add-key { width: 1fr; height: 1; border: none !important; padding: 0 1; }
#settings-message { height: auto; }
#settings-actions { height: 1; align-horizontal: right; }
#settings-actions Button { height: 1; min-width: 5; margin-left: 1; border: none !important; }
#settings-help { height: 1; color: $text-muted; }
SettingsPanel.narrow #settings-body { layout: vertical; }
SettingsPanel.narrow #settings-resources { width: 100%; max-width: 100%; height: 4; }
SettingsPanel.narrow #settings-filter { margin: 0; }
SettingsPanel.narrow #settings-content { width: 100%; padding-left: 0; }
SettingsPanel.narrow #settings-toolbar { margin: 0; }
SettingsPanel.narrow.nested #settings-resources { display: none; }
SettingsPanel.narrow.nested #settings-scope { width: 13; }
SettingsPanel.narrow #settings-help { height: auto; max-height: 2; }
.settings-field-label { text-wrap: nowrap; text-overflow: ellipsis; }
#settings-message { color: ansi_cyan; }
SettingsPanel.narrow #settings-actions Button { width: 100%; margin: 0; padding: 0; }
SettingsPanel.narrow #settings-actions.with-inherit { grid-size: 3; }
SettingsPanel.narrow #settings-actions {
    layout: grid;
    grid-size: 4;
    grid-columns: 1fr;
    grid-rows: 1;
    height: auto;
}
"""


class SettingsDiff(TextArea):
    def get_line(self, line_index: int) -> Text:
        line = super().get_line(line_index)
        if style := diff_style(line.plain):
            line.stylize(style)
        return line


class SettingsPanel(Panel[None]):
    """Browse and edit server-described configuration without resource-specific logic."""

    DEFAULT_CSS = SETTINGS_CSS
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("ctrl+s", "save", "Save", priority=True),
        Binding("ctrl+d", "discard", "Discard", priority=True),
        ("ctrl+o", "outline", "Nodes"),
        Binding("ctrl+f", "find", "Find in source", priority=True),
        Binding("up", "find_previous", "Previous match", show=False, priority=True),
        Binding("shift+enter", "find_previous", "Previous match", show=False, priority=True),
        Binding("ctrl+g", "preview", "Review changes", priority=True),
        ("e", "edit_outline", "Edit value"),
        ("a", "edit_list('add')", "Add list item"),
        ("m", "add_mapping(False)", "Add key"),
        ("shift+m", "add_mapping(True)", "Add sibling key"),
        ("d", "remove_node", "Remove node"),
        ("alt+up", "edit_list('move_up')", "Move item earlier"),
        ("alt+down", "edit_list('move_down')", "Move item later"),
    ]

    def __init__(
        self,
        catalog: ConfigurationCatalog,
        *,
        read: Callable[..., Awaitable[ConfigurationDocument]],
        save: Callable[[ConfigurationDocument], Awaitable[ConfigurationDocument]],
        read_only: bool = False,
        reload_runtime: bool = False,
    ) -> None:
        super().__init__(classes="editor")
        self._resources = list(catalog.resources)
        self.read = read
        self.save = save
        self._read_only = read_only
        self.reload_runtime = reload_runtime
        self.resource: Any = None
        self.document: Any = None
        self.content: Any = None
        self._filtered = self._resources.copy()
        self._raw_mode = False
        self._form_path: list[SchemaField] = []
        self._outline: tuple[OutlineNode, ...] = ()
        self._scalar_index: int | None = None
        self._pending_edit = "value"
        self._invalid: set[FieldKey] = set()
        self._controls: dict[str, SchemaField] = {}
        self._actions: dict[str, SchemaField] = {}
        self._busy = False
        self._conflict = False
        self._preview_focus: Widget | None = None
        self._find_index: int | None = None

    def compose(self) -> ComposeResult:
        with Vertical(id="settings"):
            yield panel_heading("Settings", title_id="settings-title", close_id="settings-close")
            with Horizontal(id="settings-body"):
                with Vertical(id="settings-resources"):
                    yield Input(placeholder="Filter", id="settings-filter")
                    yield OptionList(id="settings-list", markup=False, compact=True)
                with Vertical(id="settings-content"):
                    with Horizontal(id="settings-toolbar"):
                        yield Static("Select a resource", id="settings-heading", markup=False)
                        yield Static("", id="settings-scope-label", markup=False)
                        yield Select([], id="settings-scope", allow_blank=True, disabled=True, compact=True)
                    yield Static("", id="settings-description", markup=False)
                    with VerticalScroll(id="settings-editor"):
                        yield Static("Select a resource to edit.")
                    yield Static("", id="settings-message", markup=False)
                    with Horizontal(id="settings-actions"):
                        yield Button("Nodes", id="settings-mode", disabled=True, compact=True)
                        yield Button("Review", id="settings-review", disabled=True, compact=True)
                        yield Button("Inherit", id="settings-inherit", disabled=True, compact=True)
                        yield Button("Discard", id="settings-reload", disabled=True, compact=True)
                        yield Button("Save", id="settings-save", variant="primary", disabled=True, compact=True)
            yield Static("Ctrl+F find · Ctrl+G review · Ctrl+S save",
                         id="settings-help")

    async def on_mount(self) -> None:
        self.query_one("#settings-editor", VerticalScroll).can_focus = False
        self._refresh_list()
        self.query_one("#settings-list", OptionList).focus()
        if self._filtered:
            await self._select_resource(self._filtered[0])

    def on_resize(self, event: Resize) -> None:
        self.set_class(event.size.width < 60, "narrow")
        if self._form_path:
            self._update_heading()

    def _update_heading(self) -> None:
        parts = [self.resource.title, *(part.label for part in self._form_path)]
        title = parts[-1] if self.has_class("narrow") else " / ".join(parts)
        self.query_one("#settings-heading", Static).update(terminal_label(title))

    def _refresh_list(self) -> None:
        query = self.query_one("#settings-filter", Input).value.casefold().strip()
        self._filtered = [
            item
            for item in self._resources
            if query in f"{item.title} {item.description}".casefold()
        ]
        listing = self.query_one("#settings-list", OptionList)
        listing.clear_options()
        listing.add_options([terminal_label(item.title) for item in self._filtered])
        if self._filtered:
            listing.highlighted = 0

    @on(Input.Changed, "#settings-filter")
    def filter_resources(self) -> None:
        self._refresh_list()

    @on(OptionList.OptionSelected, "#settings-list")
    async def select_resource(self, event: OptionList.OptionSelected) -> None:
        if event.option_index >= len(self._filtered):
            return
        await self._select_resource(self._filtered[event.option_index])

    async def _select_resource(self, resource) -> None:
        if self.resource is not None and resource.id == self.resource.id:
            return
        if self._dirty() or self._invalid or self._scalar_index is not None:
            self._message("Save or discard this draft before switching resources.")
            return
        if not resource.scopes:
            self._message("This resource has no available scope.")
            return
        await self._load(resource, resource.scopes[0])

    @on(Select.Changed, "#settings-scope")
    async def select_scope(self, event: Select.Changed) -> None:
        if self._busy or self.document is None or not isinstance(event.value, str) or event.value == self.document.scope:
            return
        if self._dirty() or self._invalid or self._scalar_index is not None:
            self._message("Save or discard this draft before switching scope.")
            event.select.value = self.document.scope
            return
        await self._load(self.resource, event.value)

    async def _load(self, resource, scope: str) -> None:
        self._busy = True
        try:
            document = await self.read(resource.id, scope=scope)
        except Exception as exc:
            self._message(f"Could not load configuration: {exc}")
            if self.document is not None:
                self.query_one("#settings-scope", Select).value = self.document.scope
            self._busy = False
            return
        self.resource = resource
        self.document = document
        self.content = copy.deepcopy(document.content)
        self._invalid.clear()
        self._raw_mode = False
        self._form_path.clear()
        self._outline = ()
        self._scalar_index = None
        self._pending_edit = "value"
        self._conflict = False
        self._preview_focus = None
        selector = self.query_one("#settings-scope", Select)
        selector.set_options([(scope.title(), scope) for scope in resource.scopes])
        selector.disabled = len(resource.scopes) < 2
        selector.display = not selector.disabled
        selector.value = document.scope
        scope_label = self.query_one("#settings-scope-label", Static)
        scope_label.display = selector.disabled and resource.format != "table"
        scope_label.update(terminal_label(document.scope.title()))
        await self._render_editor()
        self._focus_source()
        self._message("")
        self._busy = False
        self._refresh_actions()

    async def _render_editor(self) -> None:
        self._controls.clear()
        self._actions.clear()
        editor = self.query_one("#settings-editor", VerticalScroll)
        await editor.remove_children()
        self._preview_focus = None
        self._find_index = None
        if self.document is None:
            return
        self.set_class(bool(self._form_path), "nested")
        heading = self.query_one("#settings-heading", Static)
        field = self._form_path[-1] if self._form_path else None
        self._update_heading()
        # Keep the full source available on demand, outside the editable document.
        heading.tooltip = Text(terminal_label(self.document.source)) if self.document.source else None
        description = str(field.schema.get("description") or "") if field else self.resource.description
        if self.resource.read_only:
            description = f"Read-only · {description}"
        if self.document.inherited is not None:
            policy = "Inherited policy" if self.document.inherited else "Session override"
            description = " · ".join(part for part in (policy, description) if part)
        if self.resource.format == "table":
            description = f"{description} · ←/→ scroll values"
        self.query_one("#settings-description", Static).update(terminal_body(description))
        if self.resource.format == "table" and isinstance(self.content, dict):
            table = DataTable(id="settings-table", cursor_type="row", zebra_stripes=True)
            await editor.mount(table)
            table.add_columns("Variable", "Value")
            for name, value in self.content.items():
                table.add_row(Text(terminal_label(name), style="bold"), Text(terminal_label(str(value))))
        elif field is not None and field.kind == "json":
            await editor.mount(TextArea(
                json.dumps(self._form_value(), ensure_ascii=False, indent=2),
                id="settings-text", read_only=self._form_read_only(),
            ))
        elif self.resource.format == "json" and self._has_form() and not self._raw_mode:
            schema = self._form_schema()
            values = self._form_value()
            if isinstance(values, dict):
                values = self._form_inherited() | values
            fields = schema_fields(schema, values, root=self.document.config_schema)
            if collection_item(schema) is not None and not self._form_read_only():
                if schema.get("type") == "array":
                    await editor.mount(Button("Add item", id="settings-add", classes="settings-field-open", compact=True))
                else:
                    await editor.mount(Horizontal(
                        Input(placeholder="New key", id="settings-add-key"),
                        Button("Add key", id="settings-add", compact=True),
                        id="settings-add-row",
                    ))
            if fields:
                await editor.mount(*(self._field_row(index, entry) for index, entry in enumerate(fields)))
            else:
                await editor.mount(Static("No entries.", classes="settings-field-value"))
        else:
            text = json.dumps(self.content, ensure_ascii=False, indent=2) if self.resource.format == "json" else str(self.content)
            await editor.mount(TextArea(text, id="settings-text", read_only=self.read_only))
        self._refresh_actions()

    @property
    def read_only(self) -> bool:
        return self._read_only or (self.resource is not None and self.resource.read_only)

    def _has_form(self) -> bool:
        return isinstance(self.content, dict) and bool(self.document.config_schema)

    def _form_schema(self) -> dict:
        return self._form_path[-1].schema if self._form_path else self.document.config_schema

    def _form_value(self, *, parent: bool = False) -> Any:
        value = self.content
        for field in self._form_path[:-1] if parent else self._form_path:
            value = value[field.name]
        return value

    def _form_read_only(self) -> bool:
        return self.read_only or any(field.schema.get("readOnly") is True for field in self._form_path)

    def _form_inherited(self) -> dict:
        values = self.document.inherited_config
        for entry in self._form_path:
            values = values.get(entry.name) if isinstance(values, dict) else None
        return values if isinstance(values, dict) else {}

    def _inherited(self, field: SchemaField) -> Any:
        return self._form_inherited().get(field.name, field.schema.get("default", _default_value(field)))

    def _field_row(self, index: int, field: SchemaField) -> Vertical:
        values = self._form_value()
        present = isinstance(values, list) or field.name in values
        declared = field.name in (self._form_schema().get("properties") or {})
        disabled = self._form_read_only() or field.schema.get("readOnly") is True
        title = Static(terminal_label(field.label), classes="settings-field-label", markup=False)
        action_id = f"settings-field-action-{index}"
        self._actions[action_id] = field
        inherited = field.name in self._form_inherited()
        if present:
            label = "Inherit" if inherited else "Reset" if declared else "Remove"
        else:
            label = "Customize" if inherited else "Set"
        action = Button(label, id=action_id, classes="settings-field-action",
                        disabled=disabled, compact=True)
        header = [title]
        if not declared and not disabled and collection_item(self._form_schema()) is not None:
            header.append(Button("Copy", id=f"settings-copy-{index}", classes="settings-field-action", compact=True))
        header.append(action)
        children: list[Widget] = [Horizontal(*header, classes="settings-field-header")]
        if description := field.schema.get("description"):
            children.append(Static(terminal_body(str(description)), classes="settings-field-help", markup=False))
        if present:
            control_id = f"settings-field-{index}"
            self._controls[control_id] = field
            value = values[field.name]
            if field.kind in {"object", "array", "json"}:
                label = "Edit" if field.kind == "json" else "Open"
                children.append(Button(
                    f"{label} · {terminal_label(_inherited_label(field, value))}",
                    id=control_id, classes="settings-field-open", compact=True,
                ))
            else:
                children.append(_field_control(field, value, control_id, disabled=disabled))
        else:
            value = _inherited_label(field, self._inherited(field))
            source = "Inherited" if inherited else "Default" if "default" in field.schema else ""
            children.append(Static(f"{source}  {terminal_label(value)}" if source else "Not set", classes="settings-field-value", markup=False))
        return Vertical(*children, classes="settings-field")

    def _focus_source(self) -> None:
        source = self.query_one_optional("#settings-text", TextArea)
        if source is not None:
            source.focus()

    @on(Button.Pressed)
    async def button_pressed(self, event: Button.Pressed) -> None:
        name = event.button.id or ""
        if name == "settings-save":
            await self.action_save()
        elif name == "settings-review":
            await self.action_preview()
        elif name == "settings-inherit":
            await self.action_inherit()
        elif name == "settings-reload":
            await self.action_discard()
        elif name == "settings-mode" and self.document is not None:
            if self.resource.format == "yaml":
                await self.action_outline()
                return
            if self._invalid:
                self._message("Correct the invalid value before switching editor.")
                return
            if self._form_path:
                await self._close_field_editor()
            else:
                self._raw_mode = not self._raw_mode
                await self._render_editor()
                self._focus_source()
        elif name == "settings-add":
            await self._add_form_entry()
        elif name.startswith("settings-copy-"):
            await self._add_form_entry(source=self._actions[name.replace("-copy-", "-field-action-")])
        elif name in self._actions:
            field = self._actions[name]
            if self._invalid - {field.name}:
                return
            values = self._form_value()
            present = isinstance(values, list) or field.name in values
            if present:
                del values[field.name]
            else:
                value = self._inherited(field)
                values[field.name] = {} if isinstance(value, dict) else copy.deepcopy(value)
                if value is None and field.kind in {"object", "array"}:
                    values[field.name] = _default_value(field)
            self._invalid.discard(field.name)
            self._message("")
            if not present and field.kind in {"object", "array"}:
                await self._open_field(field)
                return
            await self._render_editor()
            target = name if present else name.replace("-action", "")
            if control := self.query_one_optional(f"#{target}", Widget):
                control.focus()
        elif name in self._controls and self._controls[name].kind in {"object", "array", "json"}:
            if self._invalid:
                self._message("Correct the invalid value before opening another field.")
                return
            field = self._controls[name]
            values = self._form_value()
            if field.kind in {"object", "array"} and not isinstance(values[field.name], (dict, list)):
                if self._form_read_only() or field.schema.get("readOnly") is True:
                    return
                values[field.name] = _default_value(field)
            await self._open_field(field)

    async def _open_field(self, field: SchemaField) -> None:
        self._form_path.append(field)
        await self._render_editor()
        source = self.query_one_optional("#settings-text", TextArea)
        if source is None:
            source = self.query_one_optional("#settings-add-key", Input)
        (source or self.query_one("#settings-mode", Button)).focus()

    @on(Input.Submitted, "#settings-add-key")
    async def add_key_submitted(self) -> None:
        await self._add_form_entry()

    async def _add_form_entry(self, *, source: SchemaField | None = None) -> None:
        if self._invalid:
            self._message("Correct the invalid value before adding an entry.")
            return
        schema = self._form_schema()
        item = collection_item(schema)
        if item is None or self._form_read_only():
            return
        values = self._form_value()
        if isinstance(values, list):
            key = len(values)
        else:
            key = self.query_one("#settings-add-key", Input).value.strip()
            reserved = set(values) | set(self._form_inherited()) | set(schema.get("properties") or {})
            if source is not None and not key:
                key = f"{source.name}-copy"
                suffix = 2
                while key in reserved:
                    key = f"{source.name}-copy-{suffix}"
                    suffix += 1
            if not key or key in reserved:
                self._message("Enter a new, unique key.")
                return
        field = schema_field(key, item, self.document.config_schema)
        if source is None:
            value = copy.deepcopy(field.schema.get("default", _default_value(field)))
        elif isinstance(values, list):
            value = copy.deepcopy(values[source.name])
        else:
            inherited = self._inherited(source)
            current = values.get(source.name, inherited)
            if isinstance(inherited, dict) and isinstance(current, dict) and current is not inherited:
                current = merge_json_objects(inherited, current)
            value = copy.deepcopy(current)
        if isinstance(values, list):
            values.append(value)
        else:
            values[key] = value
        self._message("")
        await self._render_editor()
        for control, entry in self._controls.items():
            if entry.name == key:
                self.query_one(f"#{control}", Widget).focus()
                break

    async def _close_field_editor(self) -> None:
        field = self._form_path.pop()
        await self._render_editor()
        if target := next((control for control, entry in self._controls.items() if entry.name == field.name), None):
            self.query_one(f"#{target}", Button).focus()

    @on(Input.Changed, ".settings-field-input")
    def field_input_changed(self, event: Input.Changed) -> None:
        self._edit_field(self._controls.get(event.input.id or ""), event.value)

    def _edit_field(self, field: SchemaField | None, raw: str, *, parent: bool = False) -> None:
        if field is None or self._busy:
            return
        try:
            value = _parse_value(field, raw)
        except ValueError as exc:
            self._invalid.add(field.name)
            self._message(str(exc))
        else:
            self._invalid.discard(field.name)
            self._form_value(parent=parent)[field.name] = value
            if not self._invalid:
                self._message("")
        self._refresh_actions()

    @on(Checkbox.Changed, ".settings-field-checkbox")
    def field_checkbox_changed(self, event: Checkbox.Changed) -> None:
        field = self._controls.get(event.checkbox.id or "")
        if field is not None and not self._busy:
            self._form_value()[field.name] = event.value
            self._refresh_actions()

    @on(Select.Changed, ".settings-field-enum")
    def field_enum_changed(self, event: Select.Changed) -> None:
        field = self._controls.get(event.select.id or "")
        if field is not None and not self._busy and isinstance(event.value, str) and event.value.isdigit():
            index = int(event.value)
            if index < len(field.options):
                self._form_value()[field.name] = field.options[index]
                self._refresh_actions()

    @on(TextArea.Changed, "#settings-text")
    def text_changed(self, event: TextArea.Changed) -> None:
        if self._busy or self.document is None:
            return
        text = event.text_area.text
        if self._form_path:
            self._edit_field(self._form_path[-1], text, parent=True)
            return
        if self.resource.format == "json":
            try:
                self.content = json.loads(text, parse_constant=_reject_constant)
            except ValueError as exc:
                self._invalid.add("document")
                self._message(f"Invalid JSON: {exc}")
            else:
                self._invalid.discard("document")
                self._message("")
        else:
            self.content = text
        self._refresh_actions()

    def _dirty(self) -> bool:
        return self.document is not None and self.content != self.document.content

    @property
    def has_draft(self) -> bool:
        return self._dirty() or bool(self._invalid) or self._scalar_index is not None

    def warn_unsaved(self) -> None:
        self._message("Unsaved changes. Ctrl+S saves. Close keeps the draft for /settings.")

    def _draft_text(self) -> str:
        if self.resource.format == "json" and not self._raw_mode:
            return json.dumps(self.content, ensure_ascii=False, indent=2)
        return self.query_one("#settings-text", TextArea).text

    async def action_preview(self) -> None:
        if self._preview_focus is not None:
            await self._close_preview()
            return
        if (
            self._busy or self.document is None or self._outline
            or self._scalar_index is not None or self._finding()
        ):
            return
        saved = (
            json.dumps(self.document.content, ensure_ascii=False, indent=2)
            if self.resource.format == "json"
            else self.document.content
        )
        draft = self._draft_text()
        if draft == saved:
            self._message("No changes to review.")
            return
        difference = _settings_diff(saved, draft)
        editor = self.query_one("#settings-editor", VerticalScroll)
        self._preview_focus = self.app.focused or self.query_one("#settings-review", Button)
        for child in editor.children:
            child.display = False
        preview = SettingsDiff(difference, id="settings-preview", read_only=True)
        await editor.mount(preview)
        preview.focus()
        self._message("")
        self._refresh_actions()

    async def _close_preview(self) -> None:
        await self.query_one("#settings-preview", TextArea).remove()
        for child in self.query_one("#settings-editor", VerticalScroll).children:
            child.display = True
        focus, self._preview_focus = self._preview_focus, None
        if focus is not None:
            focus.focus()
        self._message("")
        self._refresh_actions()

    async def _save(self) -> None:
        if (
            self._busy
            or self.document is None
            or self.read_only
            or self._invalid
            or self._conflict
            or self._outline
        ):
            return
        if self.resource.format != "json":
            self.content = self.query_one("#settings-text", TextArea).text
        if not self._dirty():
            return
        self._busy = True
        self._refresh_actions()
        try:
            updated = await self.save(self.document.model_copy(update={"content": copy.deepcopy(self.content)}))
        except Exception as exc:
            if isinstance(exc, XBotClientError) and exc.status_code == 409:
                self._conflict = True
                self._message(
                    "Configuration changed on the server. Draft retained. "
                    "Discard clears the draft and reloads the latest version."
                )
            else:
                message = exc.message if isinstance(exc, XBotClientError) else str(exc)
                self._message(f"Save failed. {message.rstrip('.')}. Draft retained.")
        else:
            self.document = updated
            self.content = copy.deepcopy(updated.content)
            await self._render_editor()
            self._focus_source()
            description = self.resource.description
            if self.reload_runtime and self.resource.id.startswith(
                ("config:overlay", "config:plugin.", "agent:")
            ):
                description = "Close settings and run /reload to apply the change."
            self._message("Saved. " + description)
        finally:
            self._busy = False
            self._refresh_actions()

    def _message(self, message: str) -> None:
        widget = self.query_one("#settings-message", Static)
        widget.update(message)
        widget.display = bool(message)

    def _refresh_actions(self) -> None:
        table_view = self.resource is not None and self.resource.format == "table"
        for name in ("save", "reload", "review", "mode"):
            self.query_one(f"#settings-{name}", Button).display = not table_view
        help_line = self.query_one("#settings-help", Static)
        help_line.display = not table_view
        if self._preview_focus is not None:
            hint = "Ctrl+G Edit · Ctrl+S Save"
        else:
            hint = "Ctrl+G Review · Ctrl+S Save"
            if self.query_one_optional("#settings-text"):
                hint = "Ctrl+F Find · " + hint
        help_line.update(hint)
        save = self.query_one("#settings-save", Button)
        dirty = self._dirty()
        save.label = "Save •" if dirty else "Save"
        save.disabled = (
            self.read_only
            or self._busy
            or self.document is None
            or not dirty
            or bool(self._invalid)
            or self._conflict
            or bool(self._outline)
        )
        self.query_one("#settings-reload", Button).disabled = (
            self._busy or self.document is None or self._preview_focus is not None or self._finding()
        )
        inherit = self.query_one("#settings-inherit", Button)
        inherit.display = self.document is not None and self.document.inherited is False
        self.query_one("#settings-actions").set_class(inherit.display, "with-inherit")
        inherit.disabled = not self._can_inherit()
        review = self.query_one("#settings-review", Button)
        review.disabled = (
            self._busy or not self.has_draft or bool(self._outline)
            or self._scalar_index is not None or self._finding()
        )
        review.label = "Edit" if self._preview_focus is not None else "Review"
        mode = self.query_one("#settings-mode", Button)
        if self._preview_focus is not None or self._finding():
            mode.disabled = True
            return
        if self.resource is not None and self.resource.format == "yaml":
            mode.disabled = self._busy or self._scalar_index is not None
            mode.label = "YAML" if self._outline else "Nodes"
            return
        mode.disabled = self._busy or self.document is None or self.resource.format != "json" or not self._has_form()
        mode.label = "Back" if self._form_path else "Form" if self._raw_mode else "JSON"

    async def action_outline(self) -> None:
        if (
            self._busy
            or self._preview_focus is not None
            or self._finding()
            or self._scalar_index is not None
            or self.resource is None
            or self.resource.format != "yaml"
        ):
            return
        if self._outline:
            await self._open_yaml()
            return
        editor = self.query_one("#settings-text", TextArea)
        self.content = editor.text
        outline = document_outline(self.content)
        if outline.error is not None:
            self._message(outline.error.message)
        elif not outline.nodes:
            self._message("This document has no YAML nodes.")
        else:
            self._outline = outline.nodes
            listing = OptionList(
                *(
                    f"{'  ' * node.depth}{node.label}  ·  {node.line + 1}:{node.column + 1}"
                    for node in self._outline
                ),
                id="settings-outline",
                markup=False,
            )
            editor.display = False
            await self.query_one("#settings-editor", VerticalScroll).mount(listing)
            listing.highlighted = 0
            listing.focus()
            self._refresh_actions()
            self._message(
                "Showing part of the document. Use YAML to edit the rest."
                if outline.truncated
                else "e value · a item · m key · M sibling · d remove · Alt+↑/↓ reorder · Enter jump"
            )

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action == "inherit":
            return self._can_inherit()
        if action == "find_previous":
            return self._finding()
        if action in {"edit_outline", "edit_list", "add_mapping", "remove_node"}:
            return bool(
                self._outline
                and self._scalar_index is None
                and self.query_one("#settings-outline", OptionList).has_focus
            )
        return super().check_action(action, parameters)

    def _can_inherit(self) -> bool:
        return (
            self.document is not None
            and self.document.inherited is False
            and not (
                self.read_only
                or self._busy
                or self._conflict
                or self._finding()
                or self._preview_focus is not None
            )
        )

    async def action_inherit(self) -> None:
        if not self._can_inherit():
            return
        self.content = None
        self._invalid.clear()
        self._raw_mode = True
        self._form_path.clear()
        await self._render_editor()
        self._message("Restore inheritance draft. Ctrl+S applies.")

    def _finding(self) -> bool:
        return bool(self.query("#settings-find"))

    async def action_find(self) -> None:
        if self._finding():
            self.query_one("#settings-find", Input).focus()
            return
        if (
            self._busy or self._preview_focus is not None
            or self._outline or self._scalar_index is not None
        ):
            return
        editor = next(self.query("#settings-text").results(TextArea), None)
        if editor is None:
            self._message("Open the source editor to find text.")
            return
        field = Input(placeholder="Find literal text", id="settings-find")
        await self.query_one("#settings-editor", VerticalScroll).mount(field, before=editor)
        field.focus()
        self._message("Enter next · ↑ previous · Esc back")
        self._refresh_actions()

    @on(Input.Changed, "#settings-find")
    def find_query_changed(self) -> None:
        self._find_index = None
        self._message("Enter next · ↑ previous · Esc back")

    @on(Input.Submitted, "#settings-find")
    def find_next(self) -> None:
        self._find_match(1)

    def action_find_previous(self) -> None:
        self._find_match(-1)

    def _find_match(self, direction: int) -> None:
        field = self.query_one("#settings-find", Input)
        if not field.value:
            self._message("Enter text to find.")
            return
        editor = self.query_one("#settings-text", TextArea)
        target = (
            self._find_index + direction if self._find_index is not None
            else 0 if direction > 0 else -1
        )
        count = 0
        first = last = selected = None
        for match in re.finditer(re.escape(field.value), editor.text):
            if count == 0:
                first = match.start()
            if count == target:
                selected = match.start()
            last = match.start()
            count += 1
        if first is None:
            self._message("No matches.")
            return
        if selected is None:
            target, selected = (0, first) if direction > 0 else (count - 1, last)
        self._find_index = target
        assert selected is not None
        row, column = editor.document.get_location_from_index(selected)
        editor.move_cursor((row, column), center=True)
        self._message(f"Match {self._find_index + 1} of {count} · {row + 1}:{column + 1}")

    async def _close_find(self) -> None:
        await self.query_one("#settings-find", Input).remove()
        self._find_index = None
        self.query_one("#settings-text", TextArea).focus()
        self._message("")
        self._refresh_actions()

    def _selected_outline_index(self) -> int | None:
        if self._busy or self.read_only or self._scalar_index is not None:
            return None
        return self.query_one("#settings-outline", OptionList).highlighted

    async def action_edit_outline(self) -> None:
        index = self._selected_outline_index()
        if index is None:
            return
        node = self._outline[index]
        if node.scalar is None:
            self._message("This node can be edited in the YAML source.")
            return
        span = node.scalar
        old = self.content.encode("utf-8")[span.start : span.end].decode("utf-8")
        await self._open_value(index, old, f"Value for {node.label}")

    async def action_edit_list(self, operation: str) -> None:
        index = self._selected_outline_index()
        if index is None:
            return
        node = self._outline[index]
        if operation == "add":
            if node.list_offset is None and node.member is None:
                self._message("Choose a list or one of its items.")
                return
            await self._open_value(index, "", "New list item", operation="list")
        else:
            await self._apply_list(index, operation)

    async def action_add_mapping(self, sibling: bool) -> None:
        index = self._selected_outline_index()
        if index is None:
            return
        node = self._outline[index]
        if node.property is None and (sibling or node.mapping_offset is None):
            self._message("Choose a mapping or one of its keys.")
            return
        await self._open_value(
            index,
            "",
            "New mapping entry (key: value)",
            operation="add_sibling" if sibling else "add",
        )

    async def action_remove_node(self) -> None:
        index = self._selected_outline_index()
        if index is None:
            return
        if self._outline[index].member is not None:
            await self._apply_list(index, "remove")
        else:
            await self._apply_mapping(index, "remove")

    async def _open_value(
        self, index: int, old: str, title: str, *, operation: str = "value"
    ) -> None:
        listing = self.query_one("#settings-outline", OptionList)
        field = Input(value=old, id="settings-scalar-input", select_on_focus=False)
        self._scalar_index = index
        self._pending_edit = operation
        listing.display = False
        await self.query_one("#settings-editor", VerticalScroll).mount(
            Vertical(Static(title, markup=False), field, id="settings-scalar")
        )
        field.focus()
        field.cursor_position = len(old)
        self._message("Enter applies to the draft · Esc cancels")
        self._refresh_actions()

    @on(Input.Submitted, "#settings-scalar-input")
    async def submit_scalar(self, event: Input.Submitted) -> None:
        if self._scalar_index is None or self._busy or self.read_only:
            return
        index = self._scalar_index
        if self._pending_edit == "list":
            await self._apply_list(index, "add", event.value)
            return
        if self._pending_edit != "value":
            await self._apply_mapping(index, self._pending_edit, event.value)
            return
        result = edit_outline_value(self.content, index, event.value)
        await self._apply_outline_edit(index, result, "Value")

    async def _apply_list(self, index: int, operation: str, value: str = "") -> None:
        result = edit_outline_list(
            ListEditRequest(content=self.content, index=index, operation=operation, value=value)
        )
        await self._apply_outline_edit(index, result, "List")

    async def _apply_mapping(self, index: int, operation: str, value: str = "") -> None:
        result = edit_outline_mapping(
            MappingEditRequest(content=self.content, index=index, operation=operation, value=value)
        )
        await self._apply_outline_edit(index, result, "Mapping")

    async def _apply_outline_edit(self, index: int, result: OutlineEdit, kind: str) -> None:
        if result.error is not None:
            self._message(result.error.message)
            return
        editor = self.query_one("#settings-text", TextArea)
        end = editor.document.get_location_from_index(len(editor.text))
        editor.replace(result.content, (0, 0), end, maintain_selection_offset=False)
        self.content = editor.text
        if self._scalar_index is not None:
            await self._close_scalar()
        await self._open_yaml(self._outline[index])
        self._message(f"{kind} updated in the draft. Ctrl+S saves.")

    async def _close_scalar(self) -> None:
        self._scalar_index = None
        self._pending_edit = "value"
        await self.query_one("#settings-scalar", Vertical).remove()
        listing = self.query_one("#settings-outline", OptionList)
        listing.display = True
        listing.focus()
        self._message("")
        self._refresh_actions()

    @on(OptionList.OptionSelected, "#settings-outline")
    async def select_outline_node(self, event: OptionList.OptionSelected) -> None:
        if event.option_index < len(self._outline):
            await self._open_yaml(self._outline[event.option_index])

    async def _open_yaml(self, node: OutlineNode | None = None) -> None:
        self._outline = ()
        await self.query_one("#settings-outline", OptionList).remove()
        editor = self.query_one("#settings-text", TextArea)
        editor.display = True
        editor.focus()
        if node is not None:
            editor.move_cursor((node.line, node.column))
        self._message("")
        self._refresh_actions()

    async def action_cancel(self) -> None:
        if self._preview_focus is not None:
            await self._close_preview()
            return
        if self._finding():
            await self._close_find()
            return
        if self._scalar_index is not None:
            await self._close_scalar()
            return
        if self._outline:
            await self._open_yaml()
            return
        if self._form_path:
            if not self._invalid:
                await self._close_field_editor()
            return
        self._dismiss()

    def request_close(self) -> None:
        self._dismiss()

    def _dismiss(self) -> None:
        if not self._busy:
            self._finish(None)

    async def action_save(self) -> None:
        if self._finding():
            await self._close_find()
        await self._save()

    async def action_discard(self) -> None:
        if not self._busy and self.document is not None and self._preview_focus is None and not self._finding():
            await self._load(self.resource, self.document.scope)


def _settings_diff(saved: str, draft: str) -> str:
    before, after = saved.splitlines(keepends=True), draft.splitlines(keepends=True)
    if max(len(saved), len(draft)) > 512 * 1024 or (len(before) + 1) * (len(after) + 1) > 1_000_000:
        return f"Large change · full saved and draft values\n\n--- Saved\n{saved}\n+++ Draft\n{draft}"
    lines = unified_diff(before, after, fromfile="Saved", tofile="Draft")
    return "".join(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n" for line in lines)


def _reject_constant(value: str) -> None:
    raise ValueError(f"Non-finite number: {value}")


def _field_control(field: SchemaField, value: Any, control_id: str, *, disabled: bool) -> Widget:
    if field.kind == "boolean" and not field.nullable:
        return Checkbox("Enabled", value=value is True, id=control_id,
                        classes="settings-field-checkbox", disabled=disabled)
    if field.kind == "enum":
        options = [(Text("Unset" if option is None else terminal_label(str(option))), str(n)) for n, option in enumerate(field.options)]
        selected = next((str(n) for n, option in enumerate(field.options) if type(value) is type(option) and value == option), Select.BLANK)
        return Select(options, value=selected, id=control_id, classes="settings-field-enum", disabled=disabled)
    return Input(value="" if value is None else str(value), id=control_id, classes="settings-field-input",
                 disabled=disabled, password=_private_field(field))


def _private_field(field: SchemaField) -> bool:
    return field.schema.get("format") == "password" or field.schema.get("writeOnly") is True


def _inherited_label(field: SchemaField, value: Any) -> str:
    if value is None or value == "":
        return "Unset"
    if _private_field(field):
        return "Set"
    if isinstance(value, bool):
        return "Enabled" if value else "Disabled"
    if isinstance(value, (dict, list)):
        return f"{len(value)} {'entry' if len(value) == 1 else 'entries'}"
    return str(value).splitlines()[0] if str(value).strip() else "Unset"


def _default_value(field: SchemaField) -> Any:
    if field.kind == "object":
        return {}
    if field.kind == "array":
        return []
    if field.nullable:
        return None
    if field.kind == "boolean":
        return False
    if field.kind in {"integer", "number"}:
        return 0
    if field.kind == "enum":
        return field.options[0] if field.options else None
    if field.kind == "string":
        return ""
    return None


def _parse_value(field: SchemaField, raw: str) -> Any:
    if raw == "" and field.nullable:
        return None
    if field.kind == "string":
        return raw
    try:
        if field.kind == "json":
            return json.loads(raw, parse_constant=_reject_constant)
        if field.kind == "boolean":
            value = json.loads(raw)
            if not isinstance(value, bool):
                raise ValueError("expected boolean")
            return value
        value = int(raw) if field.kind == "integer" else float(raw)
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError("not finite")
        return value
    except ValueError as exc:
        raise ValueError(f"{field.label}: invalid {field.kind} value") from exc
