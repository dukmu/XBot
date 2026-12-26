# Terminal UI

## Plugin contract

### Loading and configuration

Tree ID `textual-tui` loads package `tui` in the client profile. `TextualTuiConfig` defaults to fullscreen and a 12-row expanded Tool block, and initializes from launcher facts.

### Public surfaces and ownership

`TERMINAL_CLIENT` runs the Textual client against the XBot HTTP backend. Local commands such as `/session` or `/settings` operate on view state and owner APIs.

### Events and failure behavior

The transport consumes typed HTTP/SSE events, reattaches from an event cursor or baseline, and sends approval answers to the original request's thread. Client navigation does not publish XCore model hooks.

### Model context and cache

Rendering archived replies, status and Tool disclosures adds no tokens to the request. The composer submits new input explicitly. Editing a local unsent draft has no model effect.

### State and lifecycle

Viewport widgets, drafts and pending client state live in the client. Fetch archived bodies in bounded pages. The server's session archive owns stored conversation records.

### Verification

Use `tests/tui/test_app_real_server.py` for saved conversation reopen, real terminal settings, approval interaction and cache metrics. `tui/tests/test_app.py` exercises the display boundaries.

The TUI is a client-profile plugin that presents sessions, streams, commands, permission requests and user input through Textual. Its public `TerminalClient` contract and `TERMINAL_CLIENT` service key are declared in `api/service.py`: a client host obtains `ctx.require(TERMINAL_CLIENT)`, awaits `run()`, and can call `request_stop(reason)`.

The implementation depends on the HTTP client capability, command registry, shared wire contracts and Textual. It retains presentation state, current session and stream subscriptions for the client lifetime; it opens network requests through the client, renders to the terminal and registers local commands. The server owns session history, execution and interaction state.

`TextualTuiConfig` configures the workspace, session and thread, optional Agent, refresh interval and history display/retention limits. For example, a client profile with `workspace: .` and `thread_id: agent` opens the default workspace and Agent thread. `session_id` selects an existing session for resume; without one the client starts a new session.

The TUI uses the full terminal by default and adapts when the terminal is resized. Set `fullscreen: false` in the client profile or pass `--inline` to retain the display in terminal scrollback. Textual’s inline driver is unavailable on Windows.

Conversation turns use compact markers, tools and reasoning remain foldable, and the composer stays compact. The TUI omits trailing blank rows from chat messages and preserves paragraph spacing within them. Markdown code uses ANSI syntax colors without a contrasting background block.

Enter sends with the thread's configured `agentloop.default_delivery`. The bundled default is `steer`. During a turn, Ctrl+Enter or Alt+S explicitly steers, Alt+N delivers at the next step boundary, and Tab queues a new turn. Shift+Enter or Alt+J adds a line to the draft. If the session is disconnected or still opening, submitting preserves the draft.

When approval or an answer is needed, the prompt temporarily replaces the
composer. Read the proposed action before choosing an option. For shell commands,
the command appears above the choices. The transcript keeps the outcome and
the composer restores the draft after the prompt closes.

The provider, model and thread selectors open above the input. Sessions and
settings use the full terminal. Esc returns to the previous view. Ctrl+Q opens queued inputs. A message queued for another turn can move to the next step or steer. A next-step message can steer. Enter saves an edit, Shift+Enter adds a line, and Esc restores the previous draft.

Up and Down browse the composer's submission history at the edges of the draft. The newest position restores the unsent draft and its cursor. With completion open, the arrows select a suggestion. Recall follows the attached session and thread across launches. Older human inputs are fetched on demand without scrolling the transcript. The client keeps up to 100 recent submissions in `<data-dir>/tui/history.json`. It saves local slash command lines and message IDs for ordering. Ordinary message bodies come from the thread archive. Recall restores the full text and keeps the original submit behavior. Files from the recalled message must be reattached.

`/session` opens a full-page list for the active workspace, newest conversation first. Times use the local timezone. The selected row shows the full date and time. Use ↑/↓ to select a
conversation, Page Up or Page Down to move by a screenful and Enter to open it.
Press / to filter the loaded page by title, workspace or ID. Esc leaves the
filter while retaining the query. Use Tab or click to reach the workspace and
archive controls above the list. Choose **All workspaces** or type `/session all` to find conversations elsewhere. The archive covers all workspaces. Press Enter on a session to resume it, or `d` to choose between archiving and permanent deletion. In **Archived**, `d` offers restoration to the saved workspace and permanent deletion. You can also run `/session <id>`, `/session archive [id]`, `/session restore [id]` or `/session delete [id]`. Omit the ID from an action to use the current session. The TUI asks for confirmation before deletion. Deleting the current session opens a new one in its workspace. The session and thread pickers read one page at a time.

