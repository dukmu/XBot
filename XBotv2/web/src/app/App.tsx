import { useCallback, useEffect, useMemo, useState } from "react";
import { ThreadPageControls } from "../components/ThreadPageControls";
import { AlertCircle, FolderSearch, GitBranch, LoaderCircle, Menu, Plus, RefreshCw, TerminalSquare, Trash2, X } from "lucide-react";
import { useXBot } from "../state/useXBot";
import { Composer, type PendingAttachment } from "../components/Composer";
import { DraftSession } from "../components/DraftSession";
import { DetailsPanel } from "../components/DetailsPanel";
import { AccessModeButton, patchForPreset } from "../components/AccessModeButton";
import { ComposerRuntimeControls } from "../components/ComposerRuntimeControls";
import { CommandHelpDialog } from "../components/CommandHelpDialog";
import { CommandOutput } from "../components/CommandOutput";
import { DshAppFrame } from "../components/DshAppFrame";
import { PendingInteraction } from "../components/PendingInteraction";
import { RuntimeHeader } from "../components/RuntimeHeader";
import { QueueDock } from "../components/QueueDock";
import { SessionSidebar } from "../components/SessionSidebar";
import { StatusBar } from "../components/StatusBar";
import { UsageStatsLine } from "../components/UsageStatsLine";
import { DirectoryBrowser } from "../components/DirectoryBrowser";
import { JobDock } from "../components/JobDock";
import { TodoDock } from "../components/TodoDock";
import { Timeline } from "../components/Timeline";
import { TrajectoryPane, type TrajectoryRow } from "../components/TrajectoryPane";
import type { TimelineEntry } from "../state/runtime";
import { SubagentSessions } from "../components/SubagentSessions";
import { GoalBar } from "../components/GoalBar";
import { SettingsDialog, type ThemePreference } from "../components/SettingsDialog";
import { commandCatalog, parseCommand } from "../commands";
import type { CommandInfo, CommandResultData, DirectoryListingData, InputDelivery, SessionSummary } from "../api/types";

