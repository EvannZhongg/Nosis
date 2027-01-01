import { useEffect, useState } from "react";
import type { WorkspaceOption, WorkspaceSessions } from "./api";

type SessionListSnapshot = {
  groups: WorkspaceSessions[];
  running: string[];
};

export function useSessionList() {
  const [snapshot, setSnapshot] = useState<SessionListSnapshot | null>(null);
  const [workspaceOptions, setWorkspaceOptions] = useState<WorkspaceOption[]>([]);
  const [error, setError] = useState("");

  useEffect(() => {
    const stream = new EventSource("/api/session-list/stream");
    stream.onmessage = ({ data }) => {
      const next: SessionListSnapshot = JSON.parse(data);
      setSnapshot(next);
      setError("");
      // Title and activity changes don't change the picker in every mounted chat.
      setWorkspaceOptions((current) => {
        if (current.length === next.groups.length && current.every((option, i) =>
          option.workspace === next.groups[i].workspace && option.scratch === next.groups[i].scratch
        )) return current;
        return next.groups.map(({ workspace, scratch }) => ({ workspace, scratch }));
      });
    };
    stream.onerror = () => setError("会话列表连接已断开。");
    return () => stream.close();
  }, []);

  return { snapshot, workspaceOptions, error };
}
