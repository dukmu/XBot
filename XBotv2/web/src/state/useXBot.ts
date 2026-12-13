import { projectEvent, projectOpened, projectTrajectory } from "./wireProjection";
import { useCallback, useEffect, useMemo, useReducer, useRef, useState, useSyncExternalStore } from "react";
import { clearOpenSession, readOpenSession, writeOpenSession } from "./openSession";
import { XBotApi, XBotApiError, isMissingSessionError } from "../api/client";
import type { InputDelivery, JsonObject, PendingInputAction } from "../api/types";
import type { CommandInfo, CommandResultData, InteractionRequest, SessionView, PluginConfigScope, ViewEvent, JobData, ThreadSummary } from "../api/types";
import type { PendingAttachment } from "../components/Composer";
import { WorkspaceManager } from "../client/WorkspaceManager";
import { SessionCatalog } from "../client/SessionCatalog";
import { RuntimeEventController } from "../client/RuntimeEventController";
import { WorkspaceCatalogController } from "../client/WorkspaceCatalogController";
import {
  type ThreadViewRolling,
  type ThreadViewState,
  applyViewEvent,
  boundTranscriptEntries,
  initialRuntimeState,
  runtimeEntry,
  runtimeReducer,
  trajectoryEntries,
  todoProjection,
} from "./runtime";
import { ActivationEventBuffer } from "./activationBuffer";
import { skillToolNames } from "./skillTools";

const apiBase = import.meta.env.VITE_XBOT_API_BASE || "/api";

