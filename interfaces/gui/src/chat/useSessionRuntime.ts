import { useCallback, useMemo, useRef, useState, useEffect, useEffectEvent, useLayoutEffect } from "react";
import { useExternalStoreRuntime, type AppendMessage, type ExternalStoreAdapter, type ThreadMessageLike } from "@assistant-ui/react";
import { initialRuntimeState, runtimeIsActive, type CacheUsage, type ContextWindow, type PermissionPreset, type PlanSnapshot, type RuntimePhase, type UserQuestion, type UserQuestionAnswer } from "@nosis/protocol";
import { createScratchWorkspace, releaseActiveSession, selectWorkspace, uploadAttachments, type ModelOption, type Session, type UserAttachment, type WorkspaceOption } from "../api";
import { SessionSocket } from "../session";
import { applyMessage, isTurnActivity, toMessages, type Feedback, type TranscriptItem } from "../transcript";
import { composerConnectionGate } from "./composerState";
import { jobKindLabel, shouldShowPlan, updateBackgroundJobs, userMessagePreview, type Approval, type BackgroundJob } from "./runtimeState";

const convertMessage = (message: ThreadMessageLike) => message;

export type SessionRuntimeOptions = {
  session: Session;
  selected: boolean;
  forkPreview?: { itemIndex: number; text: string };
  contextWindow: ContextWindow | null;
  workspaceOptions: WorkspaceOption[];
  backgroundActive: boolean;
  providers: ModelOption[];
  provider?: string;
  onProviderChange: (provider: string) => void;
  onBusyChange: (busy: boolean) => void;
  onContextWindowChange: (window: ContextWindow | null) => void;
  onSessionAvailable: () => void;
  onTitleChange?: (sessionId: string, title: string) => void;
  onTurnEnd: () => void;
  onWorkspaceChange?: (workspace: string) => void;
  initialPrompt?: string;
  onInitialPromptConsumed: () => void;
};

