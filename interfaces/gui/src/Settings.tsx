import { useEffect, useMemo, useState, type ReactNode } from "react";
import { ArrowLeft, Boxes, Check, ChevronRight, CircleAlert, FolderKanban, Globe2, KeyRound, MessageSquare, Plus, RefreshCw, Save, Search, ServerCog } from "lucide-react";
import type { ModelSetting } from "@nosis/protocol/internal";
import type { PermissionPreset } from "@nosis/protocol";
import { PERMISSION_LABELS, PERMISSION_OPTIONS } from "./permissions";
import { get, put, type MemoryDocument, type MemorySnapshot, type SettingsSnapshot, type AutomationSummary, type AutomationTrigger } from "./api";

export type SettingsSection = "providers" | "agent" | "memory" | "skills" | "plugins" | "mcp" | "automations";

const sectionLabels: Record<SettingsSection, string> = {
  providers: "Providers",
  agent: "Agent",
  memory: "Memory",
  skills: "Skills",
  plugins: "Plugins",
  mcp: "MCP",
  automations: "Automations",
};

export function Settings({ section, onClose, onChanged, onOpenSession }: { section: SettingsSection; onClose: () => void; onChanged: () => void; onOpenSession: (sessionId: string) => void }) {
  const [settings, setSettings] = useState<SettingsSnapshot>();
  const [selected, setSelected] = useState("");
  const [error, setError] = useState("");
  const [saving, setSaving] = useState(false);
  const [automationRefresh, setAutomationRefresh] = useState(0);
  const [memoryRefresh, setMemoryRefresh] = useState(0);

  async function refresh() {
    try {
      const value = await get<SettingsSnapshot>("/api/settings");
      setSettings(value);
      if (!selected && value.providers[0]) setSelected(value.providers[0].id);
      setError("");
    } catch (reason) {
      setError(String(reason));
    }
  }

  useEffect(() => {
    if (section !== "memory" && section !== "automations") void refresh();
  }, [section]);

  async function saveProvider(id: string, payload: unknown) {
    setSaving(true);
    try {
      const value = await put<SettingsSnapshot>(`/api/settings/providers/${encodeURIComponent(id)}`, { ...(payload as object), expected_revision: settings?.revision });
      setSettings(value);
      setSelected(id);
      setError("");
      onChanged();
    } catch (reason) {
      setError(String(reason));
    } finally {
      setSaving(false);
    }
  }

  async function saveAgent(payload: unknown) {
    setSaving(true);
    try {
      setSettings(await put<SettingsSnapshot>("/api/settings/agent", { ...(payload as object), expected_revision: settings?.revision }));
      setError("");
    } catch (reason) {
      setError(String(reason));
    } finally {
      setSaving(false);
    }
  }

  async function saveRouting(payload: unknown) {
    setSaving(true);
    try {
      setSettings(await put<SettingsSnapshot>("/api/settings/routing", { ...(payload as object), expected_revision: settings?.revision }));
      setError("");
      onChanged();
    } catch (reason) {
      setError(String(reason));
    } finally {
      setSaving(false);
    }
  }

  return <section className="settings-shell">
    <header className="settings-header">
      <h1>{sectionLabels[section]}</h1>
      <div className="settings-header-actions"><button className="secondary-button" onClick={() => section === "automations" ? setAutomationRefresh((value) => value + 1) : section === "memory" ? setMemoryRefresh((value) => value + 1) : void refresh()} disabled={saving}><RefreshCw size={14} /> 刷新</button><button className="settings-back" onClick={onClose}><ArrowLeft size={14} /> 返回对话</button></div>
    </header>
    {error && <div className="settings-error" role="alert"><CircleAlert size={15} /><span>{error}</span></div>}
    <div className="settings-layout"><main className="settings-content">
        {!settings && section !== "memory" && section !== "automations" ? <LoadingState /> : section === "automations" ? <AutomationSettings refreshVersion={automationRefresh} onOpenSession={onOpenSession} /> : section === "memory" ? <MemorySettings refreshVersion={memoryRefresh} /> : section === "providers" ? <ProviderSettings settings={settings!} selected={selected} onSelect={setSelected} saving={saving} onSave={saveProvider} onSaveRouting={saveRouting} />
          : section === "agent" ? <AgentSettingsForm key={settings!.revision} settings={settings!} saving={saving} onSave={saveAgent} />
          : section === "skills" ? <DetailCollection eyebrow="Skill library" items={settings!.skills.map((item) => ({ id: item.id, title: item.name, subtitle: `${item.source} · ${item.path}`, body: item.content, status: "Available" }))} selected={selected} onSelect={setSelected} empty="没有发现 Skill。" />
          : section === "plugins" ? <DetailCollection eyebrow="Plugin catalog" items={settings!.plugins.map((item) => ({ id: item.name, title: item.name, subtitle: item.description ?? item.path, status: item.enabled ? "Enabled" : "Disabled", body: JSON.stringify({ version: item.version, capabilities: item.capabilities, components: item.components, path: item.path }, null, 2) }))} selected={selected} onSelect={setSelected} empty="没有发现 Plugin。" />
          : <DetailCollection eyebrow="MCP registry" items={settings!.mcp_servers.map((item) => ({ id: item.id, title: item.id, subtitle: `${item.transport} · ${item.source}`, status: item.enabled ? "Enabled" : "Disabled", body: JSON.stringify(item, null, 2) }))} selected={selected} onSelect={setSelected} empty={settings!.agent.mcp_enabled ? "没有配置 MCP Server。" : "MCP 当前已关闭。"} />}
        {settings && settings.warnings.length > 0 && <details className="settings-warnings"><summary><CircleAlert size={14} /> {settings.warnings.length} 条配置警告</summary>{settings.warnings.map((warning) => <p key={warning}>{warning}</p>)}</details>}
      </main>
    </div>
  </section>;
}

