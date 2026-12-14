import { memo, useEffect, useState } from "react";
import { ChevronDown, ChevronRight, File, Folder, FolderOpen, PanelRightClose, RefreshCw } from "lucide-react";
import { get, openWorkspaceFolder, type Directory } from "./api";
import { CopyTextButton } from "./CopyTextButton";

const DirectoryTree = memo(function DirectoryTreeView({ path, version, workspace }: { path: string; version: number; workspace: string }) {
  const [directory, setDirectory] = useState<Directory>();
  const [expanded, setExpanded] = useState<Set<string>>(new Set());
  const [error, setError] = useState("");
  const [loadingMore, setLoadingMore] = useState(false);

  useEffect(() => {
    let active = true;
    const query = `path=${encodeURIComponent(path)}&workspace=${encodeURIComponent(workspace)}`;
    get<Directory>(`/api/workspace?${query}`).then((data) => {
      if (active) { setDirectory(data); setError(""); }
    }).catch((error) => { if (active) setError(String(error)); });
    return () => { active = false; };
  }, [path, version, workspace]);

  if (error) return <p className="tree-error" role="alert">{error}</p>;
  if (!directory) return <p className="tree-loading">加载中…</p>;

  const entries = [...directory.entries].sort((a, b) =>
    Number(b.type === "directory") - Number(a.type === "directory") || a.name.localeCompare(b.name),
  );

  const loadMore = async () => {
    if (!directory.next_cursor || loadingMore) return;
    setLoadingMore(true);
    const query = `path=${encodeURIComponent(path)}&cursor=${encodeURIComponent(directory.next_cursor)}&workspace=${encodeURIComponent(workspace)}`;
    try {
      const next = await get<Directory>(`/api/workspace?${query}`);
      setDirectory({ ...next, entries: [...directory.entries, ...next.entries] });
      setError("");
    } catch (error) {
      setError(String(error));
    } finally {
      setLoadingMore(false);
    }
  };

  return (
    <>
      {path === "." && <div className="workspace-root" title={directory.root}><FolderOpen size={16} /><span>{directory.root.split("/").pop() || directory.root}</span></div>}
      <ul className="file-tree">
        {entries.map((entry) => {
          const childPath = path === "." ? entry.name : `${path}/${entry.name}`;
          const isOpen = expanded.has(entry.name);
          return <li key={entry.name}>
            {entry.type === "directory" ? <>
              <div className="tree-entry-row">
                <button className="tree-entry" title={childPath} aria-expanded={isOpen} onClick={() => setExpanded((previous) => {
                  const next = new Set(previous);
                  if (isOpen) next.delete(entry.name); else next.add(entry.name);
                  return next;
                })}>
                  {isOpen ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
                  {isOpen ? <FolderOpen size={15} /> : <Folder size={15} />}<span>{entry.name}</span>
                </button>
                <CopyTextButton className="tree-copy-button" label={`复制相对路径 ${childPath}`} getText={() => childPath} />
              </div>
              {isOpen && <DirectoryTree path={childPath} version={version} workspace={workspace} />}
            </> : <div className="tree-entry-row">
              <div className="tree-entry file-entry" title={childPath}><File size={15} /><span>{entry.name}</span>{entry.type === "symlink" && <span>↗</span>}</div>
              <CopyTextButton className="tree-copy-button" label={`复制相对路径 ${childPath}`} getText={() => childPath} />
            </div>}
          </li>;
        })}
        {entries.length === 0 && <li className="empty-directory">空目录</li>}
        {directory.has_more && <li><div className="tree-entry-row"><button className="tree-entry" disabled={loadingMore} onClick={() => { void loadMore(); }}>{loadingMore ? "加载中…" : "加载更多"}</button></div></li>}
      </ul>
    </>
  );
});

export const Workspace = memo(function Workspace({ version, workspace, collapsed, onCollapsedChange }: { version: number; workspace?: string | null; collapsed: boolean; onCollapsedChange: (collapsed: boolean) => void }) {
  const [refresh, setRefresh] = useState(0);
  const [error, setError] = useState("");
  const selectedWorkspace = workspace?.trim() ?? "";
  const openFolder = async () => {
    setError("");
    try {
      await openWorkspaceFolder(selectedWorkspace);
    } catch (error) {
      setError(String(error));
    }
  };
  return <aside className={`workspace-panel ${collapsed ? "collapsed" : ""}`} aria-label="Workspace">
    <button className="workspace-rail-button" aria-label="展开工作区" title="展开工作区" onClick={() => onCollapsedChange(false)}><Folder size={19} /></button>
    <div className="workspace-content">
      <header className="workspace-header"><span>Workspace</span><div className="workspace-header-actions"><button className="icon-button" aria-label="打开工作区文件夹" title="打开工作区文件夹" disabled={!selectedWorkspace} onClick={() => { void openFolder(); }}><FolderOpen size={14} /></button><button className="icon-button" aria-label="刷新目录" title="刷新目录" disabled={!selectedWorkspace} onClick={() => setRefresh((value) => value + 1)}><RefreshCw size={14} /></button><button className="icon-button" aria-label="收起工作区" title="收起工作区" onClick={() => onCollapsedChange(true)}><PanelRightClose size={15} /></button></div></header>
      <div className="workspace-files">{error && <p className="tree-error" role="alert">{error}</p>}{selectedWorkspace
        ? <DirectoryTree key={selectedWorkspace} path="." version={version + refresh} workspace={selectedWorkspace} />
        : <div className="workspace-unselected"><Folder size={20} /><span>未选择工作区</span></div>}
      </div>
    </div>
  </aside>;
});