export function App() {
  const runtime = useXBot();
  const { state } = runtime;
  const [sidebarOpen, setSidebarOpen] = useState(false);
  const [newSessionOpen, setNewSessionOpen] = useState(false);
  // The details column follows the tool row the reader picked (ported
  // behaviour: picking a row in the message flow fills the column, closing it
  // empties the column but keeps the row reachable).
  const [detailsOpen, setDetailsOpen] = useState(false);
  const [selectedToolId, setSelectedToolId] = useState<string | null>(null);
  // The ported banner's two tabs: the message flow, or the durable records.
  const [surface, setSurface] = useState<"chat" | "trajectory">("chat");
  const [selectedRecord, setSelectedRecord] = useState<number | null>(null);
  const [commandOutput, setCommandOutput] = useState<CommandResultData | null>(null);
  const [helpQuery, setHelpQuery] = useState<string | null>(null);
  const [pendingCommand, setPendingCommand] = useState("");
  const [clearConfirmOpen, setClearConfirmOpen] = useState(false);
  const [deleteCandidate, setDeleteCandidate] = useState<SessionSummary | null>(null);
  const [composerDraft, setComposerDraft] = useState<{ id: number; value: string } | null>(null);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [themePreference, setThemePreference] = useState<ThemePreference>(readThemePreference);
  const [inputHistory, setInputHistory] = useState<string[]>([]);
  const closeSettings = useCallback(() => setSettingsOpen(false), []);
  const closeSidebar = useCallback(() => {
    setSidebarOpen(false);
    document.querySelector<HTMLButtonElement>('[aria-label="Open sessions"]')?.focus();
  }, []);
  const recordSubmittedInput = useCallback((content: string) => {
    setInputHistory((current) => current[current.length - 1] === content
      ? current
      : [...current, content].slice(-100));
  }, []);
  const commands = useMemo(() => commandCatalog(runtime.commands), [runtime.commands]);

  useEffect(() => {
    const media = typeof window.matchMedia === "function"
      ? window.matchMedia("(prefers-color-scheme: dark)")
      : null;
    const applyTheme = () => {
      const effective = themePreference === "system"
        ? (media?.matches ? "dark" : "light")
        : themePreference;
      document.documentElement.dataset.theme = effective;
      document.body.toggleAttribute("data-ds-dark-theme", effective === "dark");
      document.documentElement.style.colorScheme = effective;
      document.querySelector('meta[name="theme-color"]')?.setAttribute("content", effective === "dark" ? "#0f1115" : "#ffffff");
    };
    applyTheme();
    if (themePreference !== "system" || !media) return;
    media.addEventListener?.("change", applyTheme);
    return () => media.removeEventListener?.("change", applyTheme);
  }, [themePreference]);

  useEffect(() => {
    setCommandOutput(null);
    setHelpQuery(null);
    setSelectedToolId(null);
    setDetailsOpen(false);
    setSelectedRecord(null);
  }, [state.current?.session_id, state.current?.thread_id, runtime.view?.threadId]);

  const sendComposerInput = async (
    content: string,
    attachments: PendingAttachment[],
    delivery?: InputDelivery,
  ): Promise<boolean> => {
    const parsed = parseCommand(content);
    if (!parsed) {
      setCommandOutput(null);
      return runtime.sendMessage(content, attachments, delivery);
    }
    const command = commands.find((item) => item.name === parsed.name);
    setCommandOutput(null);
    if (!command) {
      setCommandOutput(localCommandResult(parsed.name, `Unknown command: /${parsed.name}`));
      return true;
    }
    if (command.kind === "prompt") {
      return runtime.sendMessage(content, attachments, delivery);
    }
    if (attachments.length) {
      setCommandOutput(localCommandResult(parsed.name, "Client and server commands do not accept attachments."));
      return true;
    }
    if (command.kind === "server") {
      setPendingCommand(command.name);
      try {
        const result = await runtime.runServerCommand(command, content);
        if (result) setCommandOutput(result);
      } finally {
        setPendingCommand("");
      }
      return true;
    }
    await runClientCommand(parsed.name, parsed.args);
    return true;
  };

  const runClientCommand = async (name: string, args: string) => {
    if (name === "help") {
      setHelpQuery(args);
      return;
    }
    if (state.turnRunning && ["fork", "undo", "clear"].includes(name)) {
      setCommandOutput(localCommandResult(name, "Finish or interrupt the active turn before changing the session."));
      return;
    }
    if (name === "session") {
      const [action, remainder] = splitHead(args);
      if (!action || action === "list" || action === "ls") {
        await runtime.refreshSessions();
        setSidebarOpen(true);
      } else if (action === "new") {
        await runtime.createSession(unquote(remainder));
      } else {
        await runtime.resumeSession(action, unquote(remainder));
      }
      return;
    }
    if (name === "resume") {
      const [sessionId, workspace] = splitHead(args);
      await runtime.resumeSession(sessionId || undefined, unquote(workspace));
      return;
    }
    if (name === "new") {
      await runtime.createSession(unquote(args));
      return;
    }
    if (args && name !== "undo") {
      setCommandOutput(localCommandResult(name, `Usage: ${commands.find((item) => item.name === name)?.usage}`));
      return;
    }
    if (name === "fork") await runtime.fork();
    if (name === "clear") setClearConfirmOpen(true);
    if (name === "undo") {
      const count = args ? Number(args) : 1;
      if (!Number.isInteger(count) || count < 1) setCommandOutput(localCommandResult(name, "Undo count must be a positive integer."));
      else await runtime.undo(count);
    }
  };

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || event.defaultPrevented) return;
      if (deleteCandidate) {
        setDeleteCandidate(null);
        return;
      }
      if (clearConfirmOpen) {
        setClearConfirmOpen(false);
        return;
      }
      if (settingsOpen || newSessionOpen || helpQuery !== null ||
          (event.target instanceof Element && event.target.closest('[role="dialog"]'))) return;
      if (sidebarOpen) {
        closeSidebar();
        return;
      }
      if (helpQuery === null && state.turnRunning && !state.interactions.length) {
        void runtime.interrupt();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [clearConfirmOpen, closeSidebar, deleteCandidate, helpQuery, newSessionOpen, runtime, settingsOpen, sidebarOpen, state.interactions.length, state.turnRunning]);

  const visibleEntries = runtime.view ? runtime.view.entries : state.entries;
  const selectedTool = useMemo(
    () => visibleEntries.find(
      (entry): entry is Extract<typeof entry, { kind: "tool" }> =>
        entry.kind === "tool" && entry.toolCallId === selectedToolId,
    ) ?? null,
    [selectedToolId, visibleEntries],
  );
  const runtimeControlsDisabled = state.loading || runtime.commandRunning || state.turnRunning;
  const runtimeControls = (
    <ComposerRuntimeControls
      current={state.current}
      agents={state.agents}
      providers={state.providers}
      disabled={runtimeControlsDisabled}
      onAgent={runtime.selectAgent}
      onProvider={runtime.selectProvider}
      onEffort={runtime.selectEffort}
    />
  );
  const accessMode = (
    <AccessModeButton
      mode={state.current?.status_slots.sandbox}
      disabled={state.loading || runtime.commandRunning || !state.current}
      onSelect={(preset) => runtime.updateSessionSandbox(patchForPreset(preset))}
    />
  );
  // Pending steering renders in the transcript, so its identity is memoized:
  // a fresh array per render would re-render the whole timeline.
  const pendingSteering = useMemo(
    () => state.pendingInputs.filter((item) => item.target === "steer"),
    [state.pendingInputs],
  );
  const queuedCount = useMemo(
    () => state.pendingInputs.filter((item) => item.target === "next-turn").length,
    [state.pendingInputs],
  );

  // The pending interaction rides whichever flow is on screen: while a subagent
  // thread is being read, a reply waiting for an approval must stay reachable.
  const pendingInteraction = state.interactions[0] && state.current
    ? (
      <div className="timeline-node timeline-node-interaction">
        <PendingInteraction
          request={state.interactions[0]}
          onResolve={runtime.resolveInteraction}
        />
      </div>
    )
    : undefined;

  const selectRecord = useCallback((row: TrajectoryRow) => {
    setSelectedRecord(row.position);
    if (!row.toolCallId) return;
    setSelectedToolId(row.toolCallId);
    setDetailsOpen(true);
  }, []);

  const selectTool = useCallback((tool: TimelineEntry) => {
    if (tool.kind !== "tool") return;
    setSelectedToolId(tool.toolCallId);
    setDetailsOpen(true);
  }, []);

  return (
    <DshAppFrame
      mobileSidebarOpen={sidebarOpen}
      detail={detailsOpen ? (
        <DetailsPanel
          tool={selectedTool}
          onClose={() => {
            setDetailsOpen(false);
            setSelectedToolId(null);
          }}
        />
      ) : null}
      sidebar={({ collapsed, width, toggle }) => <SessionSidebar
        open={sidebarOpen}
        collapsed={collapsed}
        width={width}
        catalog={runtime.catalog}
        workspacePage={runtime.workspacePage}
        onSelectCatalog={(scope) => void runtime.selectCatalog(scope)}
        onNextSessions={() => void runtime.nextSessions()}
        onPreviousSessions={() => void runtime.previousSessions()}
        onNextWorkspaces={() => void runtime.nextWorkspaces()}
        onPreviousWorkspaces={() => void runtime.previousWorkspaces()}
        threads={state.threads}
        threadPreviousCursor={state.threadPreviousCursor}
        threadNextCursor={state.threadNextCursor}
        threadPageLoading={state.threadPageLoading}
        onPageThreads={(direction) => void runtime.pageThreads(direction)}
        current={state.current}
        onClose={closeSidebar}
        onToggle={toggle}
        onSettings={() => setSettingsOpen(true)}
        onNew={() => setNewSessionOpen(true)}
        onRefresh={runtime.refreshSessions}
        refreshing={state.loading}
        onSession={(id) => {
          setSidebarOpen(false);
          void runtime.resumeSession(id);
        }}
        onThread={(thread) => {
          setSidebarOpen(false);
          void runtime.selectThread(thread);
        }}
        onFork={(id) => {
          setSidebarOpen(false);
          void runtime.forkSession(id);
        }}
        onDelete={(session) => {
          setSidebarOpen(false);
          setDeleteCandidate(session);
        }}
        onRenameSession={(sessionId, title) => void runtime.renameSession(sessionId, title)}
        onArchiveSession={(sessionId, archived) => void runtime.setSessionArchived(sessionId, archived)}
        onRenameWorkspace={(workspaceId, title) => void runtime.renameWorkspace(workspaceId, title)}
        onDeleteWorkspace={(workspaceId) => void runtime.deleteWorkspace(workspaceId)}
        onMoveWorkspace={(workspaceId, direction) => void runtime.moveWorkspace(workspaceId, direction)}
        onMoveSession={(workspaceId, sessionId, direction) => void runtime.moveSession(workspaceId, sessionId, direction)}
      />}
    >
      {sidebarOpen && <button className="sidebar-scrim" aria-label="Close sidebar" onClick={closeSidebar} />}

      <main className="workbench">
        <RuntimeHeader
          state={state}
          busy={runtime.commandRunning}
          onMenu={() => setSidebarOpen(true)}
          onAgent={runtime.selectAgent}
          onProvider={runtime.selectProvider}
          onEffort={runtime.selectEffort}
          onUndo={runtime.undo}
          onFork={runtime.fork}
          onClear={async () => setClearConfirmOpen(true)}
          surface={surface}
          onSurface={setSurface}
          utilities={Object.keys(state.jobs).length > 0 && (
            <JobDock
              jobs={Object.values(state.jobs)}
              onStop={runtime.stopJob}
              onStopAll={runtime.stopAllJobs}
            />
          )}
        />

        {state.error && (
          <div className="error-banner" role="alert">
            <AlertCircle size={16} />
            <span>{state.error}</span>
            {!state.eventStreamConnected && state.current && (
              <button className="text-button" onClick={() => void runtime.resumeSession()}>
                <RefreshCw size={14} /> Reconnect
              </button>
            )}
            <button className="icon-button small" title="Dismiss" aria-label="Dismiss error" onClick={runtime.clearError}>
              <X size={14} />
            </button>
          </div>
        )}

        {runtime.notification && (
          <div className="ui-notification" role="status">
            <AlertCircle size={15} />
            <span>{runtime.notification}</span>
            <button className="icon-button small" title="Dismiss" aria-label="Dismiss notification" onClick={runtime.clearNotification}>
              <X size={14} />
            </button>
          </div>
        )}

        {state.current && (
          <GoalBar
            current={state.current}
            busy={runtime.commandRunning || state.loading}
            onPause={() => void sendComposerInput("/goal pause", [])}
            onResume={() => void sendComposerInput("/goal resume", [])}
            onEdit={() => setComposerDraft({ id: Date.now(), value: "/goal " })}
            onClear={() => void sendComposerInput("/goal clear", [])}
          />
        )}

        {state.current ? (
          <div className="conversation-scroll" data-conversation-scroll>
            {/* Ported placement: the transcript shows a count button; the tree
                opens when the reader asks for it. */}
            <ThreadPageControls
              previousCursor={state.threadPreviousCursor}
              nextCursor={state.threadNextCursor}
              loading={state.threadPageLoading}
              onPage={(direction) => void runtime.pageThreads(direction)}
            />
            <SubagentSessions
              threads={state.threads}
              currentThreadId={runtime.view?.threadId ?? state.current.thread_id}
              defaultOpen={false}
              onSelect={(thread) => {
                if (thread.thread_id === state.current?.thread_id) {
                  runtime.closeThreadView();
                  return;
                }
                void runtime.openThreadView(thread);
              }}
            />
            {runtime.view ? (
              <div className="thread-view">
                {/* Session hierarchy, ported: parent link / current child. */}
                <nav className="thread-hierarchy" aria-label="Session hierarchy">
                  <button
                    type="button"
                    className="thread-hierarchy-parent"
                    onClick={() => runtime.closeThreadView()}
                  >
                    <GitBranch size={14} />
                    {state.current.title}
                  </button>
                  <span className="thread-hierarchy-separator" aria-hidden>/</span>
                  <button
                    type="button"
                    className="thread-hierarchy-current"
                    aria-current="page"
                    disabled
                  >
                    {runtime.view.title || runtime.view.threadId}
                  </button>
                  <span className="thread-hierarchy-note">read-only · main thread keeps running</span>
                  {runtime.view.mainBusy && <em className="thread-view-busy">main: new output</em>}
                </nav>
                <SubagentSessions
                  threads={state.threads}
                  currentThreadId={runtime.view.threadId}
                  onSelect={(thread) => void runtime.openThreadView(thread)}
                />
                <Timeline
                  key={`view/${runtime.view.threadId}`}
                  entries={runtime.view.entries}
                  turnRunning={false}
                  onRetry={async () => undefined}
                  onBranch={async () => undefined}
                  hasOlder={Boolean(runtime.view.olderCursor)}
                  loadingOlder={runtime.view.loadingOlder}
                  onLoadOlder={runtime.loadViewEarlier}
                  selectedToolId={selectedToolId ?? undefined}
                  onSelectTool={selectTool}
                  interaction={pendingInteraction}
                />
              </div>
            ) : surface === "trajectory" ? (
              <TrajectoryPane
                items={state.trajectory}
                selectedPosition={selectedRecord ?? undefined}
                onSelect={selectRecord}
                hasOlder={Boolean(runtime.olderCursor)}
                loadingOlder={state.historyLoading}
                onLoadOlder={runtime.loadEarlier}
              />
            ) : (
              <Timeline
                key={`${state.current.session_id}/${state.current.thread_id}`}
                entries={state.entries}
                steering={pendingSteering}
                skillTools={runtime.skillTools}
                interaction={pendingInteraction}
                turnRunning={state.turnRunning}
                onRetry={runtime.retryLast}
                onBranch={runtime.fork}
                hasOlder={Boolean(runtime.olderCursor)}
                hasNewer={runtime.hasNewer}
                loadingOlder={state.historyLoading}
                onLoadOlder={runtime.loadEarlier}
                onLoadLatest={runtime.loadLatest}
                selectedToolId={selectedToolId ?? undefined}
                onSelectTool={selectTool}
              />
            )}
            <div className="runtime-controls">
              {pendingCommand && (
                <div className="command-progress" role="status">
                  <LoaderCircle size={13} className="spin" /> Running /{pendingCommand}
                </div>
              )}
              {commandOutput && (
                <CommandOutput
                  key={`${commandOutput.command}:${commandOutput.message.length}`}
                  result={commandOutput}
                  onClose={() => setCommandOutput(null)}
                />
              )}
              <TodoDock items={state.todos} />
              <QueueDock
                items={state.pendingInputs}
                running={state.turnRunning}
                onUpdate={runtime.updatePendingInput}
              />
              <UsageStatsLine usage={state.usage} stats={state.sessionStats} />
              {runtime.view && (
                <div className="subagent-readonly-banner" role="status">
                  <GitBranch size={14} />
                  <span>Viewing another thread — the composer stays off; the main thread keeps running.</span>
                </div>
              )}
              <Composer
                running={state.turnRunning}
                disabled={state.loading || runtime.commandRunning || Boolean(runtime.view)}
                commands={commands}
                draft={composerDraft}
                allowImages={Boolean(state.providers
                  .find((provider) => provider.name === state.current?.provider)
                  ?.models.find((model) => model.model === state.current?.model)
                  ?.input_modalities.includes("image"))}
                usage={state.usage}
                contextWindow={state.current.context_window}
                onSend={sendComposerInput}
                inputHistory={inputHistory}
                onSubmitted={recordSubmittedInput}
                onInterrupt={runtime.interrupt}
                onOpenCommands={() => setHelpQuery("")}
                accessMode={accessMode}
                runtimeControls={runtimeControls}
                pendingCount={queuedCount}
                onSteerAll={() => void runtime.steerAllPending()}
              />
            </div>
          </div>
        ) : (
          <DraftSession
            accessMode={accessMode}
            runtimeControls={runtimeControls}
            onOpenCommands={() => setHelpQuery("")}
            commands={commands}
            usage={state.usage}
            inputHistory={inputHistory}
            onChooseWorkspace={() => setNewSessionOpen(true)}
            onOpenSessions={() => setSidebarOpen(true)}
          />
        )}

        <StatusBar state={state} />
      </main>

      {newSessionOpen && (
        <NewSessionDialog
          defaultWorkspace={state.current?.workspace_root || runtime.workspaces[0]?.path || ""}
          workspaces={runtime.workspaces}
          listDirectory={runtime.listDirectories}
          onClose={() => setNewSessionOpen(false)}
          onCreate={(workspace) => {
            setNewSessionOpen(false);
            void runtime.createSession(workspace);
          }}
        />
      )}

      <SettingsDialog
        open={settingsOpen}
        themePreference={themePreference}
        onThemeChange={(preference) => {
          setThemePreference(preference);
          window.localStorage.setItem("xbot.theme", preference);
        }}
        sessionId={state.current?.session_id}
        threadId={state.current?.thread_id}
        loadPluginConfig={runtime.loadPluginConfig}
        updatePluginConfig={runtime.updatePluginConfig}
        onClose={closeSettings}
      />

      {helpQuery !== null && (
        <CommandHelpDialog
          commands={commands}
          initialQuery={helpQuery}
          onClose={() => setHelpQuery(null)}
          onSelect={(command) => {
            setHelpQuery(null);
            setComposerDraft((current) => ({
              id: (current?.id || 0) + 1,
              value: commandDraftValue(command),
            }));
          }}
        />
      )}

      {clearConfirmOpen && (
        <div className="dialog-backdrop" role="presentation" onMouseDown={(event) => {
          if (event.currentTarget === event.target) setClearConfirmOpen(false);
        }}>
          <section className="dialog clear-history-dialog" role="dialog" aria-modal="true" aria-labelledby="clear-history-title">
            <div className="dialog-heading">
              <div>
                <span className="eyebrow">Conversation history</span>
                <h2 id="clear-history-title">Clear this thread?</h2>
              </div>
              <button type="button" className="icon-button" title="Close" aria-label="Close clear confirmation" onClick={() => setClearConfirmOpen(false)}>
                <X size={17} />
              </button>
            </div>
            <p>This removes persisted messages from the current thread. Session settings, artifacts, and plugin state are preserved.</p>
            <div className="dialog-actions">
              <button type="button" className="secondary-button" autoFocus onClick={() => setClearConfirmOpen(false)}>Cancel</button>
              <button type="button" className="secondary-button danger" onClick={() => {
                setClearConfirmOpen(false);
                void runtime.clear();
              }}><Trash2 size={15} /> Clear history</button>
            </div>
          </section>
        </div>
      )}

      {deleteCandidate && (
        <div className="dialog-backdrop" role="presentation" onMouseDown={(event) => {
          if (event.currentTarget === event.target) setDeleteCandidate(null);
        }}>
          <section className="dialog delete-session-dialog" role="dialog" aria-modal="true" aria-labelledby="delete-session-title">
            <div className="dialog-heading">
              <div>
                <span className="eyebrow">Persisted session</span>
                <h2 id="delete-session-title">Delete this session?</h2>
              </div>
              <button type="button" className="icon-button" title="Close" aria-label="Close delete confirmation" onClick={() => setDeleteCandidate(null)}>
                <X size={17} />
              </button>
            </div>
            <p><strong>{deleteCandidate.title}</strong> and its persisted history, artifacts, and plugin state will be permanently deleted.</p>
            <code>{deleteCandidate.session_id}</code>
            <div className="dialog-actions">
              <button type="button" className="secondary-button" autoFocus onClick={() => setDeleteCandidate(null)}>Cancel</button>
              <button type="button" className="secondary-button danger" onClick={() => {
                const sessionId = deleteCandidate.session_id;
                setDeleteCandidate(null);
                void runtime.deleteSession(sessionId);
              }}><Trash2 size={15} /> Delete session</button>
            </div>
          </section>
        </div>
      )}

      {state.loading && <div className="loading-line" aria-label="Loading" />}
    </DshAppFrame>
  );
}

