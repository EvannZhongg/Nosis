// @vitest-environment jsdom
import { act, type ComponentProps } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Session, WorkspaceSessions } from "../src/api";
import { App } from "../src/App";

const { renderChat } = vi.hoisted(() => ({ renderChat: vi.fn() }));
vi.mock("../src/Chat", async () => {
  const { memo } = await import("react");
  return { Chat: memo((props: ComponentProps<typeof import("../src/Chat").Chat>) => {
    renderChat(props);
    const { session, selected } = props;
    return <div data-chat={session.session_id} data-selected={selected} data-workspace={session.workspace ?? ""} data-items={session.items.length} />;
  }) };
});
vi.mock("../src/Workspace", () => ({ Workspace: ({ collapsed, onCollapsedChange }: { collapsed: boolean; onCollapsedChange: (value: boolean) => void }) =>
  <button aria-label={collapsed ? "展开工作区" : "收起工作区"} onClick={() => onCollapsedChange(!collapsed)} />,
}));
vi.mock("../src/Settings", () => ({ Settings: () => null }));

const workspace = "F:\\Project";
const storedSessions: Session[] = ["first", "second"].map((session_id) => ({
  session_id, workspace, permission_preset: "ask_for_approval", items: [],
}));

describe("session deletion navigation", () => {
  let container: HTMLDivElement;
  let root: Root;
  let groups: WorkspaceSessions[];
  const fetchMock = vi.fn();
  const confirmMock = vi.fn();

  beforeEach(() => {
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
    vi.stubGlobal("fetch", fetchMock);
    vi.spyOn(window, "confirm").mockImplementation(confirmMock);
    confirmMock.mockReset().mockReturnValue(true);
    localStorage.clear();
    localStorage.setItem("nosis.selectedSessionId", "first");
    groups = [{ workspace, sessions: storedSessions.map(({ session_id }) => ({ session_id, title: session_id })) }];
    renderChat.mockClear();
    fetchMock.mockReset().mockImplementation(async (url: string, options?: RequestInit) => {
      if (options?.method === "DELETE") {
        const id = url.split("/").pop();
        groups = groups.map((group) => ({ ...group, sessions: group.sessions.filter((session) => session.session_id !== id) }));
        return { ok: true };
      }
      const data = url === "/api/sessions" ? groups
        : url === "/api/models" ? { default: "main", models: [] }
        : url === "/api/active-sessions" ? storedSessions.map((session) => ({ ...session, phase: "idle", provider: null }))
        : storedSessions.find((session) => url === `/api/sessions/${session.session_id}`);
      if (data === undefined) throw new Error(`Unexpected request: ${url}`);
      return { ok: true, json: async () => data };
    });
    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    localStorage.clear();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  async function mount() {
    await act(async () => root.render(<App />));
  }

  async function remove(id: string) {
    await act(async () => container.querySelector<HTMLButtonElement>(`[aria-label="删除会话 ${id}"]`)!.click());
  }

  it("keeps every mounted chat out of sidebar collapse, menus and project expansion updates", async () => {
    await mount();
    const first = container.querySelector('[data-chat="first"]');
    const second = container.querySelector('[data-chat="second"]');
    renderChat.mockClear();
    for (const label of ["收起会话栏", "展开会话栏", "收起工作区", "展开工作区"]) {
      await act(async () => container.querySelector<HTMLButtonElement>(`[aria-label="${label}"]`)!.click());
    }
    await act(async () => container.querySelector<HTMLButtonElement>(".workspace-group-title")!.click());
    await act(async () => container.querySelector<HTMLButtonElement>(".sidebar-footer")!.click());
    expect(container.querySelector('[role="menu"]')).not.toBeNull();
    expect(renderChat).not.toHaveBeenCalled();
    expect(container.querySelector('[data-chat="first"]')).toBe(first);
    expect(container.querySelector('[data-chat="second"]')).toBe(second);
  });

  it("updates only the affected chat when its runtime reports state", async () => {
    await mount();
    const props = renderChat.mock.calls.find(([props]) => props.session.session_id === "first")![0];
    renderChat.mockClear();
    await act(async () => props.onBusyChange("first", true));
    expect(renderChat.mock.calls.map(([props]) => props.session.session_id)).toEqual(["first"]);
    expect(container.querySelector(".status-label")!.textContent).toBe("Working");
    renderChat.mockClear();
    await act(async () => props.onProviderChange("first", "another-provider"));
    expect(renderChat.mock.calls.map(([props]) => props.session.session_id)).toEqual(["first"]);
    expect(renderChat.mock.calls[0][0].provider).toBe("another-provider");
  });

  it("opens a blank New chat after deleting the selected session", async () => {
    const id = "first";
    await mount();
    expect(container.querySelector('[data-selected="true"]')!.getAttribute("data-chat")).toBe("first");
    const remainingId = "second";
    const remainingChat = container.querySelector(`[data-chat="${remainingId}"]`);
    await remove(id);

    const selected = container.querySelector('[data-selected="true"]')!;
    const selectedId = selected.getAttribute("data-chat");
    expect(selectedId).not.toBe("first");
    expect(selectedId).not.toBe("second");
    expect(selected.getAttribute("data-items")).toBe("0");
    expect(selected.getAttribute("data-workspace")).toBe("");
    expect(container.querySelector(".breadcrumb")!.textContent).toContain("New chat");
    expect(localStorage.getItem("nosis.selectedSessionId")).toBe(selectedId);
    expect(container.querySelector(`[data-chat="${id}"]`)).toBeNull();
    expect(container.querySelector(`[data-chat="${remainingId}"]`)).toBe(remainingChat);
    expect(container.querySelector(`[aria-label="删除会话 ${id}"]`)).toBeNull();
    expect(fetchMock.mock.calls.filter(([, options]) => options?.method === "DELETE").map(([url]) => url)).toEqual([`/api/sessions/${id}`]);
  });

  it("keeps the selected chat mounted when another session is deleted", async () => {
    await mount();
    const selected = container.querySelector('[data-selected="true"]');
    await remove("second");

    expect(container.querySelector('[data-selected="true"]')).toBe(selected);
    expect(selected!.getAttribute("data-chat")).toBe("first");
    expect(container.querySelectorAll("[data-chat]")).toHaveLength(1);
    expect(container.querySelector(".breadcrumb")!.textContent).toContain("first");
    expect(localStorage.getItem("nosis.selectedSessionId")).toBe("first");
    expect(container.querySelector('[data-chat="second"]')).toBeNull();
    expect(container.querySelector('[aria-label="删除会话 second"]')).toBeNull();
    expect(fetchMock.mock.calls.filter(([, options]) => options?.method === "DELETE").map(([url]) => url)).toEqual(["/api/sessions/second"]);
  });

  it("keeps a New chat selected when another session is deleted", async () => {
    await mount();
    await act(async () => container.querySelector<HTMLButtonElement>(".new-chat")!.click());
    const selected = container.querySelector('[data-selected="true"]');
    const selectedId = selected!.getAttribute("data-chat");
    await remove("first");

    expect(container.querySelector('[data-selected="true"]')).toBe(selected);
    expect(localStorage.getItem("nosis.selectedSessionId")).toBe(selectedId);
    expect(container.querySelector('[data-chat="first"]')).toBeNull();
    expect(container.querySelectorAll("[data-chat]")).toHaveLength(2);
  });

  it("keeps the chat selected while deletion is pending", async () => {
    await mount();
    let finishDeletion!: (response: { ok: boolean }) => void;
    fetchMock.mockImplementationOnce(() => new Promise((resolve) => { finishDeletion = resolve; }));
    await remove("first");
    await act(async () => container.querySelector<HTMLButtonElement>('[title="second"]')!.click());
    const selected = container.querySelector('[data-selected="true"]');
    groups[0].sessions = groups[0].sessions.filter((session) => session.session_id !== "first");
    await act(async () => finishDeletion({ ok: true }));

    expect(container.querySelector('[data-selected="true"]')).toBe(selected);
    expect(selected!.getAttribute("data-chat")).toBe("second");
    expect(localStorage.getItem("nosis.selectedSessionId")).toBe("second");
    expect(container.querySelector('[data-chat="first"]')).toBeNull();
    expect(container.querySelectorAll("[data-chat]")).toHaveLength(1);
  });

  it("opens a blank chat when the last saved session is deleted", async () => {
    groups[0].sessions = groups[0].sessions.filter((session) => session.session_id === "first");
    await mount();
    await remove("first");
    expect(container.querySelector('[data-selected="true"]')!.getAttribute("data-chat")).not.toBe("first");
    expect(container.querySelector(".breadcrumb")!.textContent).toContain("New chat");
    expect(container.querySelectorAll(".session-row")).toHaveLength(0);
  });

  it("keeps the current chat when deletion is cancelled or fails", async () => {
    await mount();
    confirmMock.mockReturnValueOnce(false);
    await remove("first");
    expect(fetchMock.mock.calls.some(([, options]) => options?.method === "DELETE")).toBe(false);
    fetchMock.mockResolvedValueOnce({ ok: false, status: 409, json: async () => ({ detail: "会话正在运行。" }) });
    await remove("first");
    expect(container.querySelector('[data-selected="true"]')!.getAttribute("data-chat")).toBe("first");
    expect(container.querySelector('[aria-label="删除会话 first"]')).not.toBeNull();
    expect(container.querySelector('[role="alert"]')!.textContent).toContain("会话正在运行。");
  });
});