export function useXBot() {
  const api = useMemo(() => new XBotApi(apiBase), []);
  const [state, dispatch] = useReducer(runtimeReducer, initialRuntimeState);
  const [view, setView] = useState<ThreadViewState | null>(null);
  const viewRef = useRef<ThreadViewState | null>(null);
  const viewRollingRef = useRef<ThreadViewRolling>({ reasoning: "", content: "" });
  const viewAbortRef = useRef<AbortController | null>(null);
  const viewStepRef = useRef(0);

  const [commands, setCommands] = useState<CommandInfo[]>([]);
  const [commandRunning, setCommandRunning] = useState(false);
  const [notification, setNotification] = useState("");
  const workspaceManager = useMemo(() => new WorkspaceManager(api), [api]);
  const sessionCatalog = useMemo(() => new SessionCatalog(api), [api]);
  const workspaces = useSyncExternalStore(workspaceManager.subscribe, workspaceManager.getSnapshot);
  const sessions = useSyncExternalStore(sessionCatalog.subscribe, sessionCatalog.getSnapshot);
  const messageControllers = useRef(new Map<AbortController, string>());
  const navigationGeneration = useRef(0);
  const threadPageGeneration = useRef(0);
  const commandInFlight = useRef(false);
  const sessionMutationInFlight = useRef(false);
  const currentSessionRef = useRef<SessionView | null>(null);
  const latestEventSequenceRef = useRef(0);
  const reconcileSessionRef = useRef<(() => void) | null>(null);
  const refreshTrajectoryRef = useRef<(() => void) | null>(null);
  const trajectoryRefreshPending = useRef(false);
  // The newest-page refresh reconciles durable records, but it also *replaces*
  // the window.  A reader who scrolled into history keeps what they are
  // reading; the records are picked up when they return to the tail.
  const atTailRef = useRef(true);
  atTailRef.current = state.atTail;
  // The callbacks that reach every visible message (`onRetry`/`onBranch`) and
  // the window controls are read through this ref: `state.current` is replaced
  // on every usage or status-slot event, so closing over it made those
  // callbacks change identity constantly and re-rendered the whole timeline
  // each time.  Actions resolve the current session when invoked instead.
  const liveStateRef = useRef(state);
  liveStateRef.current = state;
  const trajectoryEventsBuffer = useRef<ViewEvent[]>([]);
  const trajectoryRefreshInFlight = useRef(false);
  const reconcileInFlight = useRef(false);
  const activationEventsBuffer = useRef<ActivationEventBuffer | null>(null);
  const navigationBlocked = state.loading || commandRunning;
  const navigationBlockMessage = state.loading
    ? "Wait for the active session operation before switching sessions."
    : commandRunning
      ? "Wait for the active command before switching sessions."
      : "Wait for the active command before switching sessions.";
  const notify = useCallback((message: string) => setNotification(message), []);

  const reportError = useCallback((error: unknown, turnFailed = false) => {
    if (error instanceof DOMException && error.name === "AbortError") return;
    const message = error instanceof XBotApiError
      ? `${error.code}: ${error.message}`
      : error instanceof Error ? error.message : String(error);
    dispatch({ type: turnFailed ? "turn_error" : "error", message });
  }, []);

  // A background request can find that this session or thread no longer exists
  // (the server restarted, or another client deleted it).  The session the user
  // is in is already open, so the recovery is to re-open it -- showing a banner
  // for a request the user did not make only reports noise over a working chat.
  const recoverMissingSession = useCallback((error: unknown): boolean => {
    if (!isMissingSessionError(error)) return false;
    reconcileSessionRef.current?.();
    return true;
  }, []);

  const reportOrRecover = useCallback((error: unknown, turnFailed = false) => {
    if (recoverMissingSession(error)) return;
    reportError(error, turnFailed);
  }, [recoverMissingSession, reportError]);

  const runtimeEvents = useMemo(() => new RuntimeEventController(api, {
    onEvents: (events) => {
      for (const event of events) {
        latestEventSequenceRef.current = Math.max(latestEventSequenceRef.current, event.sequence);
      }
      const activationBuffer = activationEventsBuffer.current;
      if (activationBuffer !== null) {
        activationBuffer.append(events);
        return;
      }
      if (trajectoryRefreshInFlight.current) {
        trajectoryEventsBuffer.current.push(...events);
        if (events.some((event) => event.type === "history_updated")) {
          trajectoryRefreshPending.current = true;
        }
        return;
      }
      dispatch({ type: "events", events });
      if (
        viewRef.current
        && events.some((event) => (
          event.type === "assistant_message" || event.type === "assistant_message_delta"
          || event.type === "tool_started" || event.type === "tool_result"
        ))
      ) {
        setView((active: ThreadViewState | null) => (
          active ? { ...active, mainBusy: true } : active
        ));
      }
      if (events.some((event) => event.type === "history_updated")) {
        trajectoryRefreshPending.current = true;
      }
      if (
        trajectoryRefreshPending.current
        && events.some((event) => ["turn_finished", "turn_cancelled", "error"].includes(event.type))
      ) {
        refreshTrajectoryRef.current?.();
      }
    },
    onThread: (thread) => dispatch({ type: "thread_observed", thread }),
    onConnection: (connected) => dispatch({ type: "event_stream", value: connected }),
    onError: reportError,
    onResetRequired: () => {
      reconcileSessionRef.current?.();
    },
  }), [api, reportError]);
  const workspaceCatalog = useMemo(() => new WorkspaceCatalogController(
    api,
    sessionCatalog,
    workspaceManager,
    {
      onConnection: (connected) => dispatch({ type: "catalog_event_stream", value: connected }),
      onError: reportError,
    },
  ), [api, reportError, sessionCatalog, workspaceManager]);

  const resetStreamingState = useCallback(() => runtimeEvents.stop(), [runtimeEvents]);

  const startEventStream = useCallback((
    session: Pick<SessionView, "session_id" | "thread_id" | "event_cursor">,
    generation: number,
    running = false,
  ) => {
    runtimeEvents.start(session, generation, running);
  }, [runtimeEvents]);

  const activate = useCallback(async (session: SessionView, generation: number) => {
    if (generation !== navigationGeneration.current) return;
    currentSessionRef.current = session;
    writeOpenSession({
      session_id: session.session_id,
      thread_id: session.thread_id,
      workspace_root: session.workspace_root || "",
    });
    latestEventSequenceRef.current = session.event_cursor;
    threadPageGeneration.current++;
    // A trajectory request belongs to the previous thread.  Drop its raw
    // window before attaching the new stream so delayed responses cannot
    // leak events into the newly selected session.
    trajectoryEventsBuffer.current = [];
    trajectoryRefreshPending.current = false;
    trajectoryRefreshInFlight.current = false;
    resetStreamingState();
    // Attach before fetching the catalogs/history. Events received during
    // activation are held in a bounded local buffer and folded after the
    // durable trajectory baseline is installed.
    const activationBuffer = new ActivationEventBuffer();
    activationEventsBuffer.current = activationBuffer;
    dispatch({ type: "opened", session });
    startEventStream(session, generation, session.turn_status === "running");
    let resources: [import("../api/types").ThreadListPage, ThreadSummary, Awaited<ReturnType<XBotApi["listAgents"]>>, JobData[], CommandInfo[], import("../api/types").TodoItemData[], import("../api/types").TrajectoryPage];
    try {
      resources = await Promise.all([
        api.listThreads(session.session_id),
        api.getThread(session.session_id, session.thread_id),
        // Optional panels: a thread that cannot list them must not abort the
        // activation (and must not report a banner over a usable session).
        api.listAgents(session.session_id, session.thread_id).catch(() => []),
        api.listJobs(session.session_id, session.thread_id).catch(() => []),
        api.listCommands(session.session_id, session.thread_id).catch(() => []),
        listViewTodos(api, session.session_id, session.thread_id).catch(() => []),
        listViewTrajectory(api, session.session_id, session.thread_id, { limit: 160 }),
      ]);
    } catch (error) {
      if (activationEventsBuffer.current === activationBuffer) {
        activationEventsBuffer.current = null;
        resetStreamingState();
      }
      throw error;
    }
    const [threadPage, activeThread, agents, jobs, availableCommands, todos, trajectory] = resources;
    if (generation !== navigationGeneration.current) {
      if (activationEventsBuffer.current === activationBuffer) {
        activationEventsBuffer.current = null;
        resetStreamingState();
      }
      return;
    }
    if (activationEventsBuffer.current !== activationBuffer) return;
    const activation = activationBuffer.take();
    activationEventsBuffer.current = null;
    if (activation.overflowed) {
      resetStreamingState();
      throw new Error("session event activation buffer overflow; reopen the session");
    }
    dispatch({
      type: "trajectory",
      items: trajectory.items,
      nextCursor: trajectory.next_cursor,
      bufferedEvents: activation.events,
    });
    dispatch({ type: "thread_page", page: threadPage, cursor: null });
    dispatch({ type: "thread_synced", thread: activeThread });
    dispatch({ type: "agents", agents });
    dispatch({ type: "jobs", jobs });
    dispatch({ type: "todos", todos });
    setCommands(availableCommands);
    setNotification("");
    runtimeEvents.setRunning(generation, activeThread.turn_status === "running");
  }, [api, resetStreamingState, runtimeEvents, startEventStream]);
  const activateSessionRef = useRef(activate);
  activateSessionRef.current = activate;
  const refreshTrajectory = useCallback(() => {
    const current = currentSessionRef.current;
    if (!current) return;
    if (!atTailRef.current) {
      trajectoryRefreshPending.current = true;
      return;
    }
    if (trajectoryRefreshInFlight.current) {
      trajectoryRefreshPending.current = true;
      return;
    }
    trajectoryRefreshPending.current = false;
    const generation = navigationGeneration.current;
    const eventSequence = latestEventSequenceRef.current;
    trajectoryRefreshInFlight.current = true;
    trajectoryEventsBuffer.current = [];
    void listViewTrajectory(api, current.session_id, current.thread_id, { limit: 160 })
      .then((page) => {
        if (generation !== navigationGeneration.current) return;
        const bufferedEvents = trajectoryEventsBuffer.current.splice(0);
        if (eventSequence !== latestEventSequenceRef.current) {
          trajectoryRefreshPending.current = true;
        }
        dispatch({
          type: "trajectory",
          items: page.items,
          nextCursor: page.next_cursor,
          bufferedEvents,
        });
      })
      .catch((error) => {
        if (generation === navigationGeneration.current) {
          const bufferedEvents = trajectoryEventsBuffer.current.splice(0);
          if (bufferedEvents.length) dispatch({ type: "events", events: bufferedEvents });
          reportOrRecover(error);
        }
      })
      .finally(() => {
        if (generation !== navigationGeneration.current) return;
        trajectoryRefreshInFlight.current = false;
        if (trajectoryRefreshPending.current) refreshTrajectoryRef.current?.();
      });
  }, [api, reportError]);
  refreshTrajectoryRef.current = refreshTrajectory;
  const reconcileSession = useCallback(() => {
    const current = currentSessionRef.current;
    if (!current || reconcileInFlight.current) return;
    const generation = navigationGeneration.current;
    reconcileInFlight.current = true;
    void openViewSession(api, {
      sessionId: current.session_id,
      threadId: current.thread_id,
      workspaceRoot: current.workspace_root,
      mode: "resume",
    }).then((session) => activateSessionRef.current?.(session, generation))
      .catch((error) => reportOrRecover(error))
      .finally(() => {
        reconcileInFlight.current = false;
      });
  }, [api, reportError]);
  reconcileSessionRef.current = reconcileSession;

  const refreshSessions = useCallback(async () => {
    try {
      await workspaceCatalog.refresh();
    } catch (error) {
      reportError(error);
    }
  }, [workspaceCatalog, reportError]);

  const restoreAttempted = useRef(false);

  useEffect(() => {
    let alive = true;
    void (async () => {
      try {
        await api.hello();
        const [, providers] = await Promise.all([
          workspaceCatalog.start(),
          api.listProviders(),
        ]);
        if (!alive) return;
        dispatch({ type: "providers", providers: providers.providers });
        dispatch({ type: "server_reachable", value: true });
        dispatch({ type: "loading", value: false });
        const saved = readOpenSession();
        if (!saved || restoreAttempted.current) return;
        restoreAttempted.current = true;
        // Resume the session this browser had open. The resume response replays
        // unanswered interactions, so an approval dialog survives a reload.
        const generation = ++navigationGeneration.current;
        try {
          const session = await openViewSession(api, {
            sessionId: saved.session_id,
            threadId: saved.thread_id,
            workspaceRoot: saved.workspace_root || undefined,
            mode: "resume",
          });
          if (!alive || generation !== navigationGeneration.current) return;
          await activate(session, generation);
        } catch (error) {
          clearOpenSession();
          if (alive && generation === navigationGeneration.current) reportError(error);
        }
      } catch (error) {
        if (alive) reportError(error);
      }
    })();
    return () => {
      alive = false;
      workspaceCatalog.stop();
      runtimeEvents.stop();
      for (const controller of messageControllers.current.keys()) controller.abort();
    };
  }, [activate, api, workspaceCatalog, reportError, runtimeEvents]);

  const openExistingSession = useCallback(async (sessionId?: string, workspaceRoot?: string) => {
    if (navigationBlocked || commandInFlight.current) {
      notify(navigationBlockMessage);
      return;
    }
    const id = sessionId || state.current?.session_id;
    if (!id) return;
    const previous = state.current;
    const generation = ++navigationGeneration.current;
    resetStreamingState();
    currentSessionRef.current = null;
    reconcileInFlight.current = false;
    dispatch({ type: "loading", value: true });
    try {
      const page = await api.listThreads(id, { kind: "main", limit: 1 });
      if (generation !== navigationGeneration.current) return;
      const mainThread = page.threads[0];
      if (!mainThread) throw new Error(`Session ${id} has no resumable threads`);
      const session = await openViewSession(api, {
        sessionId: id,
        threadId: mainThread.thread_id,
        workspaceRoot: workspaceRoot?.trim() || mainThread.workspace_root,
        mode: "resume",
      });
      if (generation !== navigationGeneration.current) return;
      await activate(session, generation);
      if (generation === navigationGeneration.current) await refreshSessions();
    } catch (error) {
      if (generation === navigationGeneration.current) {
        if (previous) startEventStream(previous, generation);
        reportError(error);
      }
    } finally {
      if (generation === navigationGeneration.current) dispatch({ type: "loading", value: false });
    }
  }, [activate, api, navigationBlockMessage, navigationBlocked, notify, refreshSessions, reportError, resetStreamingState, startEventStream, state.current]);

  const createSession = useCallback(async (workspaceRoot: string) => {
    const requestedWorkspace = workspaceRoot.trim();
    const targetWorkspace = requestedWorkspace
      || state.current?.workspace_root
      || workspaces.items[0]?.path
      || "";
    if (navigationBlocked) {
      notify(navigationBlockMessage);
      return;
    }
    const previous = state.current;
    const generation = ++navigationGeneration.current;
    resetStreamingState();
    currentSessionRef.current = null;
    reconcileInFlight.current = false;
    dispatch({ type: "loading", value: true });
    try {
      if (targetWorkspace) await workspaceManager.create(targetWorkspace);
      if (generation !== navigationGeneration.current) return;
      const session = await openViewSession(api, {
        workspaceRoot: targetWorkspace || undefined,
        mode: "new",
      });
      if (generation !== navigationGeneration.current) return;
      await activate(session, generation);
      if (generation === navigationGeneration.current) await refreshSessions();
    } catch (error) {
      if (generation === navigationGeneration.current) {
        if (previous) startEventStream(previous, generation);
        reportError(error);
      }
    } finally {
      if (generation === navigationGeneration.current) dispatch({ type: "loading", value: false });
    }
  }, [activate, api, resetStreamingState, workspaceCatalog, navigationBlockMessage, navigationBlocked, notify, openExistingSession, refreshSessions, reportError, startEventStream, state.current, workspaceManager, workspaces]);

  const renameWorkspace = useCallback(async (workspaceId: string, title: string) => {
    try {
      await workspaceManager.rename(workspaceId, title);
    } catch (error) {
      reportError(error);
    }
  }, [reportError, workspaceManager]);

  const deleteWorkspace = useCallback(async (workspaceId: string) => {
    try {
      await workspaceManager.delete(workspaceId);
    } catch (error) {
      reportError(error);
    }
  }, [reportError, workspaceManager]);

  const moveWorkspace = useCallback(async (workspaceId: string, direction: -1 | 1) => {
    try {
      await workspaceManager.move(workspaceId, direction);
    } catch (error) {
      reportError(error);
    }
  }, [reportError, workspaceManager]);

  const setSessionArchived = useCallback(async (sessionId: string, archived: boolean) => {
    try {
      await workspaceManager.setSessionArchived(sessionId, archived);
      await sessionCatalog.refresh();
    } catch (error) {
      reportError(error);
    }
  }, [reportError, workspaceManager, sessionCatalog]);

  const moveSession = useCallback(async (
    workspaceId: string,
    sessionId: string,
    direction: -1 | 1,
  ) => {
    try {
      await workspaceManager.moveSession(workspaceId, sessions.items.map((item) => item.session_id), sessionId, direction);
      await sessionCatalog.refresh();
    } catch (error) {
      reportError(error);
    }
  }, [reportError, workspaceManager, sessionCatalog, sessions.items]);

  const pageThreads = useCallback(async (direction: "previous" | "next" | "refresh") => {
    const current = state.current;
    const cursor = direction === "previous" ? state.threadPreviousCursor
      : direction === "next" ? state.threadNextCursor : state.threadCursor;
    if (!current || (direction !== "refresh" && !cursor) || state.threadPageLoading) return;
    const navigation = navigationGeneration.current;
    const generation = ++threadPageGeneration.current;
    dispatch({ type: "thread_page_loading", value: true });
    try {
      const page = await api.listThreads(current.session_id, { cursor });
      if (navigation === navigationGeneration.current && generation === threadPageGeneration.current) {
        dispatch({ type: "thread_page", page, cursor });
      }
    } catch (error) {
      if (navigation === navigationGeneration.current && generation === threadPageGeneration.current) {
        dispatch({ type: "thread_page_loading", value: false });
        reportError(error);
      }
    }
  }, [api, reportError, state.current, state.threadCursor, state.threadPreviousCursor, state.threadNextCursor, state.threadPageLoading]);

  const resumeSession = openExistingSession;

  const listDirectories = useCallback((path?: string, signal?: AbortSignal) => (
    api.listDirectories(path, signal)
  ), [api]);

  const loadPluginConfig = useCallback((sessionId: string, threadId: string, scope: PluginConfigScope) => (
    api.listPluginConfig(sessionId, threadId, scope)
  ), [api]);

  const updatePluginConfig = useCallback((
    sessionId: string,
    threadId: string,
    pluginId: string,
    scope: PluginConfigScope,
    revision: string,
    config: Record<string, unknown>,
  ) => api.updatePluginConfig(sessionId, threadId, pluginId, scope, revision, config), [api]);

  const selectThread = useCallback(async (thread: ThreadSummary) => {
    if (!state.current || thread.thread_id === state.current.thread_id) return;
    if (navigationBlocked) {
      notify(state.loading
        ? "Wait for the active session operation before switching threads."
        : commandRunning
          ? "Wait for the active command before switching threads."
          : "Finish or interrupt the active turn before switching threads.");
      return;
    }
    const previous = state.current;
    const generation = ++navigationGeneration.current;
    resetStreamingState();
    currentSessionRef.current = null;
    reconcileInFlight.current = false;
    dispatch({ type: "loading", value: true });
    try {
      const session = thread.kind === "main"
        ? await openViewSession(api, {
          sessionId: state.current.session_id,
          threadId: thread.thread_id,
          workspaceRoot: thread.workspace_root,
          mode: "resume",
        })
        : await openSubagentThread(api, state.current.thread_id, state.current.session_id, thread);
      if (generation !== navigationGeneration.current) return;
      await activate(session, generation);
    } catch (error) {
      if (generation === navigationGeneration.current) {
        startEventStream(previous, generation);
        reportError(error);
      }
    } finally {
      if (generation === navigationGeneration.current) dispatch({ type: "loading", value: false });
    }
  }, [activate, api, commandRunning, navigationBlocked, notify, reportError, resetStreamingState, startEventStream, state.current, state.loading]);

  const closeThreadView = useCallback(() => {
    viewStepRef.current += 1;
    viewAbortRef.current?.abort();
    viewAbortRef.current = null;
    viewRef.current = null;
    setView(null);
  }, []);

  const loadViewEarlier = useCallback(async () => {
    const active = viewRef.current;
    if (!active || active.loadingOlder || !active.olderCursor) return;
    const current = currentSessionRef.current;
    if (!current) return;
    const step = viewStepRef.current;
    viewRef.current = { ...active, loadingOlder: true };
    setView({ ...viewRef.current });
    try {
      const trajectory = await listViewTrajectory(api, current.session_id, active.threadId, {
        cursor: active.olderCursor,
        limit: 160,
      });
      if (step !== viewStepRef.current) return;
      viewRef.current = {
        ...viewRef.current!,
        entries: boundTranscriptEntries(
          [...trajectoryEntries(trajectory.items), ...viewRef.current!.entries],
          false,
        ),
        olderCursor: trajectory.next_cursor,
        loadingOlder: false,
        atTail: false,
      };
      setView({ ...viewRef.current });
    } catch (error) {
      if (step === viewStepRef.current) {
        viewRef.current = { ...viewRef.current!, loadingOlder: false };
        setView({ ...viewRef.current });
      }
    }
  }, [api]);

  const openThreadView = useCallback(async (thread: ThreadSummary) => {
    const current = state.current;
    if (!current || thread.thread_id === current.thread_id) return;
    closeThreadView();
    const sessionId = current.session_id;
    const step = viewStepRef.current;
    viewRollingRef.current = { reasoning: "", content: "" };
    viewRef.current = {
      threadId: thread.thread_id,
      title: thread.agent || thread.thread_id,
      entries: [],
      cursor: 0,
      mainBusy: false,
      olderCursor: null,
      loadingOlder: false,
      atTail: true,
    };
    setView({ ...viewRef.current });
    const reconcile = async (cursorAfter: number) => {
      try {
        const trajectory = await listViewTrajectory(api, sessionId, thread.thread_id, { limit: 160 });
        if (step !== viewStepRef.current) return;
        viewRollingRef.current = { reasoning: "", content: "" };
        viewRef.current = {
          ...viewRef.current!,
          entries: boundTranscriptEntries(trajectoryEntries(trajectory.items), true),
          cursor: cursorAfter,
          olderCursor: trajectory.next_cursor,
          loadingOlder: false,
          atTail: true,
        };
        setView({ ...viewRef.current });
      } catch (error) {
        if (step === viewStepRef.current) {
          viewRef.current = {
            ...viewRef.current!,
            entries: boundTranscriptEntries(
              [...viewRef.current!.entries, runtimeEntry("view", "error", `history reload failed: ${error instanceof Error ? error.message : String(error)}`, `view:error:${step}`)],
              viewRef.current!.atTail,
            ),
          };
          setView({ ...viewRef.current });
        }
      }
    };
    let opened: SessionView;
    try {
      opened = await openSubagentThread(api, current.thread_id, sessionId, thread);
    } catch (error) {
      if (step === viewStepRef.current) {
        closeThreadView();
        reportError(error);
      }
      return;
    }
    await reconcile(opened.event_cursor);
    if (step !== viewStepRef.current) return;
    const controller = new AbortController();
    viewAbortRef.current = controller;
    let cursor = opened.event_cursor;
    try {
      while (step === viewStepRef.current && !controller.signal.aborted) {
        try {
          for await (const event of api.streamEvents(sessionId, thread.thread_id, cursor, controller.signal)) {
            if (step !== viewStepRef.current) return;
            if (event.sequence <= cursor) continue;
            if (event.sequence !== cursor + 1) {
              const snapshot = await openSubagentThread(api, current.thread_id, sessionId, thread);
              cursor = snapshot.event_cursor;
              await reconcile(cursor);
              break;
            }
            cursor = event.sequence;
            viewRef.current = {
              ...viewRef.current!,
              cursor,
              entries: boundTranscriptEntries(
                applyViewEvent(viewRef.current!.entries, projectEvent(event, (id) => api.artifactUrl(sessionId, thread.thread_id, id)), viewRollingRef.current),
                viewRef.current!.atTail,
              ),
            };
            setView({ ...viewRef.current });
          }
        } catch (error) {
          if (!(error instanceof XBotApiError) || error.code !== "session_event_cursor_expired") throw error;
          const snapshot = await openSubagentThread(api, current.thread_id, sessionId, thread);
          cursor = snapshot.event_cursor;
          await reconcile(cursor);
        }
      }
    } catch (error) {
      if (step === viewStepRef.current) {
        viewRef.current = {
          ...viewRef.current!,
          entries: boundTranscriptEntries(
            [
              ...viewRef.current!.entries,
              runtimeEntry("view", "stream", `thread stream ended: ${error instanceof Error ? error.message : String(error)}`, `view:stream:${step}`),
            ],
            viewRef.current!.atTail,
          ),
        };
        setView({ ...viewRef.current });
      }
    }
  }, [api, closeThreadView, reportError, state.current]);

  const sendMessage = useCallback(async (
    rawContent: string,
    attachments: PendingAttachment[] = [],
    delivery?: InputDelivery,
  ): Promise<boolean> => {
    const current = state.current;
    const generation = navigationGeneration.current;
    const content = rawContent.trim();
    if (state.viewingSubagent) {
      notify("Subagent threads are read-only; switch to the main thread to chat.");
      return false;
    }
    if (!current || state.loading || (!content && attachments.length === 0)) return false;
    const requestId = crypto.randomUUID();
    const requestTarget = `${current.session_id}\n${current.thread_id}`;
    const showDraftInTranscript = delivery === "steer" || (
      delivery === undefined && !state.turnRunning
      && ![...messageControllers.current.values()].includes(requestTarget)
    );
    if (showDraftInTranscript) {
      dispatch({
        type: "user_message",
        id: requestId,
        content,
        images: attachments.map((attachment) => ({ label: attachment.name, src: attachment.preview })),
      });
    } else if (delivery !== undefined) {
      // Queue insertion is intentionally visible before the POST stream
      // completes.  The session event stream remains authoritative and will
      // replace this projection with queue_updated; this only removes the
      // network round-trip gap in the composer.
      dispatch({
        type: "pending_inputs",
        items: [
          ...state.pendingInputs,
          {
            message_id: requestId,
            content,
            target: delivery === "queue" ? "next-turn" : "next-step",
            media_count: attachments.filter((item) => item.media_type.startsWith("image/")).length,
            artifact_count: attachments.filter((item) => !item.media_type.startsWith("image/")).length,
          },
        ],
      });
    }
    const controller = new AbortController();
    messageControllers.current.set(controller, requestTarget);
    try {
      await api.sendMessage(
        current.session_id,
        current.thread_id,
        content,
        attachments
          .filter((attachment) => attachment.media_type.startsWith("image/"))
          .map(({ data, media_type, name }) => ({ data, media_type, name })),
        attachments
          .filter((attachment) => !attachment.media_type.startsWith("image/"))
          .map(({ data, media_type, name }) => ({ data, media_type, name })),
        controller.signal,
        requestId,
        delivery,
      );
      return true;
    } catch (error) {
      if (generation === navigationGeneration.current && showDraftInTranscript) {
        dispatch({ type: "user_message_failed", id: requestId });
      }
      if (generation === navigationGeneration.current && !showDraftInTranscript && delivery !== undefined) {
        dispatch({ type: "pending_input_failed", messageId: requestId });
      }
      if (generation === navigationGeneration.current) reportError(error, showDraftInTranscript);
      return false;
    } finally {
      messageControllers.current.delete(controller);
    }
  }, [api, reportError, state.current, state.loading, state.pendingInputs, state.turnRunning, state.viewingSubagent]);

  const updatePendingInput = useCallback(async (
    messageId: string,
    action: PendingInputAction,
  ): Promise<boolean> => {
    const current = state.current;
    if (!current) return false;
    try {
      const result = await api.updatePendingInput(
        current.session_id,
        current.thread_id,
        messageId,
        action,
      );
      dispatch({ type: "pending_inputs", items: result.items });
      return true;
    } catch (error) {
      reportError(error);
      return false;
    }
  }, [api, reportError, state.current]);

  // Ported whole-queue gesture (dsh `steerQueue`): steer every still-queued
  // message into the running turn in FIFO order. A row the host already steered
  // or claimed converges silently, so repeated chords are a no-op; only a
  // genuine failure surfaces as one notice.
  const steerAllPending = useCallback(async (): Promise<void> => {
    const live = liveStateRef.current;
    const current = live.current;
    if (!current) return;
    const queued = live.pendingInputs.filter((item) => item.target === "next-turn");
    for (const item of queued) {
      try {
        const result = await api.updatePendingInput(
          current.session_id,
          current.thread_id,
          item.message_id,
          { action: "steer" },
        );
        dispatch({ type: "pending_inputs", items: result.items });
      } catch (error) {
        if (!isMissingSessionError(error)) reportError(error);
        return;
      }
    }
  }, [api, reportError]);

  const retryLast = useCallback(async () => {
    const live = liveStateRef.current;
    if (live.turnRunning || !live.current) return;
    const current = live.current;
    const generation = navigationGeneration.current;
    const controller = new AbortController();
    messageControllers.current.set(controller, `${current.session_id}\n${current.thread_id}`);
    try {
      await api.regenerateMessage(
        current.session_id,
        current.thread_id,
        controller.signal,
      );
    } catch (error) {
      if (generation === navigationGeneration.current) reportError(error, true);
    } finally {
      messageControllers.current.delete(controller);
    }
  }, [api, reportError, runtimeEvents, messageControllers]);

  /**
   * Return the window to the newest records after the reader moved back into
   * history.  Everything newer than the retained window is re-fetched as one
   * page: forward paging would need an `after` anchor the protocol does not
   * have, and the reader asked for the tail, not for the region they skipped.
   */
  const loadLatest = useCallback(async () => {
    const live = liveStateRef.current;
    const current = live.current;
    if (!current || live.historyLoading) return;
    const generation = navigationGeneration.current;
    dispatch({ type: "history_loading", value: true });
    try {
      const page = await listViewTrajectory(api, current.session_id, current.thread_id, { limit: 160 });
      if (generation !== navigationGeneration.current) return;
      dispatch({
        type: "trajectory",
        items: page.items,
        nextCursor: page.next_cursor,
      });
    } catch (error) {
      if (generation === navigationGeneration.current) reportOrRecover(error);
    } finally {
      if (generation === navigationGeneration.current) {
        dispatch({ type: "history_loading", value: false });
      }
    }
  }, [api, reportOrRecover]);

  const loadEarlier = useCallback(async () => {
    const live = liveStateRef.current;
    const current = live.current;
    const anchor = live.windowAnchor;
    const cursor = live.historyCursor;
    if (!current || live.historyLoading) return;
    if (live.trajectoryLoaded && anchor === null) {
      // The retained window is live output with no durable position, so there
      // is nothing to page back from yet.  Re-anchor on the newest page; the
      // records the reader wanted are behind it and the next request reaches
      // them from a known position.
      await loadLatest();
      return;
    }
    if (anchor === null && !cursor) return;
    const generation = navigationGeneration.current;
    dispatch({ type: "history_loading", value: true });
    try {
      // The window's own anchor is authoritative: trimming invalidates the
      // cursor offset, and paging from a stale offset would skip records.
      const page = await listViewTrajectory(api, current.session_id, current.thread_id, {
        before: anchor ?? undefined,
        cursor: anchor === null ? cursor ?? undefined : undefined,
        limit: 80,
      });
      if (generation !== navigationGeneration.current) return;
      dispatch({
        type: "trajectory_prepend",
        items: page.items,
        nextCursor: page.next_cursor,
        expectedAnchor: anchor,
      });
    } catch (error) {
      if (generation === navigationGeneration.current) {
        if (error instanceof XBotApiError && error.code === "invalid_cursor") {
          reconcileSessionRef.current?.();
        } else {
          reportOrRecover(error);
        }
      }
    } finally {
      if (generation === navigationGeneration.current) {
        dispatch({ type: "history_loading", value: false });
      }
    }
  }, [api, loadLatest, reportError]);

  // How often a running turn is checked against the server while it is not
  // reporting progress.  A terminal frame can be lost while the event stream is
  // reconnecting, and the spinner would then stay up over a finished reply.
  const TURN_WATCHDOG_MS = 5000;

  useEffect(() => {
    const current = state.current;
    if (!state.turnRunning || !current) return;
    const generation = navigationGeneration.current;
    const timer = window.setInterval(() => {
      void api.getThread(current.session_id, current.thread_id)
        .then((thread) => {
          if (generation !== navigationGeneration.current) return;
          if (thread.turn_status !== "running") dispatch({ type: "thread_synced", thread });
        })
        .catch((error) => {
          if (generation === navigationGeneration.current) recoverMissingSession(error);
        });
    }, TURN_WATCHDOG_MS);
    return () => window.clearInterval(timer);
  }, [api, recoverMissingSession, state.current, state.turnRunning]);

  const interrupt = useCallback(async () => {
    if (!state.current) return;
    try {
      await api.interrupt(state.current.session_id, state.current.thread_id);
    } catch (error) {
      reportError(error);
    }
  }, [api, reportError, state.current]);

  const resolveInteraction = useCallback(async (
    request: InteractionRequest,
    answer: unknown,
    scope: "once" | "session" = "once",
  ) => {
    if (!state.current) return;
    try {
      if (request.kind === "permission") {
        await api.respondPermission(
          state.current.session_id,
          state.current.thread_id,
          request.request_id,
          answer as "allow" | "deny",
          scope,
        );
      } else {
        await api.respondUserInput(
          state.current.session_id,
          state.current.thread_id,
          request.request_id,
          answer,
        );
      }
      dispatch({ type: "interaction_resolved", requestId: request.request_id });
    } catch (error) {
      reportError(error);
    }
  }, [api, reportError, state.current]);

  const selectAgent = useCallback(async (name: string) => {
    if (!state.current || state.turnRunning) return;
    const generation = navigationGeneration.current;
    try {
      const result = await api.selectAgent(state.current.session_id, state.current.thread_id, name);
      if (generation !== navigationGeneration.current) return;
      dispatch({
        type: "agent_selected",
        agent: result.agent,
        provider: result.provider,
        model: result.model,
        modelMode: result.model_mode,
        contextWindow: result.context_window,
      });
    } catch (error) {
      if (generation === navigationGeneration.current) reportError(error);
    }
  }, [api, reportError, state.current, state.turnRunning]);

  const selectProvider = useCallback(async (name: string, model?: string) => {
    if (!state.current || state.turnRunning) return;
    const generation = navigationGeneration.current;
    try {
      const result = await api.selectProvider(
        state.current.session_id,
        state.current.thread_id,
        name,
        model,
      );
      if (generation !== navigationGeneration.current) return;
      dispatch({
        type: "provider_selected",
        provider: result.provider,
        model: result.model,
        modelMode: result.model_mode,
      });
    } catch (error) {
      if (generation === navigationGeneration.current) reportError(error);
    }
  }, [api, reportError, state.current, state.turnRunning]);

  const selectEffort = useCallback(async (effort: string) => {
    if (!state.current || state.turnRunning) return;
    const generation = navigationGeneration.current;
    try {
      const result = await api.selectEffort(
        state.current.session_id,
        state.current.thread_id,
        effort,
      );
      if (generation !== navigationGeneration.current) return;
      dispatch({ type: "effort_selected", modelMode: result.model_mode });
    } catch (error) {
      if (generation === navigationGeneration.current) reportError(error);
    }
  }, [api, reportError, state.current, state.turnRunning]);

  const undo = useCallback(async (count = 1) => {
    if (!state.current) return;
    if (state.turnRunning) {
      notify("Finish or interrupt the active turn before changing history.");
      return;
    }
    const current = state.current;
    const generation = navigationGeneration.current;
    try {
      await api.undoHistory(current.session_id, current.thread_id, count);
      if (generation !== navigationGeneration.current) return;
      refreshTrajectory();
      const thread = await api.getThread(current.session_id, current.thread_id);
      if (generation !== navigationGeneration.current) return;
      dispatch({ type: "thread_synced", thread });
      await refreshSessions();
    } catch (error) {
      if (generation === navigationGeneration.current) reportError(error);
    }
  }, [api, notify, refreshSessions, refreshTrajectory, reportError, state.current, state.turnRunning]);

  const clear = useCallback(async () => {
    if (!state.current) return;
    if (state.turnRunning) {
      notify("Finish or interrupt the active turn before changing history.");
      return;
    }
    const current = state.current;
    const generation = navigationGeneration.current;
    try {
      await api.clearHistory(current.session_id, current.thread_id);
      if (generation !== navigationGeneration.current) return;
      refreshTrajectory();
      const thread = await api.getThread(current.session_id, current.thread_id);
      if (generation !== navigationGeneration.current) return;
      dispatch({ type: "thread_synced", thread });
      await refreshSessions();
    } catch (error) {
      if (generation === navigationGeneration.current) reportError(error);
    }
  }, [api, notify, refreshSessions, refreshTrajectory, reportError, state.current, state.turnRunning]);

  const forkSession = useCallback(async (sessionId: string) => {
    if (navigationBlocked) {
      notify(state.loading
        ? "Wait for the active session operation before forking a session."
        : commandRunning
          ? "Wait for the active command before forking a session."
          : "Finish or interrupt the active turn before forking a session.");
      return;
    }
    if (sessionMutationInFlight.current) {
      notify("Another session operation is still running.");
      return;
    }
    const generation = navigationGeneration.current;
    sessionMutationInFlight.current = true;
    dispatch({ type: "loading", value: true });
    try {
      const result = await api.forkSession(sessionId);
      if (generation !== navigationGeneration.current) return;
      await resumeSession(result.session_id);
    } catch (error) {
      if (generation === navigationGeneration.current) reportError(error);
    } finally {
      sessionMutationInFlight.current = false;
      if (generation === navigationGeneration.current) dispatch({ type: "loading", value: false });
    }
  }, [api, commandRunning, navigationBlocked, notify, reportError, resumeSession, state.loading]);

  const fork = useCallback(async () => {
    const current = liveStateRef.current.current;
    if (current) await forkSession(current.session_id);
  }, [forkSession]);

  const deleteSession = useCallback(async (sessionId: string) => {
    const deletingCurrent = state.current?.session_id === sessionId;
    if (deletingCurrent && navigationBlocked) {
      notify(state.loading
        ? "Wait for the active session operation before deleting this session."
        : commandRunning
          ? "Wait for the active command before deleting this session."
          : "Finish or interrupt the active turn before deleting this session.");
      return;
    }
    if (sessionMutationInFlight.current) {
      notify("Another session operation is still running.");
      return;
    }
    const generation = navigationGeneration.current;
    sessionMutationInFlight.current = true;
    dispatch({ type: "loading", value: true });
    try {
      await api.deleteSession(sessionId);
      if (generation !== navigationGeneration.current) return;
      await sessionCatalog.remove(sessionId);
      await workspaceManager.refresh();
      if (generation !== navigationGeneration.current) return;
      if (deletingCurrent) {
        ++navigationGeneration.current;
        currentSessionRef.current = null;
        reconcileInFlight.current = false;
        clearOpenSession();
        resetStreamingState();
        setCommands([]);
        setNotification("");
      }
      dispatch({ type: "session_deleted", sessionId });
    } catch (error) {
      if (generation === navigationGeneration.current) reportError(error);
    } finally {
      sessionMutationInFlight.current = false;
      if (generation === navigationGeneration.current) dispatch({ type: "loading", value: false });
    }
  }, [api, commandRunning, navigationBlocked, notify, reportError, resetStreamingState, sessionCatalog, state.current, state.loading, workspaceManager]);

  const renameSession = useCallback(async (sessionId: string, title: string) => {
    try {
      await sessionCatalog.rename(sessionId, title);
    } catch (error) {
      reportError(error);
    }
  }, [reportError, sessionCatalog]);

  const runServerCommand = useCallback(async (
    command: CommandInfo,
    raw: string,
  ): Promise<CommandResultData | null> => {
    const current = state.current;
    const generation = navigationGeneration.current;
    if (!current) return null;
    if (state.turnRunning) {
      notify("Finish or interrupt the active turn before running a command.");
      return null;
    }
    if (commandInFlight.current) {
      notify("Another command is still running.");
      return null;
    }
    if (command.kind === "prompt") {
      await sendMessage(raw);
      return null;
    }
    commandInFlight.current = true;
    setCommandRunning(true);
    try {
      const result = await api.runCommand(current.session_id, current.thread_id, command.name, raw);
      if (generation !== navigationGeneration.current) return null;
      if (result.data.status === "error") return result.data;
      const effects = new Set(result.data.effects);
      try {
        const [trajectory, thread, agents, jobs, availableCommands] = await Promise.all([
          effects.has("history") ? listViewTrajectory(api,
            current.session_id,
            current.thread_id,
            { limit: 160 },
          ) : null,
          effects.has("thread") ? api.getThread(current.session_id, current.thread_id) : null,
          effects.has("agents") ? api.listAgents(current.session_id, current.thread_id) : null,
          effects.has("jobs") ? api.listJobs(current.session_id, current.thread_id) : null,
          effects.has("commands") ? api.listCommands(current.session_id, current.thread_id) : null,
          effects.has("sessions") ? sessionCatalog.refresh() : null,
        ]);
        if (generation !== navigationGeneration.current) return null;
        if (trajectory) dispatch({
          type: "trajectory",
          items: trajectory.items,
          nextCursor: trajectory.next_cursor,
        });
        if (thread) {
          dispatch({ type: "thread_synced", thread });
        }
        if (agents) dispatch({ type: "agents", agents });
        if (jobs) dispatch({ type: "jobs", jobs });
        if (availableCommands) setCommands(availableCommands);
      } catch (error) {
        if (generation === navigationGeneration.current) {
          reportError(new Error(`/${command.name} completed, but Web state refresh failed: ${error instanceof Error ? error.message : String(error)}`));
        }
        return result.data;
      }
      return result.data;
    } catch (error) {
      if (generation === navigationGeneration.current) reportError(error);
      return null;
    } finally {
      commandInFlight.current = false;
      setCommandRunning(false);
    }
  }, [api, notify, reportError, sendMessage, sessionCatalog, state.current, state.threads, state.turnRunning]);

  const stopJob = useCallback(async (jobId: string) => {
    if (!state.current) return;
    const generation = navigationGeneration.current;
    try {
      const result = await api.stopJob(state.current.session_id, state.current.thread_id, jobId);
      if (generation !== navigationGeneration.current) return;
      for (const job of result.jobs) dispatch({ type: "remove_job", jobId: job.id });
    } catch (error) {
      if (generation === navigationGeneration.current) reportError(error);
    }
  }, [api, reportError, state.current]);

  const stopAllJobs = useCallback(async () => {
    if (!state.current) return;
    const generation = navigationGeneration.current;
    try {
      const result = await api.stopAllJobs(state.current.session_id, state.current.thread_id);
      if (generation !== navigationGeneration.current) return;
      for (const job of result.jobs) dispatch({ type: "remove_job", jobId: job.id });
    } catch (error) {
      if (generation === navigationGeneration.current) reportError(error);
    }
  }, [api, reportError, state.current]);

  // Whether records exist beyond the retained window: either the reader moved
  // back into history (`!atTail`) or live output arrived while they were there
  // (`pendingNewer`).  Both mean "jump to latest" has something to fetch.
  const olderCursor = state.windowAnchor === null
    ? state.historyCursor
    : state.windowAnchor > 1 ? String(state.windowAnchor) : null;
  const hasNewer = !state.atTail || state.pendingNewer > 0;

  const updateSessionSandbox = useCallback(async (preset: { sandbox: JsonObject; paths: JsonObject }) => {
    const current = liveStateRef.current.current;
    if (!current?.status_slots.sandbox) return;
    const generation = navigationGeneration.current;
    const { session_id: sessionId, thread_id: threadId } = current;
    try {
      const config = await api.listPluginConfig(sessionId, threadId, "session");
      if (generation !== navigationGeneration.current) return;
      const sandbox = config.plugins.find((plugin) => plugin.plugin_id === "sandbox");
      const permissions = config.plugins.find((plugin) => plugin.plugin_id === "permissions");
      if (!sandbox?.editable || !permissions?.editable) throw new Error("Access settings are unavailable");
      const paths = permissions.scope_config.paths;
      const scopePaths = paths && typeof paths === "object" && !Array.isArray(paths) ? paths : {};
      await api.updatePluginConfigs(
        sessionId, threadId, "session", config.revision, {
          sandbox: { ...sandbox.scope_config, ...preset.sandbox },
          permissions: { ...permissions.scope_config, paths: { ...scopePaths, ...preset.paths } },
        },
      );
      const thread = await api.getThread(sessionId, threadId);
      if (generation === navigationGeneration.current) dispatch({ type: "thread_observed", thread });
    } catch (error) {
      if (generation === navigationGeneration.current) reportOrRecover(error);
    }
  }, [api, reportOrRecover]);

  // Skill tool names: the transcript renders a skill call with the ported row,
  // and the tool catalog's namespace is the only thing that identifies one.
  const [skillTools, setSkillTools] = useState<string[]>([]);
  const loadSkillTools = useCallback(async () => {
    const current = liveStateRef.current.current;
    if (!current) return;
    try {
      setSkillTools(skillToolNames((await api.listTools(current.session_id, current.thread_id)).tools));
    } catch (error) {
      recoverMissingSession(error);
    }
  }, [api, recoverMissingSession]);

  useEffect(() => {
    if (!state.current) {
      setSkillTools([]);
      return;
    }
    void loadSkillTools();
  }, [loadSkillTools, state.current?.session_id, state.current?.thread_id]);

  return {
    state,
    skillTools,
    updateSessionSandbox,
    olderCursor,
    hasNewer,
    sessions: sessions.items,
    workspaces: workspaces.items,
    catalog: sessions,
    workspacePage: workspaces,
    selectCatalog: (scope: import("../client/SessionCatalog").SessionScope) => sessionCatalog.select(scope).catch(reportError),
    nextSessions: () => sessionCatalog.next().catch(reportError),
    previousSessions: () => sessionCatalog.back().catch(reportError),
    nextWorkspaces: () => workspaceManager.next().catch(reportError),
    previousWorkspaces: () => workspaceManager.back().catch(reportError),
    commands,
    commandRunning,
    notification,
    createSession,
    resumeSession,
    selectThread,
    pageThreads,
    openThreadView,
    closeThreadView,
    loadViewEarlier,
    view,
    sendMessage,
    updatePendingInput,
    steerAllPending,
    retryLast,
    loadEarlier,
    loadLatest,
    interrupt,
    resolveInteraction,
    selectAgent,
    selectProvider,
    selectEffort,
    undo,
    clear,
    fork,
    forkSession,
    deleteSession,
    renameSession,
    renameWorkspace,
    deleteWorkspace,
    moveWorkspace,
    moveSession,
    setSessionArchived,
    runServerCommand,
    stopJob,
    stopAllJobs,
    refreshSessions,
    listDirectories,
    loadPluginConfig,
    updatePluginConfig,
    clearNotification: () => setNotification(""),
    clearError: () => dispatch({ type: "clear_error" }),
  };
}

