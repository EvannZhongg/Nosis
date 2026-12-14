import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ChevronRight } from "lucide-react";
import { Chat } from "./Chat";
import { Settings, type SettingsSection } from "./Settings";
import { AppLayout } from "./AppLayout";
import { initialRuntimeState, runtimeIsActive, type ContextWindow, type RuntimePhase } from "@nosis/protocol";
import { deleteSession, forkSession, get, sessionUrl, type ModelOption, type ModelOptions, type Session, type SessionSearchMatch, type WorkspaceSessions } from "./api";

type ActiveSession = Session & { provider: string | null; phase: RuntimePhase };
const SELECTED_SESSION_KEY = "nosis.selectedSessionId";

function newSession(workspace?: string | null): Session {
  return {
    session_id: crypto.randomUUID(),
    items: [],
    workspace,
    permission_preset: initialRuntimeState().permission_preset,
  };
}

export function App() {
  const [rememberedSessionId] = useState(() => localStorage.getItem(SELECTED_SESSION_KEY));
  const [sessionGroups, setSessionGroups] = useState<WorkspaceSessions[]>([]);
  const [chatSessions, setChatSessions] = useState<Session[]>([]);
  const [selectedSessionId, setSelectedSessionId] = useState(rememberedSessionId ?? "");
  const selectedSessionIdRef = useRef(selectedSessionId);
  const [restoringSession, setRestoringSession] = useState(true);
  const [busyBySession, setBusyBySession] = useState<Record<string, boolean>>({});
  const [contextBySession, setContextBySession] = useState<Record<string, ContextWindow | null>>({});
  const [loadingSessionId, setLoadingSessionId] = useState<string | null>(null);
  const [error, setError] = useState("");
  const [workspaceVersion, setWorkspaceVersion] = useState(0);
  const [providers, setProviders] = useState<ModelOption[]>([]);
  const [defaultProvider, setDefaultProvider] = useState<string>();
  const [providerBySession, setProviderBySession] = useState<Record<string, string>>({});
  const [settingsSection, setSettingsSection] = useState<SettingsSection | null>(null);
  const [initialPrompts, setInitialPrompts] = useState<Record<string, string>>({});
  const [pendingFork, setPendingFork] = useState<{ sessionId: string; itemIndex: number; text: string } | null>(null);
  const [searchTarget, setSearchTarget] = useState<{ sessionId: string; itemIndex: number; requestId: string } | null>(null);
  const updatedTitlesRef = useRef(new Map<string, string>());

  const refreshSessions = useCallback(async () => {
    try {
      const titlesAtRequest = updatedTitlesRef.current;
      const groups = await get<WorkspaceSessions[]>("/api/sessions");
      setSessionGroups(groups.map((group) => ({
        ...group,
        sessions: group.sessions.map((item) => {
          const title = updatedTitlesRef.current.get(item.session_id);
          return title !== undefined && title !== titlesAtRequest.get(item.session_id)
            ? { ...item, title } : item;
        }),
      })));
    } catch (error) {
      setError(String(error));
    }
  }, []);

  useEffect(() => { void refreshSessions(); }, [refreshSessions]);
  useEffect(() => { selectedSessionIdRef.current = selectedSessionId; }, [selectedSessionId]);
  useEffect(() => {
    let cancelled = false;
    const restoreSession = async () => {
      try {
        const restored = rememberedSessionId
          ? await get<Session>(sessionUrl(rememberedSessionId))
          : newSession();
        if (cancelled) return;
        setChatSessions((all) => [
          restored,
          ...all.filter((item) => item.session_id !== restored.session_id),
        ]);
        setSelectedSessionId(restored.session_id);
        if (restored.provider) {
          setProviderBySession((all) => ({ ...all, [restored.session_id]: restored.provider! }));
        }
        if (restored.context_window) {
          setContextBySession((all) => ({ ...all, [restored.session_id]: restored.context_window ?? null }));
        }
      } catch (error) {
        if (cancelled) return;
        const fresh = newSession();
        setChatSessions((all) => [fresh, ...all]);
        setSelectedSessionId(fresh.session_id);
        setError(String(error));
      } finally {
        if (!cancelled) setRestoringSession(false);
      }
    };
    void restoreSession();
    return () => { cancelled = true; };
  }, [rememberedSessionId]);
  useEffect(() => {
    if (!restoringSession && selectedSessionId) {
      localStorage.setItem(SELECTED_SESSION_KEY, selectedSessionId);
    }
  }, [restoringSession, selectedSessionId]);
  const refreshModels = useCallback(() => {
    get<ModelOptions>("/api/models").then((options) => {
      setProviders(options.models);
      setDefaultProvider(options.default);
    }).catch((error) => setError(String(error)));
  }, []);
  useEffect(() => { refreshModels(); }, [refreshModels]);
  useEffect(() => {
    get<ActiveSession[]>("/api/active-sessions").then(async (activeSessions) => {
      setBusyBySession((all) => ({
        ...all,
        ...Object.fromEntries(activeSessions.map((session) => [session.session_id, runtimeIsActive(session.phase)])),
      }));
      setProviderBySession((all) => ({
        ...all,
        ...Object.fromEntries(activeSessions.flatMap((session) => session.provider ? [[session.session_id, session.provider]] : [])),
      }));
      setContextBySession((all) => ({
        ...all,
        ...Object.fromEntries(activeSessions.map((session) => [session.session_id, session.context_window ?? null])),
      }));
      setChatSessions((all) => [
        ...all,
        ...activeSessions.filter((active) => !all.some((item) => item.session_id === active.session_id)),
      ]);
    }).catch(() => undefined);
  }, []);

  const selectedSession = useMemo(
    () => chatSessions.find((item) => item.session_id === selectedSessionId) ?? chatSessions[0],
    [chatSessions, selectedSessionId],
  );
  async function selectSession(id: string) {
    setSearchTarget(null);
    setSettingsSection(null);
    if (chatSessions.some((item) => item.session_id === id)) {
      setSelectedSessionId(id);
      setError("");
      return true;
    }
    setLoadingSessionId(id);
    setError("");
    try {
      const loaded = await get<Session>(sessionUrl(id));
      setChatSessions((all) => all.some((item) => item.session_id === id) ? all : [...all, loaded]);
      if (loaded.provider) {
        setProviderBySession((all) => ({ ...all, [id]: loaded.provider! }));
      }
      if (loaded.context_window) {
        setContextBySession((all) => ({ ...all, [id]: loaded.context_window ?? null }));
      }
      setSelectedSessionId(id);
      return true;
    } catch (error) {
      setError(String(error));
      return false;
    } finally {
      setLoadingSessionId(null);
    }
  }

  function createNewChat(workspace?: string) {
    setSearchTarget(null);
    const fresh = newSession(workspace);
    // Add the new chat to the stable mounted set before making it visible.
    setChatSessions((all) => [...all, fresh]);
    setSelectedSessionId(fresh.session_id);
    setSettingsSection(null);
    setError("");
  }

  async function removeSession(id: string) {
    if (busyBySession[id] || !window.confirm("确定删除这个会话吗？此操作无法撤销。")) return;
    setLoadingSessionId(id);
    setError("");
    try {
      await deleteSession(id);
      setChatSessions((all) => all.filter((item) => item.session_id !== id));
      if (selectedSessionIdRef.current === id) createNewChat();
      setBusyBySession((all) => { const next = { ...all }; delete next[id]; return next; });
      setContextBySession((all) => { const next = { ...all }; delete next[id]; return next; });
      setProviderBySession((all) => { const next = { ...all }; delete next[id]; return next; });
      await refreshSessions();
    } catch (error) {
      setError(String(error));
    } finally {
      setLoadingSessionId(null);
    }
  }

  const forkFromMessage = useCallback(async (source: Session, anchorId: string, content: string) => {
    setError("");
    const target = source.editable_user_messages!.find((item) => item.anchor_id === anchorId)!;
    // Preview the edited branch in the mounted source Chat while the server
    // creates it. The source transcript and editor remain intact on failure.
    setPendingFork({ sessionId: source.session_id, itemIndex: target.item_index, text: content });
    try {
      const forked = await forkSession(source.session_id, anchorId);
      setChatSessions((all) => [...all.filter((item) => item.session_id !== forked.session_id), forked]);
      if (forked.provider) {
        setProviderBySession((all) => ({ ...all, [forked.session_id]: forked.provider! }));
      }
      setInitialPrompts((all) => ({ ...all, [forked.session_id]: content }));
      setSelectedSessionId(forked.session_id);
      setPendingFork(null);
      setSettingsSection(null);
      // The new chat is already available locally. Refresh the sidebar in
      // the background so it cannot delay the visible session transition.
      if (forked.items.length > 0) void refreshSessions();
    } catch (error) {
      setPendingFork(null);
      setError(String(error));
      throw error;
    }
  }, [refreshSessions]);

  const handleTurnEnd = useCallback(async (sessionId: string) => {
    void refreshSessions();
    setWorkspaceVersion((value) => value + 1);
    try {
      const loaded = await get<Session>(sessionUrl(sessionId));
      setChatSessions((all) => all.map((item) => item.session_id === sessionId ? loaded : item));
    } catch (error) {
      setError(String(error));
    }
  }, [refreshSessions]);

  const handleProviderChange = useCallback((sessionId: string, provider: string) => {
    setProviderBySession((all) => all[sessionId] === provider ? all : { ...all, [sessionId]: provider });
  }, []);
  const handleBusyChange = useCallback((sessionId: string, busy: boolean) => {
    setBusyBySession((all) => all[sessionId] === busy ? all : { ...all, [sessionId]: busy });
  }, []);
  const handleContextWindowChange = useCallback((sessionId: string, window: ContextWindow | null) => {
    setContextBySession((all) => all[sessionId] === window ? all : { ...all, [sessionId]: window });
  }, []);
  const handleTitleChange = useCallback((sessionId: string, title: string) => {
    updatedTitlesRef.current = new Map(updatedTitlesRef.current).set(sessionId, title);
    setSessionGroups((groups) => groups.map((group) => ({
      ...group,
      sessions: group.sessions.map((item) => item.session_id === sessionId ? { ...item, title } : item),
    })));
  }, []);
  const handleWorkspaceChange = useCallback((sessionId: string, workspace: string) => {
    setChatSessions((all) => all.map((item) => item.session_id === sessionId ? { ...item, workspace } : item));
    setWorkspaceVersion((value) => value + 1);
  }, []);
  const handleInitialPromptConsumed = useCallback((sessionId: string) => {
    setInitialPrompts((all) => { const next = { ...all }; delete next[sessionId]; return next; });
  }, []);

  const sessions = sessionGroups.flatMap((group) => group.sessions);
  const selectedTitle = sessions.find((item) => item.session_id === selectedSessionId)?.title ?? "New chat";
  const busy = Boolean(busyBySession[selectedSessionId]);
  const contextWindow = contextBySession[selectedSessionId] ?? selectedSession?.context_window ?? null;
  async function selectSearchMatch(match: SessionSearchMatch) {
    if (!await selectSession(match.session_id)) return false;
    setSearchTarget({ sessionId: match.session_id, itemIndex: match.item_index, requestId: crypto.randomUUID() });
    return true;
  }

  return (
    <AppLayout sessionGroups={sessionGroups} selectedSession={selectedSession} selectedSessionId={selectedSessionId} busyBySession={busyBySession} loadingSessionId={loadingSessionId} settingsSection={settingsSection} workspaceVersion={workspaceVersion} onSettingsChange={setSettingsSection} onSelectSession={selectSession} onSearchSelect={selectSearchMatch} onCreateSession={createNewChat} onRemoveSession={removeSession}>
      {settingsSection && <Settings section={settingsSection} onClose={() => { setSettingsSection(null); void refreshSessions(); }} onChanged={refreshModels} onOpenSession={(sessionId) => void selectSession(sessionId)} />}
      <main className="chat-panel" style={{ display: settingsSection ? "none" : undefined }}>
        <header className="chat-header"><div className="breadcrumb">Chat <ChevronRight size={14} /><span>{restoringSession ? "…" : selectedTitle}</span></div><span className="status-label"><span className={`status-dot ${busy ? "working" : ""}`} />{busy ? "Working" : "Ready"}</span></header>
        {error && <div className="error-banner" role="alert">{error}</div>}
        {!restoringSession && chatSessions.map((current) => {
          const provider = providerBySession[current.session_id] ?? defaultProvider;
          const forkPreview = pendingFork?.sessionId === current.session_id ? pendingFork : undefined;
          return <div key={current.session_id} style={{ display: current.session_id === selectedSessionId ? "contents" : "none" }}><Chat session={current} selected={!pendingFork && current.session_id === selectedSessionId} searchTarget={searchTarget?.sessionId === current.session_id ? searchTarget : undefined} forkPreview={forkPreview} contextWindow={current.session_id === selectedSessionId ? contextWindow : contextBySession[current.session_id] ?? current.context_window ?? null} workspaceOptions={sessionGroups} backgroundActive={Boolean(busyBySession[current.session_id])}
            providers={providers} provider={provider} onProviderChange={handleProviderChange} onBusyChange={handleBusyChange} onContextWindowChange={handleContextWindowChange} onTurnEnd={handleTurnEnd} onSessionAvailable={refreshSessions} onTitleChange={handleTitleChange} onWorkspaceChange={handleWorkspaceChange} onEditMessage={forkFromMessage} initialPrompt={initialPrompts[current.session_id]} onInitialPromptConsumed={handleInitialPromptConsumed} /></div>;
        })}
      </main>
    </AppLayout>
  );
}
