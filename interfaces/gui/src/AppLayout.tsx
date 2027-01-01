import { useEffect, useRef, useState, type ReactNode } from "react";
import { Bot, Boxes, Brain, CalendarClock, ChevronDown, ChevronRight, GitFork, KeyRound, LoaderCircle, MessageSquare, PanelLeftClose, Plug, Plus, Settings as SettingsIcon, Sparkles, Trash2 } from "lucide-react";
import type { Session, SessionSearchMatch, WorkspaceSessions } from "./api";
import type { SettingsSection } from "./Settings";
import { SessionSearch } from "./SessionSearch";
import { Workspace } from "./Workspace";

type AppLayoutProps = {
  children: ReactNode;
  sessionGroups?: WorkspaceSessions[];
  selectedSession?: Session;
  selectedSessionId: string;
  busyBySession: Record<string, boolean>;
  loadingSessionId: string | null;
  settingsSection: SettingsSection | null;
  workspaceVersion: number;
  onSettingsChange: (section: SettingsSection) => void;
  onSelectSession: (id: string) => Promise<boolean>;
  onSearchSelect: (match: SessionSearchMatch) => Promise<boolean>;
  onCreateSession: (workspace?: string) => void;
  onRemoveSession: (id: string) => Promise<void>;
};

export function AppLayout({ children, sessionGroups, selectedSession, selectedSessionId, busyBySession, loadingSessionId, settingsSection, workspaceVersion, onSettingsChange, onSelectSession, onSearchSelect, onCreateSession, onRemoveSession }: AppLayoutProps) {
  const [sessionsCollapsed, setSessionsCollapsed] = useState(false);
  const [workspaceCollapsed, setWorkspaceCollapsed] = useState(false);
  const [settingsMenuOpen, setSettingsMenuOpen] = useState(false);
  const [expandedWorkspaces, setExpandedWorkspaces] = useState<Set<string>>(new Set());
  const settingsMenuRef = useRef<HTMLDivElement>(null);
  const previousSessions = useRef<Set<string> | null>(null);
  const projectGroups = (sessionGroups ?? []).filter((group) => !group.scratch);
  const scratchSessions = (sessionGroups ?? []).filter((group) => group.scratch).flatMap((group) => group.sessions);
  const selectedProjectWorkspace = projectGroups.find((group) => group.workspace === selectedSession?.workspace)?.workspace;

  useEffect(() => {
    if (!sessionGroups) return;
    const previous = previousSessions.current;
    previousSessions.current = new Set(sessionGroups.flatMap((group) => group.sessions.map((item) => item.session_id)));
    if (!previous) return;
    const added = sessionGroups.filter((group) =>
      !group.scratch && group.sessions.some((item) => !previous.has(item.session_id))
    );
    if (added.length) {
      setExpandedWorkspaces((current) => new Set([...current, ...added.map((group) => group.workspace)]));
    }
  }, [sessionGroups]);

  useEffect(() => {
    if (!selectedProjectWorkspace) return;
    setExpandedWorkspaces((previous) => {
      if (previous.has(selectedProjectWorkspace)) return previous;
      return new Set(previous).add(selectedProjectWorkspace);
    });
  }, [selectedProjectWorkspace]);

  useEffect(() => {
    if (!settingsMenuOpen) return;
    const closeMenu = (event: MouseEvent) => {
      if (!settingsMenuRef.current?.contains(event.target as Node)) setSettingsMenuOpen(false);
    };
    document.addEventListener("mousedown", closeMenu);
    return () => document.removeEventListener("mousedown", closeMenu);
  }, [settingsMenuOpen]);

  async function selectSession(id: string) {
    setSettingsMenuOpen(false);
    return onSelectSession(id);
  }

  function createNewChat(workspace?: string) {
    setSettingsMenuOpen(false);
    onCreateSession(workspace);
  }

  const settingsItems: { id: SettingsSection; label: string; description: string; icon: typeof Bot }[] = [
    { id: "providers", label: "Providers", description: "模型、密钥和路由", icon: KeyRound },
    { id: "agent", label: "Agent", description: "工具和运行时设置", icon: Bot },
    { id: "memory", label: "Memory", description: "查看长期记忆", icon: Brain },
    { id: "skills", label: "Skills", description: "查看可用技能", icon: Sparkles },
    { id: "plugins", label: "Plugins", description: "查看已安装扩展", icon: Boxes },
    { id: "mcp", label: "MCP", description: "查看外部工具服务", icon: Plug },
    { id: "automations", label: "Automations", description: "查看和调整自动化任务", icon: CalendarClock },
  ];
  const settingsPopover = settingsMenuOpen && <div className="settings-popover" role="menu">
    <div className="settings-popover-label">Settings</div>
    {settingsItems.map((item) => { const Icon = item.icon; return <button type="button" role="menuitem" key={item.id} onClick={() => { onSettingsChange(item.id); setSettingsMenuOpen(false); }}><Icon size={15} /><span><strong>{item.label}</strong><small>{item.description}</small></span><ChevronRight size={13} /></button>; })}
  </div>;
  const sessionRow = (item: WorkspaceSessions["sessions"][number]) => <div className={`session-row ${item.session_id === selectedSessionId ? "selected" : ""}`} key={item.session_id}><button className="session-button" title={item.title} disabled={loadingSessionId === item.session_id} onClick={() => void selectSession(item.session_id)}>{busyBySession[item.session_id] ? <LoaderCircle size={15} className="spin" role="img" aria-label="正在执行任务" /> : item.forked_from ? <GitFork size={15} aria-label="分支会话" /> : <MessageSquare size={15} />}<span>{item.title}</span></button><button className="delete-session" aria-label={`删除会话 ${item.title}`} title="删除会话" disabled={loadingSessionId === item.session_id || Boolean(busyBySession[item.session_id])} onClick={(event) => { event.stopPropagation(); void onRemoveSession(item.session_id); }}><Trash2 size={14} /></button></div>;

  return <div className={`app-shell ${sessionsCollapsed ? "sessions-collapsed" : ""} ${workspaceCollapsed ? "workspace-collapsed" : ""}`}>
      <aside className={`sessions-panel ${sessionsCollapsed ? "collapsed" : ""}`} aria-label="Sessions">
        <div className={`sessions-header ${sessionsCollapsed ? "rail" : "brand"}`}>
          {sessionsCollapsed
            ? <button className="sidebar-rail-logo" aria-label="展开会话栏" title="展开会话栏" onClick={() => setSessionsCollapsed(false)}><img src="/nosis-avatar-128.png" alt="" /></button>
            : <span>Nosis<span className="brand-dot">.</span></span>}
          <div className="sessions-header-actions">
            <SessionSearch collapsed={sessionsCollapsed} onSelect={async (match) => {
              setSettingsMenuOpen(false);
              return onSearchSelect(match);
            }} />
            {!sessionsCollapsed && <button className="sidebar-collapse-button" aria-label="收起会话栏" title="收起会话栏" onClick={() => { setSessionsCollapsed(true); setSettingsMenuOpen(false); }}><PanelLeftClose size={17} /></button>}
          </div>
        </div>
        {sessionsCollapsed ? <>
          <button className="sidebar-rail-button" aria-label="新建会话" title="New chat" onClick={() => createNewChat()}><Plus size={19} /></button>
          <div className="settings-menu-wrap rail" ref={settingsMenuRef}>
            {settingsPopover}
            <button className={`sidebar-rail-button ${settingsSection ? "selected" : ""}`} aria-label="设置" title="Settings" aria-expanded={settingsMenuOpen} onClick={() => setSettingsMenuOpen((open) => !open)}><SettingsIcon size={17} /></button>
          </div>
        </> : <>
          <div className="new-chat-actions">
            <button className="new-chat" onClick={() => createNewChat()}><Plus size={17} /> New chat</button>
          </div>
          <nav className="session-list">
            <div className="section-label">Projects</div>
            {projectGroups.map((group) => {
              const expanded = expandedWorkspaces.has(group.workspace);
              return <section className="workspace-group" key={group.workspace}>
                <div className="workspace-group-header">
                  <button className="workspace-group-title" title={group.workspace} aria-expanded={expanded} onClick={() => setExpandedWorkspaces((previous) => {
                    const next = new Set(previous);
                    if (expanded) next.delete(group.workspace); else next.add(group.workspace);
                    return next;
                  })}><span className="workspace-chevron">{expanded ? <ChevronDown size={13} /> : <ChevronRight size={13} />}</span><span className="workspace-group-name">{group.workspace.split(/[\\/]/).pop() || group.workspace}</span><small>{group.workspace}</small></button>
                  <button className="workspace-new-session" aria-label={`在 ${group.workspace} 中新建会话`} title="在此工作区新建会话" onClick={() => createNewChat(group.workspace)}><Plus size={14} /></button>
                </div>
                {expanded && group.sessions.map(sessionRow)}
              </section>;
            })}
            {projectGroups.length === 0 && <p className="session-empty">暂无项目会话。</p>}
            <div className="section-label chat-section-label">Chat</div>
            <section className="chat-session-group">
              {scratchSessions.map(sessionRow)}
              {scratchSessions.length === 0 && <p className="session-empty">暂无聊天。</p>}
            </section>
          </nav>
          <div className="settings-menu-wrap" ref={settingsMenuRef}>
            {settingsPopover}
            <button className={`sidebar-footer ${settingsSection ? "selected" : ""}`} aria-expanded={settingsMenuOpen} onClick={() => setSettingsMenuOpen((open) => !open)}><SettingsIcon size={14} /> Settings<ChevronDown size={12} /></button>
          </div>
        </>}
      </aside>
      {children}
      {!settingsSection && selectedSession && <Workspace version={workspaceVersion} workspace={selectedSession.workspace} collapsed={workspaceCollapsed} onCollapsedChange={setWorkspaceCollapsed} />}
    </div>;
}