async function openSubagentThread(
  api: XBotApi,
  currentThreadId: string,
  sessionId: string,
  thread: ThreadSummary,
): Promise<SessionView> {
  if (currentThreadId !== thread.parent_thread_id) {
    await openViewSession(api, { sessionId, threadId: thread.parent_thread_id, mode: "resume" });
  }
  return openViewThread(api, sessionId, thread);
}

async function openViewSession(api: XBotApi, options: Parameters<XBotApi["openSession"]>[0]): Promise<SessionView> {
  const opened = await api.openSession(options);
  const summary = await api.getThread(opened.key.session_id, opened.key.thread_id);
  return projectOpened(opened, summary, (id) => api.artifactUrl(opened.key.session_id, opened.key.thread_id, id));
}

async function openViewThread(api: XBotApi, sessionId: string, thread: ThreadSummary): Promise<SessionView> {
  const opened = await api.openThread(sessionId, thread);
  const summary = await api.getThread(opened.key.session_id, opened.key.thread_id);
  return projectOpened(opened, summary, (id) => api.artifactUrl(opened.key.session_id, opened.key.thread_id, id));
}

async function listViewTrajectory(api: XBotApi, sessionId: string, threadId: string, options: Parameters<XBotApi["listTrajectory"]>[2]) {
  return projectTrajectory(await api.listTrajectory(sessionId, threadId, options), (id) => api.artifactUrl(sessionId, threadId, id));
}

async function listViewTodos(api: XBotApi, sessionId: string, threadId: string) {
  return todoProjection(await api.listTodos(sessionId, threadId) as unknown as import("../api/types").JsonObject);
}