function formatAutomationTime(value?: string | null) {
  if (!value) return null;
  return new Intl.DateTimeFormat("zh-CN", {
    month: "numeric",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  }).format(new Date(value));
}

function formatInterval(seconds: number) {
  if (seconds % 86400 === 0) return `${seconds / 86400} 天`;
  if (seconds % 3600 === 0) return `${seconds / 3600} 小时`;
  if (seconds % 60 === 0) return `${seconds / 60} 分钟`;
  return `${seconds} 秒`;
}

function formatAutomationTrigger(trigger: AutomationTrigger) {
  if (trigger.type === "once") {
    return `一次性 · ${formatAutomationTime(trigger.at)}`;
  }
  if (trigger.type === "interval") {
    const start = formatAutomationTime(trigger.start_at);
    return `每 ${formatInterval(trigger.seconds)}${start ? ` · 起始 ${start}` : ""}`;
  }
  if (trigger.type === "mcp_event") return "MCP · " + trigger.server + " / " + trigger.name;
  if (trigger.type === "probe") return trigger.script + " · 每 " + formatInterval(trigger.seconds) + " 检测";
  return `Cron ${trigger.expression} · ${trigger.timezone}`;
}

function automationStatus(item: AutomationSummary) {
  const status = (item.active_run ?? item.latest_run)?.status;
  if (status === "queued") return { label: "排队中", tone: "running" };
  if (status === "running") return { label: "执行中", tone: "running" };
  if (status === "cancelled") return { label: "已取消", tone: "muted" };
  if (status === "interrupted") return { label: "执行中断", tone: "failed" };
  if (status === "failed") return { label: "执行失败", tone: "failed" };
  if (status === "skipped") return { label: "已跳过", tone: "muted" };
  if (item.trigger_error) return { label: "触发异常", tone: "failed" };
  const hasNextOccurrence = (Boolean(item.next_run_at) || item.trigger.type === "mcp_event")
    && (item.max_runs === null || item.run_count < item.max_runs)
    && (!item.end_at || Date.parse(item.end_at) >= Date.now());
  if (status === "completed" && !hasNextOccurrence) return { label: "已完成", tone: "muted" };
  if (!item.enabled) return { label: "已停用", tone: "muted" };
  if (!hasNextOccurrence) return { label: "已结束", tone: "muted" };
  return { label: "已启用", tone: "active" };
}