function localCommandResult(command: string, message: string): CommandResultData {
  return { command, status: "error", message, effects: [] };
}

function commandDraftValue(command: CommandInfo): string {
  return command.usage === command.slash ? command.slash : `${command.slash} `;
}

function splitHead(value: string): [string, string] {
  const input = value.trim();
  const separator = input.search(/\s/);
  if (separator < 0) return [input, ""];
  return [input.slice(0, separator), input.slice(separator).trim()];
}

function unquote(value: string): string {
  const input = value.trim();
  if (input.length > 1 && ((input.startsWith('"') && input.endsWith('"')) || (input.startsWith("'") && input.endsWith("'")))) {
    return input.slice(1, -1);
  }
  return input;
}

function readThemePreference(): ThemePreference {
  const value = window.localStorage.getItem("xbot.theme");
  return value === "light" || value === "dark" || value === "system" ? value : "system";
}

function NewSessionDialog({
  defaultWorkspace,
  workspaces,
  listDirectory,
  onClose,
  onCreate,
}: {
  defaultWorkspace: string;
  workspaces: readonly { workspace_id: string; path: string; title: string }[];
  listDirectory: (path?: string, signal?: AbortSignal) => Promise<DirectoryListingData>;
  onClose: () => void;
  onCreate: (workspace: string) => void;
}) {
  const [workspace, setWorkspace] = useState(defaultWorkspace);
  const [browsing, setBrowsing] = useState(false);
  if (browsing) return <DirectoryBrowser
    initialPath={workspace || undefined}
    listDirectory={listDirectory}
    onClose={() => setBrowsing(false)}
    onOpen={(path) => { setWorkspace(path); setBrowsing(false); }}
  />;
  return (
    <div className="dialog-backdrop" role="presentation" onMouseDown={(event) => {
      if (event.currentTarget === event.target) onClose();
    }}>
      <form
        className="dialog new-session-dialog"
        role="dialog"
        aria-modal="true"
        aria-labelledby="new-session-title"
        onKeyDown={(event) => {
          if (event.key === "Escape") onClose();
        }}
        onSubmit={(event) => {
          event.preventDefault();
          onCreate(workspace);
        }}
      >
        <div className="dialog-heading">
          <div>
            <span className="eyebrow">Session</span>
            <h2 id="new-session-title">New workspace</h2>
          </div>
          <button type="button" className="icon-button" title="Close" aria-label="Close" onClick={onClose}>
            <X size={17} />
          </button>
        </div>
        <label className="field-label" htmlFor="workspace-root">Workspace path</label>
        <div className="workspace-path-control">
          <input id="workspace-root" autoFocus value={workspace} onChange={(event) => setWorkspace(event.target.value)} placeholder="Server default" />
          <button type="button" className="icon-button" aria-label="Browse folders" title="Browse folders" onClick={() => setBrowsing(true)}><FolderSearch size={17} /></button>
        </div>
        {workspaces.length > 0 && <div className="workspace-quick-list" aria-label="Recent workspaces">
          {workspaces.slice(0, 5).map((item) => <button type="button" key={item.workspace_id} className={item.path === workspace ? "selected" : ""} onClick={() => setWorkspace(item.path)}><span>{item.title}</span><small>{item.path}</small></button>)}
        </div>}
        <div className="dialog-actions">
          <button type="button" className="secondary-button" onClick={onClose}>Cancel</button>
          <button type="submit" className="primary-button"><Plus size={16} /> Create</button>
        </div>
      </form>
    </div>
  );
}