In a local terminal, `/new [workspace]` opens a fresh session. Omit the path to use the current workspace, or give an existing directory. Relative paths start from the current workspace, and quotes allow spaces, as in `/new '../Release notes'`. A session opens again in its saved workspace. Switch after the turn, queue, approvals and background work are clear. Switching sessions keeps the unsent draft and attachments for each visited session in memory.

An inactive subagent thread opens as read-only history. Page Up loads earlier messages and Esc returns to the main thread. When the runtime starts that subagent again, the view follows its live event stream. A short run that completes between status checks appears in the archived transcript on the next check.

The local shared-store picker opens with the most recently updated session first and marks your current session. Type to filter by title, session ID, or saved workspace. Separate terms with spaces to match them together.

The command palette and completion consume the server's published command
catalog. Business commands, aliases, and prompt commands dispatch through the
generic client contract. With no arguments, `/provider` and `/model` open
the shared chooser using the server's current provider catalog. Argument
forms continue through the server command.

Open `/session` to resume a saved conversation. Filter by title, ID, or workspace.
The highlighted row shows its full identity and workspace below the list.
`/thread` uses the same keyboard and mouse controls to inspect the main and
read-only subagent threads.

Scrolling to either end loads adjacent history while retaining the visible
boundary. Press Esc or click Jump to bottom to return to the latest output.
The button floats in the lower-right corner while reading above the bottom.
Ctrl+End also jumps directly to the bottom. At the bottom, Esc still handles
review takeover and interruption. Open panels handle their own Esc first.
The mounted window and archive residency are bounded. Each page change
reuses the entries common to both pages and keeps a visible shared entry in
place. Page changes and rewrapping constrain the scroll offset during layout,
before the terminal receives the next frame. Scroll handling uses the visible
placements to find the reading position and archived bodies to load. The
transcript reserves one scrollbar column to preserve text wrapping.
The estimated 8 MiB text budget keeps the reading boundary and an adjacent
entry even when they are unusually large. The remaining entries are available
through the archive.

Archived user and assistant messages display as normal chat. The TUI fetches
the first body page when a message reaches the viewport and keeps at most one
8,192-character page per mounted message. Longer messages offer Previous and
Continue controls. Archived reasoning, tool fields, and text artifacts load on
expansion and release their rendered bodies on collapse. For quick reopening,
the transcript keeps up to eight first ranges of reasoning, arguments or results
(up to 4,096 characters each). Updating a source bypasses its old range.
Switching threads clears the cache. When Ctrl+O opens all mounted
blocks, the TUI lays out details as they enter view, including individual calls
in a group. Pressing Ctrl+O again cancels pending expansions. A saved preview stays
visible while the first expanded page loads. Live assistant text and reasoning
are retained in full. Think starts folded. Use `/detail off` for just the streaming Think heading or
`/detail on` to expand thinking as it arrives. A Think block opened or read by
the user stays open when the model finishes that step.
Click the heading to read a goal report or compaction summary. During compaction
the status line shows progress. Counts marked ≈ estimate tokens in the displayed
text (the preview or current page for long entries). Turn totals use provider usage.

Tool headings identify the file, query, URL or delegated action when available.
An edit with a complete replacement or patch shows added and removed lines.
Expand the heading to compare the changes. Green lines start with `+` and red
lines with `-`, so the diff also works without color.

Calls that fit on one line show the result next to the action. Longer calls show only the heading until expanded. Failures keep a short reason visible. Adjacent successful calls share one heading with the total count, including calls from different plugins. Open the group to inspect individual calls in order. Running calls and errors remain visible. Input
is available as soon as the tool starts. Output appears when the result arrives.
Foreground shell output combines stdout and stderr and reads directly
from its text artifact when the tool spills output to disk. Other text artifacts
can be opened separately. Archive fields page by character offset and artifact
pages read UTF-8 by byte offset. Click a block's heading to expand or collapse
it. The heading stays above the scrollable body. Reading inside an open block
holds the viewport through new output and notices. A focused open block handles
Page Up and Page Down within its body. Esc or Ctrl+End resumes live output.
Ctrl+O toggles disclosures. The bundled
`textual-tui.config.expanded_block_lines` limit is 12 rows including the heading.