function AutomationSettings({ refreshVersion, onOpenSession }: { refreshVersion: number; onOpenSession: (sessionId: string) => void }) {
  const [items, setItems] = useState<AutomationSummary[]>([]);
  const [error, setError] = useState("");
  const refresh = () => get<AutomationSummary[]>("/api/automations").then((value) => { setItems(value); setError(""); }).catch((reason) => setError(String(reason)));
  useEffect(() => { void refresh(); }, [refreshVersion]);
  return <div className="automation-settings">
    {error && <p className="automation-error">{error}</p>}
    {items.length === 0 ? <div className="empty-settings"><strong>暂无自动化任务</strong></div> : <div className="automation-list">{items.map((item) => {
      const status = automationStatus(item);
      const time = formatAutomationTime(item.next_run_at ?? item.latest_run?.scheduled_for);
      const end = formatAutomationTime(item.end_at);
      return <section className="automation-row" key={item.automation_id}>
        <span className={`automation-state ${status.tone}`} aria-hidden="true" />
        <div className="automation-copy">
          <div className="automation-heading"><strong title={item.title}>{item.title}</strong><span className="automation-preview"> · {item.prompt}</span></div>
          <small title={item.workspace}>{formatAutomationTrigger(item.trigger)} · {item.session === "current" ? "原会话" : "独立会话"} · 已执行 {item.run_count}{item.max_runs === null ? "" : " / " + item.max_runs} 次{item.truncated ? " · 部分历史事件不可用" : ""} · {PERMISSION_LABELS[item.permission_preset]} · {item.workspace}{time ? ` · ${item.next_run_at ? "下次" : "最近"} ${time}` : ""}{end ? ` · 截止 ${end}` : ""}</small>
        </div>
        <span className={`automation-status ${status.tone}`} title={item.trigger_error ?? (item.active_run ?? item.latest_run)?.error ?? undefined}>{status.label}</span>
        <button className="automation-session-button" disabled={!item.session_available} title={item.session_available ? `打开 Session ${item.target_session_id}` : "本次执行尚未生成会话记录"} onClick={() => onOpenSession(item.target_session_id)}><MessageSquare size={13} />{item.session_available ? "会话" : "无记录"}</button>
      </section>;
    })}</div>}
  </div>;
}

function LoadingState() {
  return <div className="settings-loading"><span className="settings-loading-mark" /><span>Loading configuration</span></div>;
}

const memoryKinds: { key: keyof MemoryDocument; label: string }[] = [
  { key: "preferences", label: "Preferences" },
  { key: "facts", label: "Facts" },
  { key: "decisions", label: "Decisions" },
];

function memoryEntryCount(memory: MemoryDocument) {
  return memory.preferences.length + memory.facts.length + memory.decisions.length;
}

function workspaceName(path: string) {
  return path.split(/[\\/]/).filter(Boolean).pop() ?? path;
}

function MemoryDocumentView({ memory }: { memory: MemoryDocument }) {
  if (memoryEntryCount(memory) === 0) return <p className="memory-empty">暂无记忆。</p>;
  return <div className="memory-document">{memoryKinds.map(({ key, label }) => memory[key].length > 0 && <section key={key} className="memory-group"><h4>{label}<span>{memory[key].length}</span></h4><ul>{memory[key].map((entry, index) => <li key={`${key}:${index}`}>{entry}</li>)}</ul></section>)}</div>;
}

