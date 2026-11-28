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
    background: ansi_default;
    color: ansi_default;
}
#transcript {
    height: 1fr;
    width: 1fr;
    padding: 0 1;
}
#inline-panel {
    height: auto;
    max-height: 60%;
    width: 1fr;
    display: none;
}
#inline-panel.report-open {
    height: 70vh;
    max-height: 70vh;
}
Screen.editing-configuration #inline-panel {
    height: 1fr;
    max-height: 100%;
}
Screen.editing-configuration #transcript { height: 2; }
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
Screen.editing-configuration #panels,
Screen.editing-configuration #queue,
Screen.editing-configuration #completion,
Screen.editing-configuration #composer,
Screen.editing-configuration #bottom-bar {
    display: none;
}
#bottom-bar {
    height: auto;
    min-height: 1;
    width: 1fr;
    padding: 0 1 0 3;
    background: ansi_default;
}
#expand-hint {
    height: 1;
    width: auto;
    margin-left: 2;
    background: ansi_default;
    color: ansi_default;
    link-style: none;
    link-style-hover: underline;
}
"""

__all__ = ["TUI_CSS"]
