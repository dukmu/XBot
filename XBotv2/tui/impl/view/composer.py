"""The composer: one hint line, one input, and explicit delivery keys.

The hint is a pure function of the facts (``composer_hint``), so the wording can
be checked without a terminal. Two things it must get right:

* Enter uses the configured mode, Alt+N waits for the next step, and Tab queues a new turn;
* a blocking prompt outranks the running hint, because that is what the user has
  to act on.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Any

from textual.containers import Horizontal, Vertical
from textual.events import Key
from textual.widgets import Static, TextArea

from XBotv2.core.api.domain import InputDelivery
from XBotv2.tui.impl.status import Interaction, Interrupt, ServerTurn, StatusFacts

SubmitCallback = Callable[[str, InputDelivery | None], Awaitable[None] | None]
HistoryCallback = Callable[[int, bool], Awaitable[bool]]
_SEND_KEYS: dict[str, InputDelivery | None] = {
    "enter": None, "ctrl+enter": "steer", "alt+s": "steer", "alt+n": "next-step",
}

COMPOSER_CSS = """
Composer {
    height: auto;
    width: 1fr;
}
Composer > .composer-hint {
    height: auto;
    width: 1fr;
    padding-left: 2;
    color: ansi_default;
    text-style: dim;
}
Composer > .composer-row {
    height: auto;
    width: 1fr;
}
Composer .composer-prompt {
    height: 1;
    width: 2;
    color: ansi_default;
    text-style: bold;
}
Composer #composer-input {
    height: auto;
    min-height: 1;
    max-height: 8;
    width: 1fr;
    border: none;
    padding: 0;
    background: ansi_default;
    color: ansi_default;
}
Composer #composer-input:focus { border: none; }
Composer #composer-input .text-area--cursor-line { background: transparent; }
Composer #composer-input .text-area--placeholder {
    color: ansi_default;
    text-style: dim;
}
Composer #composer-input:ansi .text-area--cursor {
    color: ansi_default;
    background: transparent;
    text-style: reverse;
}
"""

_READ_ONLY_HINT = "viewing another thread — read-only"


@dataclass(frozen=True)
class ComposerModel:
    """Everything the hint depends on."""

    facts: StatusFacts
    submission_in_flight: bool = False
    read_only: bool = False
    viewing_history: bool = False
    # Images waiting to be sent with the next message. They make an otherwise
    # empty composer submittable.
    pending_images: int = 0
    queue_editing: bool = False


def composer_enabled(model: ComposerModel) -> bool:
    return not model.read_only and not model.facts.compaction


def composer_can_submit(model: ComposerModel, *, text: str) -> bool:
    """Whether the current composer contents are worth sending."""
    if not composer_enabled(model):
        return False
    return bool(text.strip()) or model.pending_images > 0


def _attachment_note(count: int) -> str:
    return f"{count} image{'s' if count != 1 else ''} attached"


def composer_hint(model: ComposerModel, *, draft: str = "") -> str:
    facts = model.facts
    if model.queue_editing:
        return "Editing queued input · Enter save · Esc cancel · Shift+Enter newline"
    if model.read_only:
        return _READ_ONLY_HINT
    if facts.interaction is not Interaction.NONE:
        return ""
    if facts.interrupt is Interrupt.REQUESTED:
        return "Interrupting…"
    if model.submission_in_flight:
        return "Sending…"
    if facts.compaction:
        return "Compacting conversation…"
    hint = _attachment_note(model.pending_images) if model.pending_images else ""
    content = draft.lstrip()
    if not content or content.startswith("/"):
        return hint
    keys = "Enter send · Shift+Enter newline"
    if facts.server_turn is ServerTurn.RUNNING or facts.turn_open:
        keys = "Enter send · Ctrl+Enter steer · Alt+N next step · Tab queue"
    return f"{hint} · {keys}" if hint else keys


def composer_placeholder(model: ComposerModel) -> str:
    facts = model.facts
    running = facts.server_turn is ServerTurn.RUNNING or facts.turn_open
    if model.read_only:
        return "read-only"
    if facts.interaction is Interaction.PERMISSION:
        return "waiting for approval"
    if facts.interaction is Interaction.USER_INPUT:
        return "waiting for an answer"
    if facts.compaction:
        return "compacting conversation"
    if running:
        return "Send a follow-up"
    return "Ask XBot anything"


class ComposerInput(TextArea):
    """The text area: Enter sends, Shift+Enter starts a new line."""

    DEFAULT_CSS = COMPOSER_CSS

    def __init__(
        self,
        *,
        on_submit: SubmitCallback,
        id: str | None = None,
        completion: Any = None,
        on_history: HistoryCallback | None = None,
    ) -> None:
        super().__init__("", id=id, soft_wrap=True, show_line_numbers=False, compact=True)
        self.on_submit = on_submit
        # An image-only message is legitimate; the model decides.
        self.may_submit_empty = False
        self.completion = completion
        self.on_history = on_history
        self.turn_running = False

    def choose_completion(self, index: int | None = None, *, submit: bool = False) -> None:
        if not self.completion.matches_text(self.text):
            return
        accepted = self.completion.accept(index, submit=submit)
        if accepted is not None:
            self.load_text(accepted)
            self.cursor_location = (0, len(accepted))

    def check_consume_key(self, key: str, character: str | None = None) -> bool:
        if character == "?" and not self.text and not self.may_submit_empty:
            return False
        return super().check_consume_key(key, character)

    async def _on_key(self, event: Key) -> None:
        completion = self.completion
        if completion is not None and completion.matches_text(self.text):
            if event.key in {"tab", "enter"}:
                event.stop()
                event.prevent_default()
                self.choose_completion(submit=event.key == "enter")
                if event.key == "enter":
                    await self.submit()
                return
            if event.key in {"up", "down"}:
                event.stop()
                event.prevent_default()
                completion.move(-1 if event.key == "up" else 1)
                return
            if event.key == "escape":
                event.stop()
                event.prevent_default()
                completion.dismiss()
                return
        if event.key in {"up", "down"} and self.on_history is not None:
            direction = -1 if event.key == "up" else 1
            row = self.wrapped_document.location_to_offset(self.cursor_location).y
            edge = 0 if direction < 0 else self.wrapped_document.height - 1
            if self.selection.is_empty and await self.on_history(direction, row == edge):
                event.stop()
                event.prevent_default()
                return
        if event.key in _SEND_KEYS:
            event.stop()
            event.prevent_default()
            await self.submit(delivery=_SEND_KEYS[event.key])
            return
        if event.key == "tab" and self.turn_running and (self.text.strip() or self.may_submit_empty):
            event.stop()
            event.prevent_default()
            await self.submit(delivery="queue")
            return
        if event.key in {"shift+enter", "alt+j"}:
            event.stop()
            event.prevent_default()
            if not self.read_only:
                self.replace("\n", *self.selection, maintain_selection_offset=False)
            return
        await super()._on_key(event)

    async def submit(self, *, delivery: InputDelivery | None = None) -> bool:
        """Hand the line to the app.

        Whether it may be *sent* is not decided here: a read-only thread view
        still runs client commands, and only the caller knows which is which.
        """
        text = self.text
        if not text.strip() and not self.may_submit_empty:
            return False
        self.load_text("")
        result = self.on_submit(text, delivery)
        if result is not None:
            await result
        return True


class Composer(Vertical):
    """A hint line and the input it describes."""

    DEFAULT_CSS = COMPOSER_CSS

    def __init__(
        self,
        *,
        on_submit: SubmitCallback,
        id: str | None = None,
        completion: Any = None,
        on_history: HistoryCallback | None = None,
    ) -> None:
        super().__init__(id=id)
        self._hint_text = ""
        self._queue_editing = False
        self._model: ComposerModel | None = None
        self._hint = Static("", classes="composer-hint")
        self._prompt = Static("❯", classes="composer-prompt")
        self._input = ComposerInput(
            on_submit=on_submit, id="composer-input", completion=completion, on_history=on_history,
        )

    def compose(self):
        yield self._hint
        with Horizontal(classes="composer-row"):
            yield self._prompt
            yield self._input

    @property
    def hint_text(self) -> str:
        """The hint as written, not as Textual happens to store it."""
        return self._hint_text

    @property
    def input(self) -> ComposerInput:
        return self._input

    @property
    def text(self) -> str:
        return self._input.text

    def load_text(self, text: str) -> None:
        self._input.load_text(text)

    def focus(self, *args, **kwargs) -> None:
        self._input.focus(*args, **kwargs)

    def set_queue_editing(self, editing: bool) -> None:
        self._queue_editing = editing
        if self._model is not None:
            self.show(self._model)

    def show(self, model: ComposerModel) -> None:
        """Apply a model: hint, placeholder, and whether input is accepted."""
        self._model = model
        model = replace(model, queue_editing=self._queue_editing)
        self._update_hint(model)
        self._input.placeholder = composer_placeholder(model)
        self._input.may_submit_empty = model.pending_images > 0 and not model.queue_editing
        self._input.turn_running = not model.queue_editing and (
            model.facts.server_turn is ServerTurn.RUNNING or model.facts.turn_open
        )

    def on_text_area_changed(self, event: TextArea.Changed) -> None:
        if self._model is not None and event.text_area is self._input:
            self._update_hint(replace(self._model, queue_editing=self._queue_editing))

    def _update_hint(self, model: ComposerModel) -> None:
        hint = composer_hint(model, draft=self.text)
        if hint != self._hint_text:
            self._hint_text = hint
            self._hint.update(hint)
        self._hint.display = bool(hint)


__all__ = [
    "COMPOSER_CSS",
    "Composer",
    "ComposerInput",
    "ComposerModel",
    "composer_can_submit",
    "composer_enabled",
    "composer_hint",
    "composer_placeholder",
]