function MemorySettings({ refreshVersion }: { refreshVersion: number }) {
  const [snapshot, setSnapshot] = useState<MemorySnapshot>();
  const [selected, setSelected] = useState("");
  const [query, setQuery] = useState("");
  const [error, setError] = useState("");

  useEffect(() => {
    let cancelled = false;
    setSnapshot(undefined);
    get<MemorySnapshot>("/api/memory").then((value) => {
      if (cancelled) return;
      setSnapshot(value);
      setSelected((current) => value.workspaces.some((item) => item.workspace === current) ? current : value.workspaces[0]?.workspace ?? "");
      setError("");
    }).catch((reason) => { if (!cancelled) setError(String(reason)); });
    return () => { cancelled = true; };
  }, [refreshVersion]);

  const matches = useMemo(() => {
    if (!snapshot) return [];
    const normalized = query.trim().toLocaleLowerCase();
    return normalized
      ? snapshot.workspaces.filter((item) => item.workspace.toLocaleLowerCase().includes(normalized))
      : snapshot.workspaces;
  }, [query, snapshot]);
  const visible = matches.slice(0, 50);
  const selectedMemory = visible.find((item) => item.workspace === selected) ?? visible[0];

  if (error) return <div className="settings-error memory-page-error" role="alert"><CircleAlert size={15} /><span>{error}</span></div>;
  if (!snapshot) return <LoadingState />;
  return <div className="memory-settings">
    <SettingsCard title="Global memory" description="用于所有 Workspace 的长期偏好和稳定事实。" action={<span className="memory-scope"><Globe2 size={13} /> Global</span>}><MemoryDocumentView memory={snapshot.global} /></SettingsCard>
    <SettingsCard title="Workspace memory" description={`按 Workspace 隔离的长期事实与决定，共 ${snapshot.workspaces.length} 个。`} action={<span className="memory-scope"><FolderKanban size={13} /> Workspace</span>}>
      {snapshot.workspaces.length === 0 ? <p className="memory-empty">暂无 Workspace Memory。</p> : <div className="memory-workspace-layout">
        <aside className="memory-workspace-picker">
          <label className="memory-search"><Search size={13} /><input value={query} onChange={(event) => setQuery(event.target.value)} placeholder="搜索 Workspace 路径" /></label>
          <div className="memory-match-count">{query ? `${matches.length} 个匹配结果` : `${snapshot.workspaces.length} 个 Workspace`}</div>
          <div className="memory-workspace-list">{visible.map((item) => <button key={item.workspace} className={item.workspace === selectedMemory?.workspace ? "selected" : ""} title={item.workspace} onClick={() => setSelected(item.workspace)}><strong>{workspaceName(item.workspace)}</strong><small>{item.workspace}</small><span>{memoryEntryCount(item.memory)}</span></button>)}{visible.length === 0 && <p>没有匹配的 Workspace。</p>}</div>
          {matches.length > 50 && <small className="memory-list-hint">仅显示前 50 个，请继续缩小搜索范围。</small>}
        </aside>
        <div className="memory-workspace-detail">{selectedMemory ? <><div className="memory-workspace-heading"><strong>{workspaceName(selectedMemory.workspace)}</strong><span title={selectedMemory.workspace}>{selectedMemory.workspace}</span></div><MemoryDocumentView memory={selectedMemory.memory} /></> : <p className="memory-empty">请选择一个 Workspace。</p>}</div>
      </div>}
    </SettingsCard>
  </div>;
}

function SettingsCard({ title, description, action, children, className = "" }: { title: string; description?: string; action?: ReactNode; children: ReactNode; className?: string }) {
  return <section className={`settings-card ${className}`}><header className="settings-card-header"><div><h3>{title}</h3>{description && <p>{description}</p>}</div>{action}</header><div className="settings-card-body">{children}</div></section>;
}