Press `?` in the empty chat composer or click **? Shortcuts** to open keyboard
help. Send keys appear beside the composer once you type a message. In the
session list, `d` opens management for the selected session. In the
thread list, `s` stops the selected thread. Press `/` to filter either list and
Esc to return to the list with the filter still applied.

In slash completion, Tab fills the selected
command and Enter runs it. Up and Down move within the visible list.
Multiline paste edits the composer or the active queue editor. Ctrl+C copies the
selected text. Local WSL sessions use the Windows clipboard via `clip.exe`
when available. Other terminals and the fallback use OSC 52, which requires
terminal clipboard support.

Use `/statusline` to select and order footer items. Space toggles, Left and Right
reorder, Enter saves, and Escape cancels. The footer wraps selected items across
rows. Local preferences live in `config/textual-statusline.json` and override
the bundled defaults. An active goal also adds one compact goal indicator to the
footer, with status, objective and round progress, without requiring a status-line
item. `/status` writes its report into the transcript and
leaves focus in the composer. Its summary shows the current model, workspace, session,
thread, turn and step. A context bar shows how much of the window is in use.
Last-turn usage, cache hits and rates appear when available. Expand **Thread
usage** for totals, **Thread timing** for model and tool time, or **Latest
model request** for the latest model request's
estimated input by component, including instructions, conversation, injected
context, tool results and schemas, and compaction summaries. This breakdown is
available once the running service has prepared a request for the thread.
Each turn ends with its wall time and the provider-reported input and output
across the turn's model requests. Cached input is included in the total. The
summary shows the cache hit rate and the number of requests when more than
one contributed. Expand Thread usage in `/status` for the last turn's uncached input. The server carries the turn totals in its final event,
so missing individual step events does not alter the totals. The archive
stores that event and restores the same summary when the session reopens.
Older turns without a saved event have no timing summary. The thread totals
in `/status` include auxiliary model usage. Input rate uses time to first delta
and output rate uses decode time. Rows with no measurements are omitted.

On a native Linux terminal the CLI TUI uses its event loop for terminal and
transport I/O and one worker for blocking operations such as Markdown layout.
The first text and reasoning fragments, turn changes, and interaction events
request an immediate update. Consecutive text and reasoning fragments share a
transcript refresh at the configured `render_interval` (0.25 seconds by default).
Markdown updates that keep the same wrapped row count repaint without a new
layout. Appending to a live reply reuses parsed blocks before a stable blank-line
boundary and keeps identical styled rows at the current width. Documents with
bracket syntax use the full parser because later reference definitions may
affect earlier blocks. Headless runs and custom terminal drivers use Textual's
driver selection.

The background disclosure reports running and queued counts above the composer.
It disappears when the active list becomes empty. `/jobs history` shows results
and output for completed jobs.

A warning in the transcript explains provider or model loading failures. Open `/settings` to edit the plugin configuration and run `/reload` to
apply the change. Fill in the endpoint, protocol and model when configuring a
custom provider.

The Settings sidebar lists plugin forms, a read-only Runtime variables page,
and the YAML overlay. Each form shows inherited values for the selected scope.
Choose Customize to change an inherited value here. Groups open directly.
On narrow terminals the nested editor uses the space of the resource list.
Esc returns to the parent and restores the list at the top level. Inherit removes the local
override. Set creates a local value, Reset returns to a schema default and Remove
deletes a local entry. Copy duplicates a list item or a named entry, including
inherited fields. For a mapping, type the new name in New key before clicking
Copy, or leave it empty to generate a name such as `provider-copy`.
Open a group to edit its fields. Use Add key for a mapping entry such as a
provider, or Add item for a list entry such as a model. Back and Esc return to
the parent while keeping the draft. The JSON button opens the source for a
plugin form. Choose Plugin overlay to edit the YAML file.
A dot on Save marks a modified draft. Click Review or press Ctrl+G to see changes in a colored diff. Ctrl+S saves. Close keeps a draft
for the next `/settings`. A save conflict preserves the draft. Choose Discard or
press Ctrl+D to load the current saved version.

In a source editor or the YAML repair screen, press Ctrl+F to find literal text in the current draft. Enter moves to the next match and Up or Shift+Enter moves to the previous one. Matches wrap around the document and show their line and column. Esc returns to the source at the match.

