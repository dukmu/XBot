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

Conversation turns use compact markers, tools and reasoning remain foldable, and the composer stays compact. Markdown code uses ANSI syntax colors without a contrasting background block.

Enter starts a turn when idle and steers an active turn at its next model step. Ctrl+Enter and Alt+S also steer; Tab queues a follow-up while a turn is running. If the session is disconnected or still opening, submitting preserves the draft.

Approvals, questions, and selection lists appear inline in the TUI. Ctrl+Q opens queued inputs: choose an input to edit its text in the composer, remove it, or steer it. While editing, Enter saves and Esc cancels; the prior composer draft is restored. Inputs reporting artifacts cannot be edited because the queue does not expose their original text and file identities. Ctrl+R recalls a loaded, accepted user message into a new draft; history is unchanged and files must be reattached. If the full text is externalized, recall reads it before replacing the draft. A change of thread or draft during that read cancels recall.

`/session` opens the session picker. Choose a session there or run `/session <id>`. In a local terminal, `/new [workspace]` opens a fresh session. Omit the path to use the current workspace, or give an existing directory. Relative paths start from the current workspace, and quotes allow spaces, as in `/new '../Release notes'`. A session opens again in its saved workspace. Switch after the turn, queue, approvals and background work are clear. Switching sessions keeps the unsent draft and attachments for each visited session in memory. The server-backed `/session` and `/thread` pickers read one page at a time, with previous and next rows for navigation.

An inactive subagent thread opens as read-only history. Page Up loads earlier messages and Esc returns to the main thread. When the runtime starts that subagent again, the view follows its live event stream. A short run that completes between status checks appears in the archived transcript on the next check.

The local shared-store picker opens with the most recently updated session first and marks your current session. Type to filter by title, session ID, or saved workspace. Separate terms with spaces to match them together.

The command palette and completion consume the server's published command
catalog. Business commands, aliases, and prompt commands dispatch through the
generic client contract; adding a server command requires no TUI handler. The
TUI registers only its local view and terminal actions. Model, provider and
Agent selection use commands published by their respective owners.

Open `/session` to resume a saved conversation. Filter by title, ID, or workspace.
The highlighted row shows its full identity and workspace below the list.
`/thread` uses the same keyboard and mouse controls to inspect the main and
read-only subagent threads.

Scrolling to either end loads adjacent history as needed while retaining the visible boundary; Ctrl+End returns to live output. The mounted window and archive residency are bounded, and older entries remain available through the archive. An estimated 8 MiB text budget applies to retained entries, with room for the boundary and an adjacent entry when either is unusually large. Archived user and assistant messages display as normal chat. The TUI fetches the first body page when a message reaches the viewport and keeps at most one 8,192-character page per mounted message. Longer messages offer Previous and Continue controls. Archived reasoning, tool fields, and text artifacts load on expansion and release their pages on collapse. Live assistant text and reasoning are retained in full.

One tool disclosure opens its input and output in a single scroll area.
Foreground shell output labels the combined stdout and stderr and reads directly
from its text artifact when the tool spills output to disk. Other text artifacts
can be opened separately. Archive fields page by character offset and artifact
pages read UTF-8 by byte offset. Ctrl+O toggles disclosures. The bundled
`textual-tui.config.expanded_block_lines` limit is 12 rows including the heading.

Enter steers a running turn and starts a new turn when idle. Tab queues a
follow-up while the turn is running. In slash completion, Tab fills the selected
command and Enter runs it. Up and Down move within the visible list.
Multiline paste edits the composer or the active queue editor. Ctrl+C copies the
terminal selection through OSC 52.

Use `/statusline` to select and order footer items. Space toggles, Left and Right
reorder, Enter saves, and Escape cancels. The footer wraps selected items across
rows. Local preferences live in `config/textual-statusline.json` and override
the bundled defaults. `/status` reports thread identity, context, usage, cache
hits and timing. Turn summaries display the live turn's wall time and provider
token counters. Input rate uses time to first delta, including request latency.
Output rate uses decode time. These rates use measured samples from the current
client, and unavailable measurements are labeled accordingly.