function ProviderSettings({ settings, selected, onSelect, saving, onSave, onSaveRouting }: { settings: SettingsSnapshot; selected: string; onSelect: (id: string) => void; saving: boolean; onSave: (id: string, payload: unknown) => Promise<void>; onSaveRouting: (payload: unknown) => Promise<void> }) {
  const provider = settings.providers.find((item) => item.id === selected) ?? settings.providers[0];
  const creating = selected === "__new__";
  const editKey = creating ? "__new__" : provider?.id ?? "";
  return <div className="provider-layout">
    <aside className="provider-catalog">
      <button className="provider-add" onClick={() => onSelect("__new__")}><Plus size={15} /><span>New provider</span></button>
      <div className="provider-count">{settings.providers.length} configured</div>
      <div className="provider-list">
        {settings.providers.map((item) => <button key={item.id}
          className={!creating && item.id === provider?.id ? "selected" : ""} onClick={() => onSelect(item.id)}>
          <span className={`provider-status ${item.credential.configured || item.url?.includes("localhost") ? "ready" : ""}`} />
          <span className="provider-list-copy"><strong>{item.id}</strong><small>{Object.keys(item.models).join(", ")}</small></span>
          {settings.default_model.startsWith(item.id + "/") && <span className="default-badge">Default</span>}
        </button>)}
      </div>
    </aside>
    <div className="provider-editor">
      <ProviderForm key={`${settings.revision}:${editKey}`} provider={creating ? undefined : provider}
        defaultModel={settings.default_model} saving={saving} onSave={onSave} />
      <RoutingForm key={`routes:${settings.revision}`} settings={settings} saving={saving} onSave={onSaveRouting} />
    </div>
  </div>;
}

function RoutingForm({ settings, saving, onSave }: { settings: SettingsSnapshot; saving: boolean; onSave: (payload: unknown) => Promise<void> }) {
  const [routing, setRouting] = useState(() => structuredClone(settings.routing));
  const modelOptions = (optional: boolean) => <>
    {optional && <option value="">Inherit / Not configured</option>}
    {settings.providers.map(({ id, models }) => <optgroup key={id} label={id}>
      {Object.entries(models).map(([alias, entry]) => <option key={alias} value={`${id}/${alias}`}>
        {id}/{alias}{alias !== entry.model && ` · ${entry.model}`}
      </option>)}
    </optgroup>)}
  </>;
  const routes = [
    ["main_agent", "Main agent"], ["fast_model", "Fast model"], ["vision_model", "Vision model"],
    ["subagent", "Sub-agent"], ["subagent_vision_model", "Sub-agent vision"],
  ] as const;
  return <form onSubmit={(event) => { event.preventDefault(); void onSave(routing); }}>
    <SettingsCard title="Provider routing" description="Choose the defaults used by new sessions, fast tasks, vision tasks, and sub-agents."
      action={<button className="secondary-button" disabled={saving}><Save size={14} /> Save routing</button>}>
      <div className="settings-fields-grid">
        {routes.map(([field, label]) => <Field key={field} label={label}>
          <select value={routing[field] ?? ""} onChange={(event) => setRouting({ ...routing, [field]: event.target.value || null })}>
            {modelOptions(field !== "main_agent")}
          </select>
        </Field>)}
      </div>
      {Object.entries(routing.roles).map(([name, route]) => <div className="routing-role" key={name}>
        <div className="routing-role-name"><ServerCog size={14} />{name}</div>
        <div className="settings-fields-grid">
          {(["model", "vision_model"] as const).map((field) => <Field key={field} label={field === "model" ? "Model" : "Vision model"}>
            <select value={route[field] ?? ""} onChange={(event) => setRouting({
              ...routing, roles: { ...routing.roles, [name]: { ...route, [field]: event.target.value } },
            })}>{modelOptions(true)}</select>
          </Field>)}
        </div>
      </div>)}
    </SettingsCard>
  </form>;
}

