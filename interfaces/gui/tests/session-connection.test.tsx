// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Incoming, Outgoing } from "@nosis/protocol/internal";
import { useSessionRuntime, type SessionRuntime } from "../src/chat/useSessionRuntime";

class FakeWebSocket {
  static CONNECTING = 0;
  static OPEN = 1;
  static CLOSED = 3;
  static all: FakeWebSocket[] = [];

  readyState = FakeWebSocket.CONNECTING;
  sent: Outgoing[] = [];
  onopen: (() => void) | null = null;
  onmessage: ((event: { data: string }) => void) | null = null;
  onclose: (() => void) | null = null;
  onerror: (() => void) | null = null;

  constructor() { FakeWebSocket.all.push(this); }
  open() {
    this.readyState = FakeWebSocket.OPEN;
    this.onopen?.();
  }
  receive(message: Incoming) { this.onmessage?.({ data: JSON.stringify(message) }); }
  send(message: string) {
    if (this.readyState !== FakeWebSocket.OPEN) throw new Error("socket is not open");
    this.sent.push(JSON.parse(message));
  }
  close() {
    this.readyState = FakeWebSocket.CLOSED;
    this.onclose?.();
  }
  fail() {
    this.onerror?.();
    this.close();
  }
}

const noop = () => {};
const session = { session_id: "connection", workspace: "/workspace", items: [], permission_preset: "full_access" as const };
const providers = [{ id: "test", models: { main: { model: "test/model" }, fast: { model: "test/small" } } }];
const snapshot: Incoming = {
  type: "runtime_state", phase: "idle", turn_id: null, model_ref: "test/main",
  permission_preset: "full_access", context_window: null, cache_usage: null,
  jobs: [], approval: null, question: null, plan: null, event_sequence: 12,
};
let runtime: SessionRuntime;

function Harness({ selected = true }: { selected?: boolean }) {
  runtime = useSessionRuntime({
    session, selected, contextWindow: null, workspaceOptions: [], backgroundActive: false,
    providers, model_ref: "test/main", onModelChange: noop, onBusyChange: noop,
    onContextWindowChange: noop, onSessionAvailable: noop, onTurnEnd: noop, onInitialPromptConsumed: noop,
  });
  return null;
}