The background disclosure reports running and queued counts above the composer.
It disappears when the active list becomes empty. `/jobs history` shows results
and output for completed jobs.

If the session cannot load its provider or model, `warning(model)` explains the
failure. Open `/settings` to edit the plugin configuration and run `/reload` to
apply the change. Fill in the endpoint, protocol and model when configuring a
custom provider.

The Settings sidebar lists plugin forms, a read-only Runtime variables page,
and the YAML overlay. Each form shows inherited values for the selected scope.
Override opens a control ready for input and Reset returns the field to
inheritance. Source locations appear when hovering over the document name.
Click Review or press Ctrl+G to see changes. Ctrl+S saves. Close keeps a draft
for the next `/settings`. A save conflict preserves the draft. Choose Discard or
press Ctrl+D to load the current saved version.

In a source editor or the YAML repair screen, press Ctrl+F to find literal text in the current draft. Enter moves to the next match and Up or Shift+Enter moves to the previous one. Matches wrap around the document and show their line and column. Esc returns to the source at the match.

An explicit session permission or sandbox override shows an Inherit button. Choose Inherit to draft `null`, optionally review, and save to restore the inherited policy. The change applies to the live session. The session YAML keeps unrelated entries and comments.

Workspace agent definitions live under `.agents/<name>.md`. Use `/agent list` to see available roles and `/agent use <name>` to select one for the current thread.

Use `/debug` to inspect the current session and thread, activity, event cursor, queue, and pending interactions. The `debug(client)` entry is available while a turn runs or when the client cannot attach. The command reads client state and leaves the conversation history unchanged.

`/context` shows the latest Agent model request for the active thread in this runtime. It reports the model, message counts by role, estimated input tokens, prompt sources, compaction summaries, and tool count. Use `/context tools` to see tool names.

In a shared main thread with tool checkpoints, `/recover-tools` shows the last
50 tool attempts from interrupted, failed, or cancelled turns. An unavailable
outcome means the shared journal recorded dispatch before the runtime stopped.
Check the workspace before retrying. The command reads the same journal after
additional restarts, including from the other runtime.

Run the output command shown under a tool attempt to read its verified text.
`/recover-tools <execution-id> [offset]` displays up to 4 KiB and shows the
next byte offset above the output. New shared stores enable output references
automatically. Use `xbot session upgrade --data-dir PATH` on older shared
roots to add them for future results.

An Agent can discover `recover_tools` in the planning group when a shared main
thread has tool checkpoints. It can list interrupted executions or read a
saved result by ID and byte offset. An execution with an unknown outcome keeps
that status on both the list and detail views.

`/tool-history` shows the 50 most recent finished tool calls in the shared main thread, including calls from completed turns. It shows the recorded outcome and exit code, when available. Open the listed `/tool-history <execution-id> [offset]` command to read verified text output in 4 KiB pages. Advance using the offset shown on the page. Background process results are available through `/jobs history`.

`/changes` lists the 50 most recent recorded native text edits in the shared
main thread, including edits whose turn stopped after the tool returned.
Open a listed `/changes <execution-id> [offset]` command to read the verified
diff and the before and after SHA-256 values. Use Ctrl+O to expand a folded
result. The diff describes the recorded edit, even after another process has
changed the working file. Upgrade an older shared root to enable capture on
future edits.

Images can be attached to a draft via `/attach <path>`; recall restores text only. The client does not provide an external-editor command or an atomic operation to replace a message that may already have been consumed. Queue edits remain subject to the server's current queue state.

The settings panel discovers configuration resources and available scopes from the server. JSON resources with object schemas use field controls, with a full JSON editor available for other shapes and unknown fields; YAML and Markdown resources use a text editor. The resource description explains when changes take effect. Saves use the server's revision and validation; on conflict the draft remains visible until the user explicitly discards it and reloads. Read-only thread views cannot save.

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