function ProviderForm({ provider, defaultModel, saving, onSave }: {
  provider?: SettingsSnapshot["providers"][number];
  defaultModel: string;
  saving: boolean;
  onSave: (id: string, payload: unknown) => Promise<void>;
}) {
  const [id, setId] = useState(provider?.id ?? "");
  const [url, setUrl] = useState(provider?.url ?? "");
  const [key, setKey] = useState("");
  const [clearKey, setClearKey] = useState(false);
  const [rows, setRows] = useState(() =>
    Object.entries(provider?.models ?? { "": { model: "" } }).map(([alias, settings]) => ({ alias, settings }))
  );
  const [defaultIndex, setDefaultIndex] = useState(() =>
    rows.findIndex(({ alias }) => `${id}/${alias}` === defaultModel)
  );
  const aliases = rows.map(({ alias }) => alias.trim());
  const duplicate = new Set(aliases).size !== rows.length;
  const credentialReady = provider?.credential.configured;
  const valid = !duplicate && id.trim() && rows.every(({ alias, settings }) => alias.trim() && settings.model.trim());
  function update(index: number, changes: Partial<ModelSetting>) {
    setRows(rows.map((row, i) => i === index ? { ...row, settings: { ...row.settings, ...changes } } : row));
  }
  function remove(index: number) {
    setRows(rows.filter((_, i) => i !== index));
    if (defaultIndex >= index) setDefaultIndex(defaultIndex === index ? -1 : defaultIndex - 1);
  }
  return <form onSubmit={(event) => {
    event.preventDefault();
    if (!valid) return;
    void onSave(id.trim(), {
      models: Object.fromEntries(rows.map(({ settings }, i) => [aliases[i], { ...settings, model: settings.model.trim() }])),
      url: url.trim() || null,
      api_key: clearKey ? { action: "clear" } : key ? { action: "set", value: key } : { action: "keep" },
      default_model: aliases[defaultIndex] ?? null,
    });
  }}>
    <SettingsCard className="provider-form-card" title={provider ? provider.id : "Create provider"}
      description="All models below share this URL and API key."
      action={<button className="primary-button" disabled={saving || !valid}><Save size={14} /> Save provider</button>}>
      <div className="credential-banner">
        <span className={`credential-icon ${credentialReady ? "ready" : ""}`}>{credentialReady ? <Check size={14} /> : <KeyRound size={14} />}</span>
        <span><strong>{credentialReady ? "Credential configured" : "No saved credential"}</strong>
          <small>{provider?.credential.env_name ? `Stored as ${provider.credential.env_name}` : "Keys are written to ~/.nosis/.env and never returned to the browser."}</small>
        </span>
      </div>
      <div className="settings-fields-grid">
        <Field label="Provider ID"><input value={id} onChange={(event) => setId(event.target.value)} disabled={Boolean(provider)} placeholder="openai" /></Field>
        <Field label="Base URL"><input value={url} onChange={(event) => setUrl(event.target.value)} placeholder="https://api.openai.com/v1" /></Field>
      </div>
      <Field label="API key" hint={credentialReady ? "Leave blank to keep the current key" : "Saved locally and never shown again"}>
        <input type="password" autoComplete="new-password" value={key} onChange={(event) => { setKey(event.target.value); setClearKey(false); }} placeholder={credentialReady ? "••••••••••••••••" : "Enter API key"} />
      </Field>
      {credentialReady && <Toggle checked={clearKey} onChange={(checked) => { setClearKey(checked); if (checked) setKey(""); }} label="Clear saved key" description="Remove the environment variable value on save." danger />}
      {rows.map(({ alias, settings }, index) => <section className="provider-model" key={index}>
        <div className="provider-model-heading">
          <label><input type="radio" name="default-model" checked={defaultIndex === index} onChange={() => setDefaultIndex(index)} /> Default for new sessions</label>
          <button className="secondary-button" type="button" disabled={rows.length === 1} onClick={() => remove(index)}>Remove model</button>
        </div>
        <div className="settings-fields-grid">
          <Field label="Profile ID" hint="Letters, numbers, dots, hyphens or underscores">
            <input placeholder="fast" pattern="[A-Za-z0-9][A-Za-z0-9._\-]*" value={alias} onChange={(event) => setRows(rows.map((row, i) => i === index ? { ...row, alias: event.target.value } : row))} />
          </Field>
          <Field label="Model" hint="Model ID sent to the service">
            <input value={settings.model} onChange={(event) => update(index, { model: event.target.value })} placeholder="openai/gpt-5" />
          </Field>
          <Field label="API"><select value={settings.api ?? ""} onChange={(event) => update(index, { api: event.target.value as ModelSetting["api"] || null })}>
            <option value="">Automatic</option><option value="responses">Responses</option><option value="chat_completions">Chat Completions</option>
          </select></Field>
          <Field label="Context window"><input type="number" min="1" value={settings.max_context_tokens ?? ""} onChange={(event) => update(index, { max_context_tokens: event.target.value ? Number(event.target.value) : null })} placeholder="Automatic" /></Field>
        </div>
      </section>)}
      {duplicate && <p role="alert">Each model needs a unique profile ID.</p>}
      <button className="secondary-button" type="button" onClick={() => setRows([...rows, { alias: "", settings: { model: "" } }])}><Plus size={14} /> Add model</button>
    </SettingsCard>
  </form>;
}