An explicit session permission or sandbox override shows an Inherit button. Choose Inherit to draft `null`, optionally review, and save to restore the inherited policy. The change applies to the live session. The session YAML keeps unrelated entries and comments.

Workspace agent definitions live under `.agents/<name>.md`. Use `/agent list` to see available roles and `/agent use <name>` to select one for the current thread.

Use `/debug` to inspect the current session and thread, activity, event cursor, queue, and pending interactions. The `debug(client)` entry is available while a turn runs or when the client cannot attach. The command reads client state and leaves the conversation history unchanged.

`/context` shows the latest Agent model request for the active thread in this runtime. It reports the model, message counts by role, estimated input tokens, prompt sources, compaction summaries, and tool count. Use `/context tools` to see tool names.

Use `/recover` to recall input left by an interrupted turn. Inspect expanded tool
output in the transcript before repeating work. Background process results are
available through `/jobs history`. Agents can use `archive_records` to attach
a bounded selection from the current thread's canonical JSONL records.

Images can be attached to a draft via `/attach <path>`; recall restores text only. The client does not provide an external-editor command or an atomic operation to replace a message that may already have been consumed. Queue edits remain subject to the server's current queue state.

The panel uses the server's resource catalog and field schemas. Groups occupy
the full right pane with the resource list still visible. Fields with multiple
JSON shapes use a source editor. YAML and Markdown resources also use source
editors. The server validates the draft against the resource revision when it
saves. Read-only thread views disable editing.

After saving local plugin settings or an Agent definition, close Settings and run `/reload` in the same terminal. The current workspace and session stay available. Wait for the current session's turn, queue, approvals and background work to settle before reloading.

In a YAML resource, use **Nodes** or Ctrl+O to browse the current draft by node.
Enter takes the cursor to the selected source position. Esc returns to the same
draft. Ctrl+S in the editor saves the original YAML text.
In Nodes, press `e` to edit a single-line value. Keep the quotes in the field
when you want a quoted string. Enter applies the field to the current draft.
Press `a` on a list to append an item or on an item to insert after it. Enter
accepts one single-line YAML value, including a flow mapping such as
`{model: candidate}`. On an item, `d` removes it and Alt+Up or Alt+Down moves it.
Press `m` to add a `key: value` entry to a mapping. Use Shift+M on a key to add
a sibling, or `d` to remove the selected key and its value. Use the YAML source
editor for anchors, aliases, and multiline collection layouts.

If an overlay parse error stops local startup, Textual opens that file in the YAML repair editor and shows its location. On a server that has already started, a thread's malformed overlay appears as `warning(config)` and `/settings` remains available. After saving that correction, close Settings and use `/reload` in the local terminal.

### Session working directory

`/pwd` prints the active session directory. `/cd <directory>` changes it for
the same session and keeps the transcript. Relative paths start at the
session's current directory. Quote paths containing spaces.

When a local resume starts from a different directory, the TUI offers the saved
directory and the current directory. Enter or Escape keeps the saved directory
by default. Choosing the current directory changes the session's saved
workspace. Active turns, queued inputs, and running jobs must finish first.
The runtime reloads the session's configuration, path permissions and tools
against the chosen directory when it reattaches.

## Complete configuration example

Paste this overlay into the applicable [configuration file](../../loader/doc/design.md#configuration-files).

`render_interval` is the minimum interval between streamed text updates.
`transcript_limit` sets the normal transcript window. When grouped tool calls
leave fewer rows than the viewport, the TUI can include one adjacent window of
already loaded entries. If the restored page fits without scrolling and older
messages are available, the TUI fetches more history within the window limit.
Adjacent pages that fit together stay mounted when returning to the latest
message. `history_window` and `history_retention` control fetched
and retained history. `expanded_block_lines`
includes the heading. `fullscreen` selects the fullscreen terminal renderer.
`status_line` is an ordered list of fields and can be edited with `/statusline`.
`session_id` and `thread_id` select the default attach target. The launcher
supplies the initial workspace and Agent from the command line. Startup
warnings appear in the terminal as they occur.

```yaml
plugins:
- id: textual-tui
  config:
    render_interval: 0.25
    transcript_limit: 100
    expanded_block_lines: 12
    history_window: 50
    history_retention: 2000
    fullscreen: true
    status_line:
    - model-with-reasoning
    - workspace
    - context-remaining
    session_id: ''
    thread_id: main
```
