"""App-level layout.

Widget-local styles stay with their widget as ``DEFAULT_CSS`` -- that is Textual's
idiom and keeps a widget's appearance next to the widget. What lives here is the
screen layout, which no single widget owns.
"""

from __future__ import annotations

TUI_CSS = """
* {
    scrollbar-size: 1 1;
    scrollbar-color: ansi_bright_black;
    scrollbar-color-hover: ansi_white;
    scrollbar-color-active: ansi_white;
    scrollbar-background: ansi_default;
    scrollbar-background-hover: ansi_default;
    scrollbar-background-active: ansi_default;
    scrollbar-corner-color: ansi_default;
}
Screen {
    layout: vertical;
    layers: default overlay;
    background: ansi_default;
    color: ansi_default;
}
#transcript-frame {
    height: 1fr;
    layers: default transcript-controls;
    align: right bottom;
}
#transcript {
    height: 1fr;
    width: 1fr;
    padding: 0 1;
}
#jump-to-bottom {
    layer: transcript-controls;
    display: none;
    height: 1;
    width: auto;
    min-width: 0;
    margin-right: 2;
    padding: 0 1;
    border: none;
    background: ansi_default;
    color: ansi_bright_black;
}
#inline-panel {
    height: auto;
    max-height: 60%;
    width: 1fr;
    display: none;
}
#overlay-panel {
    position: absolute;
    layer: overlay;
    width: 100%;
    height: 100%;
    align: center middle;
    display: none;
}
#overlay-panel > Panel {
    width: 92%;
    max-width: 86;
    max-height: 82%;
    background: ansi_default;
    border: round ansi_bright_black;
    padding: 0 1;
}
#overlay-panel > Panel.editor, #overlay-panel > Panel.page {
    width: 100%; height: 100%; max-width: 100%; max-height: 100%;
    border: none; padding: 0;
}
#overlay-panel > Panel.page {
    padding: 1 2;
}
#inline-panel.interacting { max-height: 82%; }
#inline-panel > SelectionPanel {
    border-top: solid ansi_bright_black;
    background: ansi_default;
}
#inline-panel .panel-close, #overlay-panel .panel-close {
    min-width: 7;
    padding: 0;
}
#completion {
    height: auto;
    max-height: 10;
}
#panels {
    height: auto;
    max-height: 8;
    display: none;
}
#panels.visible {
    display: block;
}
#jobs {
    height: auto;
    max-height: 8;
}
#job-panel {
    width: 1fr;
    height: auto;
    padding: 0;
    border-top: none;
    background: ansi_default;
    background-tint: transparent;
}
#job-panel > CollapsibleTitle {
    color: ansi_default;
    text-style: dim;
    background: ansi_default;
}
#job-panel > CollapsibleTitle:focus { text-style: bold; }
#queue {
    height: auto;
    max-height: 4;
    width: 1fr;
    padding: 0 1;
    color: $text-muted;
    display: none;
}
#composer {
    padding: 0 1;
    margin: 1 0;
    background: ansi_default;
}
#bottom-bar {
    height: auto;
    min-height: 1;
    width: 1fr;
    padding: 0 1 0 3;
    background: ansi_default;
}
#shortcut-hint {
    height: 1;
    width: auto;
    margin-left: 2;
    background: ansi_default;
    color: ansi_default;
    text-style: dim;
    link-style: none;
    link-style-hover: underline;
}
"""

__all__ = ["TUI_CSS"]