function AgentSettingsForm({ settings, saving, onSave }: { settings: SettingsSnapshot; saving: boolean; onSave: (payload: unknown) => Promise<void> }) {
  const [agent, setAgent] = useState(() => structuredClone(settings.agent));
  const update = (changes: Partial<typeof agent>) => setAgent((current) => ({ ...current, ...changes }));
  return <form className="agent-settings" onSubmit={(event) => { event.preventDefault(); void onSave(agent); }}><div className="settings-toolbar"><p>Changes apply when the next execution environment is created.</p><button className="primary-button" disabled={saving}><Save size={14} /> Save changes</button></div><SettingsCard title="新会话" description="设置新会话的初始权限模式。">
    <Field label="默认权限" hint="仅对新建会话生效。">
      <select value={agent.default_permission_preset} onChange={(event) => update({ default_permission_preset: event.target.value as PermissionPreset })}>
        {PERMISSION_OPTIONS.map(({ value, label }) => <option key={value} value={value}>{label}</option>)}
      </select>
    </Field>
  </SettingsCard><SettingsCard title="Runtime limits" description="Keep loops bounded and reserve enough room for a complete response."><div className="settings-fields-grid three-columns"><Field label="Repeated tool calls"><input type="number" min="1" value={agent.max_same_tool_calls} onChange={(event) => update({ max_same_tool_calls: Number(event.target.value) })} /></Field><Field label="Output reserve"><input type="number" min="1" value={agent.output_reserve_tokens} onChange={(event) => update({ output_reserve_tokens: Number(event.target.value) })} /></Field><Field label="Generation limit"><input type="number" min="1" value={agent.max_generation_tokens ?? ""} onChange={(event) => update({ max_generation_tokens: event.target.value ? Number(event.target.value) : null })} placeholder="Unlimited" /></Field></div></SettingsCard><SettingsCard title="Context" description="Control when older work is compressed and which workspace instructions are loaded."><div className="settings-fields-grid"><Field label="Keep recent units"><input type="number" min="1" value={agent.context.compression.keep_recent_units} onChange={(event) => update({ context: { compression: { ...agent.context.compression, keep_recent_units: Number(event.target.value) } } })} /></Field><Field label="Trigger ratio"><input type="number" min="0.01" max="0.99" step="0.01" value={agent.context.compression.trigger_ratio ?? ""} onChange={(event) => update({ context: { compression: { ...agent.context.compression, trigger_ratio: event.target.value ? Number(event.target.value) : null } } })} placeholder="Default" /></Field></div><Field label="Instruction files"><input value={agent.workspace_instruction_files.join(", ")} onChange={(event) => update({ workspace_instruction_files: event.target.value.split(",").map((item) => item.trim()).filter(Boolean) })} /></Field><div className="toggle-list"><Toggle checked={agent.context.compression.enabled} onChange={(checked) => update({ context: { compression: { ...agent.context.compression, enabled: checked } } })} label="Context compression" description="Summarize older context as the session approaches its limit." /><Toggle checked={agent.memory.enabled} onChange={(checked) => update({ memory: { ...agent.memory, enabled: checked } })} label="Long-term memory" description="Retain durable preferences, facts, and workspace decisions across sessions." /><Toggle checked={agent.mcp_enabled} onChange={(checked) => update({ mcp_enabled: checked })} label="MCP servers" description="Allow configured MCP servers to join the runtime." /></div><div className="settings-fields-grid"><Field label="Global memory budget"><input type="number" min="1" value={agent.memory.global_max_tokens} onChange={(event) => update({ memory: { ...agent.memory, global_max_tokens: Number(event.target.value) } })} /></Field><Field label="Workspace memory budget"><input type="number" min="1" value={agent.memory.workspace_max_tokens} onChange={(event) => update({ memory: { ...agent.memory, workspace_max_tokens: Number(event.target.value) } })} /></Field></div></SettingsCard><SettingsCard title="Main agent tools" description="Choose the capabilities available to the primary agent."><div className="tool-grid">{Object.entries(agent.tools).map(([name, enabled]) => <Toggle key={name} compact checked={enabled} onChange={(checked) => update({ tools: { ...agent.tools, [name]: checked } })} label={name.replaceAll("_", " ")} />)}</div></SettingsCard><SettingsCard title="Sub-agent roles" description="Enable specialist roles and control their tool access.">{Object.entries(agent.subagent_roles).length ? Object.entries(agent.subagent_roles).map(([name, role]) => <div className="settings-role" key={name}><div className="role-heading"><Toggle checked={role.enabled} onChange={(checked) => update({ subagent_roles: { ...agent.subagent_roles, [name]: { ...role, enabled: checked } } })} label={name} description={role.description} /></div><Field label="Description"><input value={role.description} onChange={(event) => update({ subagent_roles: { ...agent.subagent_roles, [name]: { ...role, description: event.target.value } } })} /></Field><div className="tool-grid">{Object.entries(role.tools).map(([tool, enabled]) => <Toggle key={tool} compact checked={enabled} onChange={(checked) => update({ subagent_roles: { ...agent.subagent_roles, [name]: { ...role, tools: { ...role.tools, [tool]: checked } } } })} label={tool.replaceAll("_", " ")} />)}</div></div>) : <p className="settings-muted">没有配置 Sub-agent role。</p>}</SettingsCard></form>;
}