export function useSessionRuntime({
  session,
  selected,
  forkPreview,
  contextWindow,
  workspaceOptions,
  backgroundActive,
  providers,
  provider,
  onProviderChange,
  onBusyChange,
  onContextWindowChange,
  onSessionAvailable,
  onTitleChange,
  onTurnEnd,
  onWorkspaceChange,
  initialPrompt,
  onInitialPromptConsumed,
}: SessionRuntimeOptions) {
  const [items, setItems] = useState<TranscriptItem[]>(session.items);
  const [cacheUsage, setCacheUsage] = useState<CacheUsage | null>(session.cache_usage ?? null);
  // The fork's first render includes its prompt, even before socket startup.
  const [pendingUserItem, setPendingUserItem] = useState<TranscriptItem | null>(() =>
    initialPrompt ? { role: "user", content: initialPrompt } : null);
  const [runtimePhase, setRuntimePhase] = useState<RuntimePhase>(() => initialRuntimeState().phase);
  const [pendingSteers, setPendingSteers] = useState(0);
  const [jobs, setJobs] = useState<Record<string, BackgroundJob>>({});
  const [attaching, setAttaching] = useState(false);
  const [attachmentReplaced, setAttachmentReplaced] = useState(false);
  const [toast, setToast] = useState<Extract<Feedback, { kind: "toast" }> | null>(null);
  const [alerts, setAlerts] = useState<Record<string, Extract<Feedback, { kind: "alert" }>>>({});
  const [reconnecting, setReconnecting] = useState(false);
  const [approval, setApproval] = useState<Approval | null>(null);
  const [question, setQuestion] = useState<UserQuestion | null>(null);
  const [plan, setPlan] = useState<PlanSnapshot | null>(session.plan ?? null);
  const [permissionPreset, setPermissionPreset] = useState<PermissionPreset>(session.permission_preset);
  const [pendingPermissionPreset, setPendingPermissionPreset] = useState<PermissionPreset | null>(null);
  const [pendingProvider, setPendingProvider] = useState<string | null>(null);
  const [pendingFiles, setPendingFiles] = useState<File[]>([]);
  const [uploadingAttachments, setUploadingAttachments] = useState(false);
  const [initialPromptDraft, setInitialPromptDraft] = useState<string | null>(null);
  const [workspaceDraft, setWorkspaceDraft] = useState(session.workspace ?? "");
  const [scratchWorkspace, setScratchWorkspace] = useState<string | null>(null);
  const [pendingWorkspace, setPendingWorkspace] = useState<string | null>(null);
  const [refreshing, setRefreshing] = useState(false);
  const socketRef = useRef<SessionSocket | null>(null);
  const socketModelRef = useRef("");
  const reconnectTimeoutRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const mountedRef = useRef(true);
  const toastTimeoutRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const steerCounter = useRef(0);
  const activeTurnIdRef = useRef<string | null>(null);
  const eventCounterRef = useRef(session.event_sequence ?? 0);
  const [attachmentId] = useState(() => crypto.randomUUID());
  // Socket callbacks fire outside React's render, so the transcript and
  // turn state they fold onto are kept in refs.
  const itemsRef = useRef(items);
  const pendingUserItemRef = useRef(pendingUserItem);
  const runtimePhaseRef = useRef<RuntimePhase>(runtimePhase);
  const jobsRef = useRef(jobs);
  const attachmentReplacedRef = useRef(false);
  const attachmentSubmitRef = useRef(false);
  const awaitingSessionActivityRef = useRef(false);
  const initialPromptSubmittedRef = useRef(false);
  const initialPromptFailedRef = useRef(false);

  const messages = useMemo(() => toMessages(
    forkPreview
      ? [...items.slice(0, forkPreview.itemIndex), { role: "user", content: forkPreview.text }]
      : pendingUserItem ? [...items, pendingUserItem] : items,
    session.session_id,
  ), [forkPreview, items, pendingUserItem, session.session_id]);
  const turnPreviews = useMemo(() => messages
    .filter((message) => message.role === "user")
    .map((message) => userMessagePreview(message)), [messages]);
  const permissionSaving = pendingPermissionPreset !== null;
  const providerSaving = pendingProvider !== null;
  const workspaceSaving = pendingWorkspace !== null;
  const configurationPending = permissionSaving || providerSaving || workspaceSaving || refreshing;
  const displayedProvider = pendingProvider ?? provider ?? "";
  const displayedWorkspace = pendingWorkspace ?? workspaceDraft;
  const workspaceSelected = Boolean(displayedWorkspace.trim());
  const running = runtimeIsActive(runtimePhase);
  const interactionActive = approval !== null || question !== null;
  const backgroundDisconnected = backgroundActive && socketRef.current === null;
  const composerGate = composerConnectionGate({
    attaching: attaching || uploadingAttachments || pendingUserItem !== null || Boolean(forkPreview),
    configurationPending,
    attachmentReplaced,
    interactionActive,
    backgroundDisconnected,
    workspaceSelected,
  });
  const controlsDisabled = attachmentReplaced || backgroundDisconnected || pendingUserItem !== null || Boolean(forkPreview) || refreshing;
  const sessionRunning = running || backgroundActive || pendingUserItem !== null || Boolean(forkPreview) || refreshing;

  useEffect(() => {
    if (session.workspace) setWorkspaceDraft(session.workspace);
  }, [session.workspace]);

  const showItems = useCallback((next: TranscriptItem[]) => {
    itemsRef.current = next;
    setItems(next);
  }, []);

  const showJobs = useCallback((next: Record<string, BackgroundJob>) => {
    jobsRef.current = next;
    setJobs(next);
  }, []);

  const showPendingUserItem = useCallback((next: TranscriptItem | null) => {
    pendingUserItemRef.current = next;
    setPendingUserItem(next);
  }, []);

  const applyRuntimePhase = useCallback((phase: RuntimePhase) => {
    runtimePhaseRef.current = phase;
    setRuntimePhase(phase);
    onBusyChange(runtimeIsActive(phase));
  }, [onBusyChange]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      if (reconnectTimeoutRef.current) clearTimeout(reconnectTimeoutRef.current);
      socketRef.current?.close();
      socketRef.current = null;
      if (toastTimeoutRef.current) clearTimeout(toastTimeoutRef.current);
    };
  }, []);

  useEffect(() => {
    const releaseOnPageLeave = () => {
      if (!runtimeIsActive(runtimePhaseRef.current)) {
        void releaseActiveSession(session.session_id, socketModelRef.current || provider, attachmentId).catch(() => undefined);
      }
    };
    window.addEventListener("pagehide", releaseOnPageLeave);
    return () => window.removeEventListener("pagehide", releaseOnPageLeave);
  }, [attachmentId, provider, session.session_id]);

  // A view can detach without destroying its Session's Bridge and MCP clients.
  useEffect(() => {
    if (session.workspace && (selected || backgroundActive) && socketRef.current === null && !attachmentReplacedRef.current) {
      connect({ attachOnly: !selected });
    }
  }, [backgroundActive, provider, selected, session.session_id, session.workspace]);

  const restoreConnection = useEffectEvent(() => {
    if (document.visibilityState !== "visible" || !workspaceSelected
      || (!selected && !backgroundActive && !runtimeIsActive(runtimePhaseRef.current))
      || attachmentReplacedRef.current || socketRef.current?.connecting
      || pendingUserItemRef.current !== null || configurationPending) return;

    // A suspended page can retain an OPEN socket after its connection has died.
    // Reattach once on resume, without interrupting unconfirmed commands.
    const socket = socketRef.current;
    socketRef.current = null;
    socketModelRef.current = "";
    socket?.close();
    connect({ attachOnly: true });
  });

  useEffect(() => {
    const restore = () => restoreConnection();
    document.addEventListener("visibilitychange", restore);
    window.addEventListener("pageshow", restore);
    window.addEventListener("online", restore);
    return () => {
      document.removeEventListener("visibilitychange", restore);
      window.removeEventListener("pageshow", restore);
      window.removeEventListener("online", restore);
    };
  }, []);

  useEffect(() => {
    if (selected || running || pendingUserItem !== null || configurationPending || socketRef.current === null) return;
    const socket = socketRef.current;
    socketRef.current = null;
    socketModelRef.current = "";
    socket.close();
  }, [attachmentId, configurationPending, pendingUserItem, provider, running, selected, session.session_id]);

  const showToast = useCallback((next: Extract<Feedback, { kind: "toast" }>) => {
    if (toastTimeoutRef.current) clearTimeout(toastTimeoutRef.current);
    setToast(next);
    toastTimeoutRef.current = setTimeout(() => {
      toastTimeoutRef.current = null;
      setToast(null);
    }, 4000);
  }, []);

  const showAlert = useCallback((next: Extract<Feedback, { kind: "alert" }>) => {
    setAlerts((current) => ({ ...current, [next.id]: next }));
  }, []);

  const endTurn = useCallback(() => {
    activeTurnIdRef.current = null;
    awaitingSessionActivityRef.current = false;
    setPendingSteers(0);
    setReconnecting(false);
    onTurnEnd();
  }, [onTurnEnd]);

  function clearPendingSettings() {
    setPendingPermissionPreset(null);
    setPendingProvider(null);
    setPendingWorkspace(null);
    setRefreshing(false);
  }

  function hasActiveExecution(): boolean {
    return runtimeIsActive(runtimePhaseRef.current) || Object.keys(jobsRef.current).length > 0;
  }

  function connect({ attachOnly = false, takeover = false }: { attachOnly?: boolean; takeover?: boolean } = {}): SessionSocket {
    if (reconnectTimeoutRef.current) {
      clearTimeout(reconnectTimeoutRef.current);
      reconnectTimeoutRef.current = null;
    }
    setAttaching(true);
    let socket: SessionSocket;
    socket = new SessionSocket({
      sessionId: session.session_id,
      provider,
      workspace: workspaceDraft || session.workspace,
      attachmentId,
      attachOnly,
      afterEvent: eventCounterRef.current,
      takeover,
      onConfigurationRejected: (type) => {
        if (socketRef.current !== socket) return;
        if (type === "runtime_refresh") {
          setRefreshing(false);
          showToast({ kind: "toast", level: "info", text: "请在当前任务结束后重新加载。" });
          return;
        }
        if (type === "provider_set") setPendingProvider(null);
        else setPendingWorkspace(null);
        showToast({ kind: "toast", level: "info", text: "会话正在执行任务，本次模型或工作区切换未应用，请在任务结束后重试。" });
      },
      onMessage: (message) => {
        // A socket that was replaced during a model switch may still have
        // messages queued in the browser event loop. Ignore those messages
        // so stale transcript, feedback, usage, and turn callbacks cannot
        // mutate the active connection's state.
        if (socketRef.current !== socket) return;
        if (message.type === "session_open_failed") {
          clearPendingSettings();
          setAttaching(false);
          setReconnecting(false);
          showJobs({});
          setApproval(null);
          setQuestion(null);
          applyRuntimePhase("inactive");
          eventCounterRef.current = 0;
        }
        if (message.type === "user_turn_received" && message.turn_id === activeTurnIdRef.current && pendingUserItemRef.current) {
          // Opening checkpoints update history underneath the pending bubble.
          // Acceptance commits it once; later checkpoints replace it normally.
          showItems([...itemsRef.current, pendingUserItemRef.current]);
          showPendingUserItem(null);
          applyRuntimePhase("starting");
        }
        if (message.type === "attachment_replaced" || message.type === "fatal") clearPendingSettings();
        if (message.type === "attachment_replaced") {
          if (toastTimeoutRef.current) {
            clearTimeout(toastTimeoutRef.current);
            toastTimeoutRef.current = null;
          }
          setToast(null);
          showJobs({});
          setReconnecting(false);
          socketRef.current = null;
          socketModelRef.current = "";
          attachmentReplacedRef.current = true;
          setAttachmentReplaced(true);
          setAttaching(false);
          setApproval(null);
          setQuestion(null);
          applyRuntimePhase(message.phase);
          socket.close();
          return;
        }
        if (message.type === "runtime_state") {
          if (message.replayed) return;
          setAlerts((current) => {
            const next = { ...current };
            delete next.connection;
            if (message.phase !== "failed") delete next["session-open"];
            return next;
          });
          if (message.event_sequence !== undefined) eventCounterRef.current = message.event_sequence;
          if (toastTimeoutRef.current) {
            clearTimeout(toastTimeoutRef.current);
            toastTimeoutRef.current = null;
          }
          setToast(null);
          setReconnecting(false);
          setAttaching(false);
          attachmentReplacedRef.current = false;
          setAttachmentReplaced(false);
          if (message.provider) {
            socketModelRef.current = message.provider;
            onProviderChange(message.provider);
          }
          if (message.workspace) {
            setWorkspaceDraft(message.workspace);
            onWorkspaceChange?.(message.workspace);
          }
          applyRuntimePhase(message.phase);
          if (message.phase === "starting" && message.turn_id === null) setRefreshing(true);
          if (!pendingUserItemRef.current) activeTurnIdRef.current = message.turn_id;
          setApproval(message.approval ? {
            requestId: message.approval.request_id,
            command: message.approval.command,
            kind: message.approval.kind,
            server: message.approval.server ?? undefined,
            toolName: message.approval.tool_name ?? undefined,
          } : null);
          setQuestion(message.question);
          showJobs(Object.fromEntries(message.jobs.map((job) => [job.job_id, job])));
          setPermissionPreset(message.permission_preset);
          setPlan(message.plan ?? null);
          onContextWindowChange(message.context_window);
          setCacheUsage(message.cache_usage);
          if (message.runtime_warnings?.length) {
            showAlert({ kind: "alert", id: "runtime-warnings", level: "warning", text: message.runtime_warnings.join("\n") });
          }
          return;
        }
        if (message.type !== "session_open_failed" && typeof message.event_sequence === "number") eventCounterRef.current = message.event_sequence;
        if (message.type === "session_title_updated") {
          onTitleChange?.(message.session_id, message.title);
        }
        if (message.type === "runtime_refreshed" || message.type === "runtime_refresh_failed") {
          setRefreshing(false);
          if (message.replayed) return;
          if (message.type === "runtime_refreshed") {
            showToast({ kind: "toast", level: "info", text: "运行环境已重新加载。" });
          } else {
            showAlert({ kind: "alert", id: "runtime-refresh", level: "error", text: `重新加载失败：${message.error.message}` });
          }
          return;
        }
        if (message.type === "mcp_server_status" && message.status === "unavailable" && !message.replayed) {
          showAlert({ kind: "alert", id: `mcp:${message.server}`, level: "warning", text: `MCP ${message.server} 连接失败：${message.error ?? "服务不可用"}` });
        }
        if (message.type === "user_steer_applied" || message.type === "user_steer_rejected") {
          setPendingSteers((count) => Math.max(0, count - 1));
        }
        if (message.type === "job_status") {
          showJobs(updateBackgroundJobs(jobsRef.current, message));
          if (message.status === "failed") {
            showAlert({ kind: "alert", id: `job:${message.job_id}`, level: "error", text: `${jobKindLabel(message.kind)}任务失败。` });
          }
        }
        if (message.type === "hook_completed" && !message.replayed
            && (message.status === "failed" || message.decision === "deny")) {
          showAlert({ kind: "alert", id: `hook:${message.invocation_id}`,
            level: message.status === "failed" ? "error" : "warning",
            text: message.reason ?? `${message.hook_id}: ${message.status}` });
        }
        if (message.type === "session_ready") {
          attachmentReplacedRef.current = false;
          setAttachmentReplaced(false);
          setReconnecting(false);
          if (toastTimeoutRef.current) {
            clearTimeout(toastTimeoutRef.current);
            toastTimeoutRef.current = null;
          }
          setToast(null);
        }
        if (message.type === "permission_changed" && !message.replayed) setPendingPermissionPreset(null);
        if (message.type === "plan_updated") setPlan(message.plan);
        if (message.type === "provider_changed") {
          if (!message.replayed) setPendingProvider(null);
          socketModelRef.current = message.provider;
          onProviderChange(message.provider);
          onContextWindowChange(null);
        }
        if (message.type === "workspace_changed") {
          setWorkspaceDraft(message.workspace);
          onWorkspaceChange?.(message.workspace);
          if (!message.replayed) setPendingWorkspace(null);
        }
        if (awaitingSessionActivityRef.current && isTurnActivity(message)) {
          awaitingSessionActivityRef.current = false;
          onSessionAvailable();
        }
        const applied = applyMessage(itemsRef.current, message);
        showItems(applied.items);
        if (applied.feedback?.kind === "toast") showToast(applied.feedback);
        if (applied.feedback?.kind === "alert") showAlert(applied.feedback);
        if (applied.contextWindow !== undefined) onContextWindowChange(applied.contextWindow);
        if (applied.cacheUsage !== undefined) setCacheUsage(applied.cacheUsage);
        if (applied.approval !== undefined) setApproval(applied.approval);
        if (applied.question !== undefined) {
          setQuestion(applied.question);
        }
        if (applied.permissionPreset !== undefined) setPermissionPreset(applied.permissionPreset);
        if (applied.finished) endTurn();
      },
      onClose: () => {
        // A stale socket can close after a replacement has already been
        // installed (for example after changing the model). Do not clear
        // the newer connection in that case.
        if (socketRef.current !== socket) return;
        socketRef.current = null;
        socketModelRef.current = "";
        setAttaching(false);
        clearPendingSettings();
        if (hasActiveExecution() && !attachmentReplacedRef.current) {
          setReconnecting(true);
          reconnectTimeoutRef.current = setTimeout(() => {
            reconnectTimeoutRef.current = null;
            if (mountedRef.current && hasActiveExecution() && socketRef.current === null && !attachmentReplacedRef.current) {
              connect({ attachOnly: true });
            }
          }, 1000);
        }
      },
      onError: () => {
        if (socketRef.current !== socket) return;
        // Losing an established idle connection does not establish that the
        // service is unavailable. Report only a failed connection attempt.
        if (!socket.synchronized && !runtimeIsActive(runtimePhaseRef.current)) {
          showAlert({ kind: "alert", id: "connection", level: "error", text: "无法建立 Nosis 会话连接，请确认服务是否可用。" });
        }
      },
    });
    socketRef.current = socket;
    socketModelRef.current = provider ?? "";
    return socket;
  }

  function takeOverAttachment() {
    if (attaching || socketRef.current !== null) return;
    connect({ attachOnly: true, takeover: true });
  }

  async function submitMessage(text: string) {
    if (!text && pendingFiles.length === 0) return;
    if (!workspaceSelected) {
      showToast({ kind: "toast", level: "info", text: "请先选择工作区。" });
      return;
    }
    if (attachmentSubmitRef.current) return;
    if (runtimeIsActive(runtimePhaseRef.current)) {
      const turnId = activeTurnIdRef.current;
      if (pendingFiles.length > 0) {
        showToast({ kind: "toast", level: "info", text: "任务运行中不能发送附件；待发送内容已保留，请停止或等待当前任务结束。" });
        return;
      }
      if (!turnId) return;
      steerCounter.current += 1;
      socketRef.current?.send({ type: "user_steer", turn_id: turnId, steer_id: `steer-${steerCounter.current}`, text });
      setPendingSteers((count) => count + 1);
      return;
    }
    const startsSession = !itemsRef.current.some(
      (item) => item.role === "user"
        && (item.origin === undefined || item.origin === "conversation"),
    );
    let attachments: UserAttachment[] = [];
    if (pendingFiles.length) {
      attachmentSubmitRef.current = true;
      setUploadingAttachments(true);
      try {
        attachments = await uploadAttachments(pendingFiles, session.session_id);
      } catch (error) {
        showAlert({ kind: "alert", id: "attachment-upload", level: "error", text: String(error) });
        return;
      } finally {
        attachmentSubmitRef.current = false;
        setUploadingAttachments(false);
      }
    }
    const submittedItem: TranscriptItem = {
      role: "user",
      content: attachments.length ? [{ type: "text", text }, ...attachments] : text,
    };
    showPendingUserItem(submittedItem);
    applyRuntimePhase("starting");
    if (toastTimeoutRef.current) clearTimeout(toastTimeoutRef.current);
    setToast(null);
    setAlerts({});
    setReconnecting(false);
    activeTurnIdRef.current = crypto.randomUUID();
    const socket = socketRef.current ?? connect();
    awaitingSessionActivityRef.current = startsSession;
    try {
      await socket.sendUserTurn({ type: "user_turn", turn_id: activeTurnIdRef.current, text, ...(attachments.length ? { attachments } : {}) });
    } catch (error) {
      showPendingUserItem(null);
      activeTurnIdRef.current = null;
      awaitingSessionActivityRef.current = false;
      applyRuntimePhase("inactive");
      if (reconnectTimeoutRef.current) clearTimeout(reconnectTimeoutRef.current);
      setReconnecting(false);
      throw error;
    }
    setPendingFiles([]);
    if (initialPromptFailedRef.current) {
      initialPromptFailedRef.current = false;
      setInitialPromptDraft(null);
      onInitialPromptConsumed();
    }
  }

  // The adapter keeps its identity while submissions use the latest files and connection state.
  const submitMessageRef = useRef(submitMessage);
  useLayoutEffect(() => { submitMessageRef.current = submitMessage; });
  const onNew = useCallback(async (message: AppendMessage) => {
    const text = message.content.filter((part) => part.type === "text").map((part) => part.text).join("\n").trim();
    await submitMessageRef.current(text);
  }, []);

  useEffect(() => {
    if (!selected || !initialPrompt || initialPromptSubmittedRef.current) return;
    initialPromptSubmittedRef.current = true;
    void submitMessage(initialPrompt).then(onInitialPromptConsumed, () => {
      initialPromptFailedRef.current = true;
      setInitialPromptDraft(initialPrompt);
      showAlert({ kind: "alert", id: "initial-prompt", level: "error", text: "消息未送达，内容已保留在输入框中。" });
    });
  }, [initialPrompt, onInitialPromptConsumed, selected]);

  function respondToApproval(approved: boolean) {
    if (!approval) return;
    socketRef.current?.send({ type: "approval_response", request_id: approval.requestId, approved });
    setApproval(null);
  }

  function changePermissionPreset(preset: PermissionPreset) {
    if (!workspaceSelected || preset === permissionPreset) return;
    setPendingPermissionPreset(preset);
    (socketRef.current ?? connect()).send({ type: "permission_set", preset });
  }

  function changeProvider(nextProvider: string) {
    if (!workspaceSelected) return;
    setPendingProvider(nextProvider);
    (socketRef.current ?? connect()).send({ type: "provider_set", provider: nextProvider });
  }

  function refreshRuntime(): boolean {
    if (!workspaceSelected || controlsDisabled || attaching || configurationPending) return false;
    if (sessionRunning || runtimeIsActive(runtimePhaseRef.current)) {
      showToast({ kind: "toast", level: "info", text: "请在当前任务结束后重新加载。" });
      return false;
    }
    setRefreshing(true);
    setAlerts((current) => Object.fromEntries(Object.entries(current).filter(
      ([id]) => id !== "runtime-refresh" && id !== "runtime-warnings" && !id.startsWith("mcp:"),
    )));
    (socketRef.current ?? connect()).send({ type: "runtime_refresh" });
    return true;
  }

  function answerQuestion(answer: UserQuestionAnswer) {
    if (!question) return;
    socketRef.current?.send({ type: "user_question_response", request_id: question.request_id, answer });
    setQuestion(null);
  }

  function cancelQuestion() {
    if (!question) return;
    socketRef.current?.send({ type: "user_question_cancel", request_id: question.request_id });
  }

  async function saveWorkspace(value = workspaceDraft) {
    const nextWorkspace = value.trim();
    if (!nextWorkspace || nextWorkspace === session.workspace) return;
    setPendingWorkspace(nextWorkspace);
    if (socketRef.current === null) {
      setWorkspaceDraft(nextWorkspace);
      onWorkspaceChange?.(nextWorkspace);
      setPendingWorkspace(null);
      return;
    }
    try {
      socketRef.current.send({ type: "workspace_set", workspace: nextWorkspace });
    } catch (error) {
      showAlert({ kind: "alert", id: "workspace-update", level: "error", text: String(error) });
      setPendingWorkspace(null);
    }
  }

  async function chooseNewWorkspace() {
    try {
      const selectedWorkspace = await selectWorkspace();
      if (selectedWorkspace) await saveWorkspace(selectedWorkspace);
    } catch (error) {
      showAlert({ kind: "alert", id: "workspace-picker", level: "error", text: String(error) });
    }
  }

  async function chooseScratchWorkspace() {
    try {
      const workspace = await createScratchWorkspace(session.session_id);
      setScratchWorkspace(workspace);
      await saveWorkspace(workspace);
    } catch (error) {
      showAlert({ kind: "alert", id: "scratch-workspace", level: "error", text: String(error) });
    }
  }

  function stop() {
    const turnId = activeTurnIdRef.current;
    if (turnId) socketRef.current?.send({ type: "cancel", turn_id: turnId });
  }

  const queue = useMemo(() => ({
    items: [], steerItems: [], enqueue: onNew, steer: onNew, move: () => {}, edit: () => {}, remove: () => {},
  }), [onNew]);
  const adapter = useMemo<ExternalStoreAdapter<ThreadMessageLike>>(() => ({
    messages,
    convertMessage,
    isRunning: running,
    isDisabled: composerGate.inputDisabled,
    isSendDisabled: composerGate.sendDisabled,
    onNew,
    queue,
  }), [messages, running, composerGate.inputDisabled, composerGate.sendDisabled, onNew, queue]);
  const assistantRuntime = useExternalStoreRuntime(adapter);

  return {
    assistantRuntime,
    messages,
    turnPreviews,
    running,
    runtimePhase,
    pendingSteers,
    jobs: Object.values(jobs),
    attaching,
    attachmentReplaced,
    toast,
    alerts: Object.values(alerts),
    reconnecting,
    approval,
    question,
    plan: shouldShowPlan(plan) ? plan : null,
    displayedPermissionPreset: pendingPermissionPreset ?? permissionPreset,
    displayedProvider,
    displayedWorkspace,
    permissionSaving,
    providerSaving,
    workspaceSaving,
    refreshing,
    uploadingAttachments,
    pendingFiles,
    initialPromptDraft,
    composerGate,
    controlsDisabled,
    sessionRunning,
    workspaceSelected,
    availableWorkspaces: displayedWorkspace && !workspaceOptions.some((option) => option.workspace === displayedWorkspace)
      ? [...workspaceOptions, { workspace: displayedWorkspace, scratch: displayedWorkspace === scratchWorkspace }]
      : workspaceOptions,
    addPendingFiles: (files: File[]) => setPendingFiles((current) => [...current, ...files]),
    removePendingFile: (index: number) => setPendingFiles((current) => current.filter((_, itemIndex) => itemIndex !== index)),
    notifyRunningAttachmentBlocked: () => showToast({ kind: "toast", level: "info", text: "任务运行中不能发送附件；待发送内容已保留，请停止或等待当前任务结束。" }),
    dismissAlert: (id: string) => setAlerts((current) => {
      const next = { ...current };
      delete next[id];
      return next;
    }),
    submitMessage,
    takeOverAttachment,
    respondToApproval,
    answerQuestion,
    cancelQuestion,
    changePermissionPreset,
    changeProvider,
    refreshRuntime,
    saveWorkspace,
    chooseNewWorkspace,
    chooseScratchWorkspace,
    stop,
    contextWindow,
    providers,
    cacheUsage,
  };
}

export type SessionRuntime = ReturnType<typeof useSessionRuntime>;