describe("session connection recovery", () => {
  let root: Root;
  let container: HTMLDivElement;
  let visibility: DocumentVisibilityState;
  const latest = () => FakeWebSocket.all.at(-1)!;

  beforeEach(async () => {
    vi.useFakeTimers();
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
    vi.stubGlobal("WebSocket", FakeWebSocket);
    visibility = "visible";
    vi.spyOn(document, "visibilityState", "get").mockImplementation(() => visibility);
    FakeWebSocket.all = [];
    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);
    await act(async () => root.render(<Harness />));
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  async function synchronize(state: Incoming = snapshot) {
    await act(async () => {
      latest().open();
      latest().receive(state);
    });
  }

  async function resume(event = "visibilitychange") {
    await act(async () => (event === "visibilitychange" ? document : window).dispatchEvent(new Event(event)));
  }

  it("retains converted history when presentation and attachment state change", async () => {
    await synchronize();
    await act(async () => {
      latest().receive({ type: "automation_turn_started", text: "earlier request", turn_id: "earlier" });
      latest().receive({ type: "assistant_message", content: "earlier answer", turn_id: "earlier", timestamp_utc: "2026-12-14T10:00:00Z", model_call_index: 1 });
    });
    const messages = runtime.assistantRuntime.thread.getState().messages;
    expect(messages).toHaveLength(2);
    await act(async () => runtime.addPendingFiles([new File(["content"], "note.txt")]));
    await act(async () => root.render(<Harness selected={false} />));
    const next = runtime.assistantRuntime.thread.getState().messages;
    expect(next[0]).toBe(messages[0]);
    expect(next[1]).toBe(messages[1]);
  });

  it("submits through the stable adapter with the latest attachments, workspace and connection", async () => {
    await synchronize();
    const attachment = { type: "file", path: ".nosis/attachments/note.txt", filename: "note.txt", mime_type: "text/plain", size_bytes: 7 };
    const fetchMock = vi.fn().mockResolvedValue({ ok: true, json: async () => ({ attachments: [attachment] }) });
    vi.stubGlobal("fetch", fetchMock);
    const file = new File(["content"], "note.txt");
    await act(async () => {
      runtime.addPendingFiles([file]);
      latest().receive({ type: "workspace_changed", workspace: "/next-workspace" });
    });
    await act(async () => latest().fail());
    await act(async () => runtime.assistantRuntime.thread.append("attached request"));
    expect(fetchMock).toHaveBeenCalledWith("/api/attachments?session_id=connection", expect.objectContaining({ method: "POST" }));
    expect((fetchMock.mock.calls[0][1].body as FormData).get("files")).toMatchObject({ name: "note.txt", size: 7 });
    expect(FakeWebSocket.all).toHaveLength(2);
    await synchronize();
    expect(latest().sent[0]).toMatchObject({ type: "open_session", workspace: "/next-workspace" });
    const turn = latest().sent.find((message) => message.type === "user_turn") as Extract<Outgoing, { type: "user_turn" }>;
    expect(turn).toMatchObject({ text: "attached request", attachments: [attachment] });
    await act(async () => latest().receive({ type: "user_turn_received", turn_id: turn.turn_id }));
    expect(runtime.pendingFiles).toEqual([]);
  });

  it("keeps Session jobs and their approval across turn completion and a new submission", async () => {
    const job = { job_id: "job-first", kind: "subagent", status: "running" as const, details: {} };
    const approval = {
      type: "approval_request" as const, turn_id: "first", job_id: job.job_id,
      session_id: session.session_id, request_id: "job-first:1", command: "background command",
    };
    await synchronize({ ...snapshot, jobs: [job], approval });
    await act(async () => latest().receive({ type: "turn_completed", turn_id: "first", usage: null }));
    expect(runtime.running).toBe(false);
    expect(runtime.jobs).toEqual([job]);
    expect(runtime.approval?.requestId).toBe(approval.request_id);
    await act(async () => latest().receive({ ...snapshot, jobs: [job], event_sequence: 13 }));
    let delivery!: Promise<void>;
    await act(async () => { delivery = runtime.submitMessage("next request"); });
    expect(runtime.jobs).toEqual([job]);
    const turn = latest().sent.find((message) => message.type === "user_turn")!;
    await act(async () => {
      latest().receive({ type: "user_turn_received", turn_id: (turn as Extract<Outgoing, { type: "user_turn" }>).turn_id });
      await delivery;
    });
  });

  it("reconnects while a Session job runs without an active turn", async () => {
    await synchronize({ ...snapshot, jobs: [{ job_id: "job", kind: "shell", status: "running", details: {} }] });
    await act(async () => latest().fail());
    expect(runtime.reconnecting).toBe(true);
    await act(async () => vi.advanceTimersByTime(1000));
    expect(FakeWebSocket.all).toHaveLength(2);
    await synchronize({ ...snapshot, jobs: [], event_sequence: 13 });
    expect(runtime.jobs).toEqual([]);
    expect(runtime.reconnecting).toBe(false);
  });

  it("keeps a background question when another turn ends", async () => {
    const question = {
      type: "user_question" as const, turn_id: "first", job_id: "job-first", request_id: "job-first:1",
      question: { id: "q1", multiple: false, question: "Continue?", options: [{ id: "yes", label: "Yes" }], allow_free_text: true }, progress: { current: 1, total: 1 },
    };
    await synchronize({ ...snapshot, question });
    await act(async () => latest().receive({ type: "turn_completed", turn_id: "second", usage: null }));
    expect(runtime.question?.request_id).toBe(question.request_id);
  });

  it("cancels a background batch and waits for the authoritative snapshot", async () => {
    const question = {
      type: "user_question" as const, turn_id: "old", job_id: "job", request_id: "job:1",
      question: { id: "q1", question: "Continue?", multiple: false, allow_free_text: true, options: [{ id: "yes", label: "Yes" }] }, progress: { current: 1, total: 1 },
    };
    await synchronize({ ...snapshot, question });
    await act(async () => runtime.cancelQuestion());
    expect(latest().sent.at(-1)).toEqual({ type: "user_question_cancel", request_id: question.request_id });
    expect(runtime.question?.request_id).toBe(question.request_id);
    await act(async () => latest().receive({ ...snapshot, event_sequence: 13 }));
    expect(runtime.question).toBeNull();
  });

  it("advances background questions from snapshots and submits the whole answer set", async () => {
    const first = {
      type: "user_question" as const, turn_id: "first", job_id: "job-first", request_id: "job-first:1",
      question: { id: "q1", multiple: false, question: "First?", options: [{ id: "yes", label: "Yes" }], allow_free_text: true }, progress: { current: 1, total: 1 },
    };
    const second = { ...first, job_id: "job-second", request_id: "job-second:2", question: { ...first.question, question: "Second?" }, progress: { current: 1, total: 1 } };
    const jobs = [first, second].map((question) => ({
      job_id: question.job_id, kind: "ask_user", status: "running" as const, details: { question: question.question.question },
    }));
    await synchronize({ ...snapshot, question: first, jobs });
    await act(async () => latest().receive({ ...snapshot, question: first, jobs, event_sequence: 13 }));
    await act(async () => runtime.answerQuestion({ question_id: "q1", text: "first answer" }));
    expect(latest().sent.at(-1)).toEqual({ type: "user_question_response", request_id: first.request_id, answer: { question_id: "q1", text: "first answer" } });
    await act(async () => latest().receive({ ...snapshot, question: second, jobs: jobs.slice(1), event_sequence: 14 }));
    expect(runtime.question?.question.question).toBe("Second?");
    await act(async () => latest().receive({ ...snapshot, event_sequence: 15 }));
    expect(runtime.question).toBeNull();
    expect(runtime.jobs).toEqual([]);
  });

  it("silently drops an expired idle connection and reconnects on the next message", async () => {
    await synchronize();
    await act(async () => latest().fail());
    expect(runtime.alerts).toEqual([]);
    await act(async () => vi.advanceTimersByTime(5000));
    expect(FakeWebSocket.all).toHaveLength(1);

    let delivery!: Promise<void>;
    await act(async () => { delivery = runtime.submitMessage("continue"); });
    await synchronize();
    const turn = latest().sent.find((message) => message.type === "user_turn")!;
    expect(turn).toMatchObject({ text: "continue" });
    await act(async () => {
      latest().receive({ type: "user_turn_received", turn_id: (turn as Extract<Outgoing, { type: "user_turn" }>).turn_id });
      await delivery;
    });
    expect(runtime.alerts).toEqual([]);
  });

  it("reports a failed connection attempt and clears it even when the recovered runtime failed", async () => {
    await act(async () => latest().fail());
    expect(runtime.alerts).toEqual([expect.objectContaining({ id: "connection", text: expect.stringContaining("无法建立 Nosis 会话连接") })]);
    await resume();
    await synchronize({ ...snapshot, phase: "failed" });
    expect(runtime.alerts).toEqual([]);
  });

  it("does not treat a historical snapshot as a successful connection", async () => {
    await synchronize({ ...snapshot, replayed: true });
    await act(async () => latest().fail());
    expect(runtime.alerts).toEqual([expect.objectContaining({ id: "connection" })]);
  });

  it.each(["visibilitychange", "pageshow", "online"])("reattaches a disconnected session on %s with its cursor and identity", async (event) => {
    await synchronize();
    const original = latest();
    await act(async () => original.fail());
    await resume(event);
    expect(FakeWebSocket.all).toHaveLength(2);
    await synchronize();
    expect(latest().sent).toEqual([{
      ...original.sent[0], attach_only: true, after_event: 12,
    }]);
    expect(runtime.attaching).toBe(false);
  });

  it("replaces a half-open connection once when several resume events arrive together", async () => {
    await synchronize();
    const original = latest();
    await act(async () => {
      document.dispatchEvent(new Event("visibilitychange"));
      window.dispatchEvent(new Event("pageshow"));
      window.dispatchEvent(new Event("online"));
    });
    expect(original.readyState).toBe(FakeWebSocket.CLOSED);
    expect(FakeWebSocket.all).toHaveLength(2);
    await act(async () => latest().open());
    await resume();
    expect(FakeWebSocket.all).toHaveLength(2);
    expect(runtime.attaching).toBe(true);
    await act(async () => latest().receive(snapshot));
    expect(runtime.attaching).toBe(false);
    expect(runtime.alerts).toEqual([]);
  });

  it("waits until the page is visible before restoring its connection", async () => {
    await synchronize();
    await act(async () => latest().fail());
    visibility = "hidden";
    await resume();
    await resume("online");
    expect(FakeWebSocket.all).toHaveLength(1);
    visibility = "visible";
    await resume();
    expect(FakeWebSocket.all).toHaveLength(2);
  });

  it("does not reconnect an unselected idle session", async () => {
    await synchronize();
    await act(async () => root.render(<Harness selected={false} />));
    await resume();
    expect(FakeWebSocket.all).toHaveLength(1);
  });

  it("does not take control back from another page", async () => {
    await synchronize();
    await act(async () => latest().receive({ type: "attachment_replaced", phase: "running" }));
    await resume();
    await resume("online");
    expect(FakeWebSocket.all).toHaveLength(1);
    expect(runtime.attachmentReplaced).toBe(true);
  });

  it("reattaches a running turn and ignores late callbacks from the old connection", async () => {
    const running: Incoming = { ...snapshot, phase: "running", turn_id: "active" };
    await synchronize(running);
    const original = latest();
    await resume();
    await act(async () => {
      original.fail();
      original.receive(snapshot);
    });
    await synchronize(running);
    expect(runtime.running).toBe(true);
    expect(runtime.alerts).toEqual([]);
    expect(latest().sent).toEqual([expect.objectContaining({ type: "open_session", attach_only: true })]);
  });

  it("keeps retrying a running connection and cancels the old timer when the page resumes", async () => {
    await synchronize({ ...snapshot, phase: "running", turn_id: "active" });
    await act(async () => latest().fail());
    expect(runtime.reconnecting).toBe(true);
    await act(async () => vi.advanceTimersByTime(1000));
    expect(FakeWebSocket.all).toHaveLength(2);
    await act(async () => latest().fail());
    await resume();
    await synchronize({ ...snapshot, phase: "running", turn_id: "active" });
    await act(async () => vi.advanceTimersByTime(1000));
    expect(FakeWebSocket.all).toHaveLength(3);
    expect(runtime.reconnecting).toBe(false);
  });

  it("preserves an unconfirmed message through page resume", async () => {
    await synchronize();
    const original = latest();
    let delivery!: Promise<void>;
    await act(async () => { delivery = runtime.submitMessage("keep my message"); });
    await resume();
    expect(FakeWebSocket.all).toHaveLength(1);
    const turn = original.sent.at(-1) as Extract<Outgoing, { type: "user_turn" }>;
    await act(async () => {
      original.receive({ type: "user_turn_received", turn_id: turn.turn_id });
      await delivery;
    });
    expect(runtime.messages.filter((message) => message.role === "user")).toHaveLength(1);
  });

  it("preserves a pending configuration change through page resume", async () => {
    await synchronize();
    await act(async () => runtime.changePermissionPreset("ask_for_approval"));
    await resume();
    expect(FakeWebSocket.all).toHaveLength(1);
    expect(runtime.permissionSaving).toBe(true);
    expect(latest().sent.at(-1)).toEqual({ type: "permission_set", preset: "ask_for_approval" });
  });

  it("removes resume handlers and reconnect timers on unmount", async () => {
    await synchronize({ ...snapshot, phase: "running", turn_id: "active" });
    await act(async () => latest().fail());
    await act(async () => root.render(null));
    await resume();
    await resume("online");
    await resume("pageshow");
    await act(async () => vi.advanceTimersByTime(1000));
    expect(FakeWebSocket.all).toHaveLength(1);
  });
});