function Field({ label, hint, children }: { label: string; hint?: string; children: ReactNode }) {
  return <label className="settings-field"><span>{label}</span>{children}{hint && <small>{hint}</small>}</label>;
}

function Toggle({ checked, disabled = false, onChange, label, description, compact = false, danger = false }: { checked: boolean; disabled?: boolean; onChange: (checked: boolean) => void; label: string; description?: string; compact?: boolean; danger?: boolean }) {
  return <label className={`settings-toggle ${compact ? "compact" : ""} ${danger ? "danger" : ""}`}><input type="checkbox" checked={checked} disabled={disabled} onChange={(event) => onChange(event.target.checked)} /><span className="toggle-control" /><span className="toggle-copy"><strong>{label}</strong>{description && <small>{description}</small>}</span></label>;
}

function DetailCollection({ eyebrow, items, selected, onSelect, empty }: { eyebrow: string; items: { id: string; title: string; subtitle: string; body: string; status: string }[]; selected: string; onSelect: (id: string) => void; empty: string }) {
  const item = useMemo(() => items.find((entry) => entry.id === selected) ?? items[0], [items, selected]);
  if (!item) return <div className="empty-settings"><Boxes size={24} /><strong>{empty}</strong><span>配置目录中还没有可展示的内容。</span></div>;
  return <div className="detail-layout"><div className="detail-list"><div className="provider-count">{items.length} discovered</div>{items.map((entry) => <button key={entry.id} className={entry.id === item.id ? "selected" : ""} onClick={() => onSelect(entry.id)}><span><strong>{entry.title}</strong><small>{entry.subtitle}</small></span><ChevronRight size={13} /></button>)}</div><SettingsCard key={item.id} title={item.title} description={item.subtitle} action={<span className="status-badge"><span className="status-dot" />{item.status}</span>}><div className="detail-eyebrow">{eyebrow}</div><pre className="settings-code">{item.body}</pre></SettingsCard></div>;
}
