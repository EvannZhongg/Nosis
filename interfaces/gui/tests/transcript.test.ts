import { describe, expect, it } from "vitest";
import type { Incoming } from "@nosis/protocol/internal";
import { applyMessage, isTurnActivity, toMessages, turnProcessPartIndexes, type TranscriptItem } from "../src/transcript";

const TOOL_CALL = { id: "call-1", name: "shell", arguments: { command: "ls" } };

it("keeps automation input distinct in live messages and checkpoints", () => {
  const { items } = applyMessage([], { type: "automation_turn_started", turn_id: "auto", text: "work" });
  expect(items).toEqual([{ role: "user", origin: "automation", content: "work" }]);
  const messages = toMessages([...items, { role: "user", content: "follow up" }]);
  expect(messages[0].metadata?.custom?.automation).toBe(true);
  expect(messages[1].metadata?.custom?.automation).toBeUndefined();
});

describe("process folding", () => {
  it("maps merged assistant source items to one rendered message without mapping hidden feedback", () => {
    const messages = toMessages([
      { role: "user", content: "prompt" },
      { role: "assistant", content: "first answer" },
      { role: "tool", tool_call_id: "call-1", content: "{}" },
      { role: "user", origin: "hook_feedback", content: "hidden" },
      { role: "assistant", content: "second answer" },
      { role: "user", content: "next prompt" },
    ]);
    expect(messages.map((message) => [message.id, message.metadata?.custom?.itemIndexes]))
      .toEqual([["0", [0]], ["1", [1, 4]], ["5", [5]]]);
  });
  it("preserves the file approval kind and tool identity", () => {
    const approval = {
      type: "approval_request" as const, turn_id: "t1", request_id: "t1:1",
      command: "*** Update File: notes.txt", kind: "file" as const, tool_name: "apply_patch",
    };
    const direct = applyMessage([], approval);
    expect(direct.approval).toMatchObject({ kind: "file", toolName: "apply_patch" });
  });

  it("keeps hook feedback out of human message bubbles", () => {
    const items: TranscriptItem[] = [
      { role: "user", content: "work" },
      { role: "assistant", content: "candidate" },
      { role: "user", origin: "hook_feedback", content: "run checks" },
      { role: "assistant", content: "done" },
    ];
    const messages = toMessages(items);
    expect(messages.map((message) => message.role)).toEqual(["user", "assistant"]);
    expect(JSON.stringify(messages)).not.toContain("run checks");
  });

  it("restores Session totals from a runtime snapshot", () => {
    const applied = applyMessage([], {
      type: "runtime_state", phase: "inactive", turn_id: null,
      model_ref: "test/main", permission_preset: "ask_for_approval", context_window: null,
      jobs: [], approval: null, question: null, plan: null,
      cache_usage: { input_tokens: 1000, cache_read_tokens: 170 },
    });
    expect(applied.cacheUsage).toEqual({ input_tokens: 1000, cache_read_tokens: 170 });
  });

  it("uses authoritative Session totals without counting replayed events twice", () => {
    const items: TranscriptItem[] = [{ role: "user", content: "work" }];
    for (const [index, cached] of [995, 0, null].entries()) {
      const message: Incoming = {
        type: "model_completed", response_error: null, turn_id: "t1", model_call_index: index + 1,
        cache_usage: { input_tokens: index === 0 ? 1000 : 2000, cache_read_tokens: 995 },
        usage: cached === null ? null : {
          input_tokens: 1000, output_tokens: 20, total_tokens: 1020,
          cache_read_tokens: cached, cache_write_tokens: null,
        },
      };
      const applied = applyMessage(items, message);
      expect(applied.cacheUsage).toEqual(message.cache_usage);
      expect(applyMessage(items, message).cacheUsage).toEqual(applied.cacheUsage);
      expect(applied.items).toBe(items);
      expect(applied.finished).toBeUndefined();
      expect(applied.approval).toBeUndefined();
      expect(applied.question).toBeUndefined();
      expect(isTurnActivity(message)).toBe(true);
    }
  });

  it("preserves Session cache totals across turns and configuration changes", () => {
    const usage = {
      input_tokens: 100, output_tokens: 20, total_tokens: 120,
      cache_read_tokens: 80, cache_write_tokens: null,
    };
    expect(applyMessage([], {
      type: "turn_completed", turn_id: "t1", usage,
    }).cacheUsage).toBeUndefined();
    expect(applyMessage([], {
      type: "turn_completed", turn_id: "t2", usage: null,
    }).cacheUsage).toBeUndefined();
    expect(applyMessage([], {
      type: "user_turn_received", turn_id: "t3",
    }).cacheUsage).toBeUndefined();
    expect(applyMessage([], {
      type: "assistant_delta", turn_id: "t3", text: "working", model_call_index: 1,
    }).cacheUsage).toBeUndefined();
    expect(applyMessage([], {
      type: "model_changed", model_ref: "next", model: "next/model",
    }).cacheUsage).toBeUndefined();
    expect(applyMessage([], {
      type: "workspace_changed", workspace: "/next",
    }).cacheUsage).toBeUndefined();
  });

  it("uses compression totals without changing the transcript or ending the turn", () => {
    const items: TranscriptItem[] = [{ role: "user", content: "work" }];
    const message: Incoming = {
      type: "compression_completed", turn_id: "t1",
      cache_usage: { input_tokens: 2000, cache_read_tokens: 1600 },
    };
    const applied = applyMessage(items, message);
    expect(applied.cacheUsage).toEqual(message.cache_usage);
    expect(applyMessage(items, { ...message, replayed: true }).cacheUsage).toEqual(applied.cacheUsage);
    expect(applied.items).toBe(items);
    expect(applied.finished).toBeUndefined();
    expect(applied.approval).toBeUndefined();
    expect(applied.question).toBeUndefined();
    expect(isTurnActivity(message)).toBe(true);
  });

  it.each([
    { types: [], expected: [] },
    { types: ["text", "text"], expected: [] },
    { types: ["reasoning", "tool-call"], expected: [0, 1] },
    { types: ["reasoning", "text", "tool-call", "text", "reasoning", "text"], expected: [0, 2, 4] },
    { types: ["text", "image", "file", "tool-call"], expected: [3] },
  ])("only folds execution parts in $types", ({ types, expected }) => {
    expect(turnProcessPartIndexes(types.map((type) => ({ type })))).toEqual(expected);
  });

  it.each(["turn_completed", "turn_cancelled", "turn_failed"] as const)(
    "keeps an earlier answer visible through job continuation, %s and checkpoint replay",
    (type) => {
      const firstAnswer: Incoming[] = [
        { type: "reasoning_delta", turn_id: "t1", text: "initial reasoning", model_call_index: 1 },
        { type: "assistant_delta", turn_id: "t1", text: "first answer", model_call_index: 1 },
        { type: "assistant_message", turn_id: "t1", content: "first answer", timestamp_utc: "2026-10-16T12:38:48Z", model_call_index: 1 },
      ];
      const continuation: Incoming[] = [
        { type: "job_status", turn_id: "t1", job_id: "job-1", kind: "subagent", status: "completed", details: {} },
        { type: "reasoning_delta", turn_id: "t1", text: "follow-up reasoning", model_call_index: 2 },
        { type: "assistant_message", turn_id: "t1", content: "checking the report", timestamp_utc: "2026-10-16T12:48:25Z", model_call_index: 2 },
        { type: "tool_batch_started", turn_id: "t1", model_call_index: 2, tool_calls: [TOOL_CALL] },
        { type: "tool_result", turn_id: "t1", tool_call_id: TOOL_CALL.id, name: TOOL_CALL.name, ok: true, error: null, tool_index: 1, tool_count: 1 },
        { type: "reasoning_delta", turn_id: "t1", text: "final reasoning", model_call_index: 3 },
        { type: "assistant_delta", turn_id: "t1", text: "second answer", model_call_index: 3 },
        { type: "assistant_message", turn_id: "t1", content: "second answer", timestamp_utc: "2026-10-16T12:49:21Z", model_call_index: 3 },
      ];
      const visibleText = (items: TranscriptItem[]) => toMessages(items).flatMap((message) => {
        const parts = message.content as { type: string; text?: string }[];
        const folded = new Set(turnProcessPartIndexes(parts));
        return parts.filter((part, index) => part.type === "text" && !folded.has(index)).map((part) => part.text);
      });
      let items = fold(firstAnswer).items;
      expect(visibleText(items)).toEqual(["first answer"]);
      for (const event of continuation) {
        items = applyMessage(items, event).items;
        expect(visibleText(items)).toContain("first answer");
      }

      const terminal: Incoming = type === "turn_failed"
        ? { type, turn_id: "t1", error: { type: "ProviderError", message: "failed", details: {} } }
        : type === "turn_completed"
          ? { type, turn_id: "t1", usage: null }
          : { type, turn_id: "t1" };
      const stored: TranscriptItem[] = [
        { role: "assistant", content: "first answer", reasoning: "initial reasoning" },
        { role: "user", origin: "job_result", content: "background report" },
        { role: "assistant", content: "checking the report", reasoning: "follow-up reasoning", tool_calls: [TOOL_CALL] },
        { role: "tool", tool_call_id: TOOL_CALL.id, content: JSON.stringify({ ok: true }) },
        { role: "assistant", content: "second answer", reasoning: "final reasoning" },
      ];
      const completed = applyMessage(items, { ...terminal, transcript: { items: stored, event_sequence: 20 } });
      expect(completed.finished).toBe(true);
      expect(visibleText(completed.items)).toEqual(["first answer", "checking the report", "second answer"]);
      expect(visibleText(stored)).toEqual(visibleText(items));
    },
  );
});

it("keeps invalid arguments as raw text with the matching tool failure", () => {
  const raw = '{"goal" "fix this"}';
  const error = { type: "invalid_tool_arguments", message: "Expected ':' delimiter" };
  const call = { id: "invalid", name: "update_plan", arguments: raw, argument_error: error };
  const started = applyMessage([], {
    type: "tool_batch_started", turn_id: "t", model_call_index: 1, tool_calls: [call],
  });
  const failed = applyMessage(started.items, {
    type: "tool_result", turn_id: "t", tool_call_id: call.id, name: call.name,
    ok: false, error, tool_index: 1, tool_count: 1,
  });
  const parts = toMessages(failed.items)[0].content as any[];
  expect(parts[0]).toMatchObject({
    type: "tool-call", toolCallId: call.id, argsText: raw,
    result: { ok: false, error }, isError: true,
  });
  expect(parts[0].args).toBeUndefined();
  expect(failed.finished).toBeUndefined();
});

it("shows session occupancy as actionable feedback without changing the transcript", () => {
  const items: TranscriptItem[] = [{ role: "user", content: "stored history" }];
  const applied = applyMessage(items, {
    type: "session_open_failed", session_id: "occupied",
    error: { type: "SessionInUseError", message: "occupied" },
  });
  expect(applied.items).toBe(items);
  expect(applied.feedback).toMatchObject({ kind: "alert", level: "warning", id: "session-open" });
  expect(applied.feedback?.text).toContain("选择其他会话");
  expect(applied.finished).toBeUndefined();
});

it("shows workspace opening errors without reporting session occupancy", () => {
  const items: TranscriptItem[] = [{ role: "user", content: "stored history" }];
  const applied = applyMessage(items, {
    type: "session_open_failed", session_id: null,
    error: { type: "ValueError", message: "workspace must be an existing directory" },
  });
  expect(applied.items).toBe(items);
  expect(applied.feedback?.text).toBe("workspace must be an existing directory");
});

describe("isTurnActivity", () => {
  it.each([
    { type: "assistant_delta", turn_id: "t1", text: "hi", model_call_index: 1 },
    { type: "reasoning_delta", turn_id: "t1", text: "thinking", model_call_index: 1 },
    { type: "tool_batch_started", turn_id: "t1", model_call_index: 1, tool_calls: [] },
    { type: "tool_media", turn_id: "t1", attachments: [], present_to_user: false },
    { type: "assistant_message", turn_id: "t1", content: "hi", timestamp_utc: "2026-09-16T00:00:00Z", model_call_index: 1 },
  ] satisfies Incoming[])("recognizes $type", (message) => {
    expect(isTurnActivity(message)).toBe(true);
  });

  it("ignores lifecycle messages", () => {
    expect(isTurnActivity({
      type: "turn_completed",
      turn_id: "t1",
      usage: null,
    })).toBe(false);
  });

  it("does not treat an earlier job notification as current turn activity", () => {
    expect(isTurnActivity({ type: "job_status", turn_id: "earlier", job_id: "job", kind: "shell", status: "completed", details: {} })).toBe(false);
  });

  it("keeps background job status out of global feedback", () => {
    const result = applyMessage([], {
      type: "job_status",
      turn_id: "t1",
      job_id: "job-1",
      kind: "subagent",
      status: "completed",
      details: { role: "researcher", task: "inspect" },
    });
    expect(result.feedback).toBeUndefined();
  });
});

/** Folds a sequence of bridge messages, as the socket callback does. */
function fold(messages: Incoming[], initial: TranscriptItem[] = []) {
  return messages.reduce(
    (state, message) => {
      const applied = applyMessage(state.items, message);
      return {
        items: applied.items,
        feedback: applied.feedback ?? state.feedback,
        approval:
          applied.approval !== undefined ? applied.approval : state.approval,
        question:
          applied.question !== undefined ? applied.question : state.question,
        finished: applied.finished ?? state.finished,
      };
    },
    {
      items: initial,
      feedback: undefined,
      approval: null,
      question: null,
      finished: false,
    } as ReturnType<typeof applyMessage> & { approval: unknown },
  );
}

describe("applyMessage", () => {
  it("replaces the transcript with a checkpoint and then appends newer events", () => {
    const checkpoint: TranscriptItem[] = [
      { role: "user", content: "first" },
      { role: "assistant", content: "done" },
      { role: "user", content: "second" },
    ];
    const result = fold([
      {
        type: "context_window", turn_id: "t2", input_tokens: 10, system_prompt_tokens: 4,
        max_input_tokens: 100, max_context_tokens: 120, output_reserve_tokens: 20,
        compression_threshold: 80, compression_count: 0, compression_summary: null, event_sequence: 15,
        transcript: { items: checkpoint, event_sequence: 15 },
      },
      { type: "assistant_delta", turn_id: "t2", text: "new answer", model_call_index: 1, event_sequence: 16 },
    ], [{ role: "assistant", content: "stale stream" }]);
    expect(result.items.map((item) => item.content)).toEqual(["first", "done", "second", "new answer"]);
  });

  it("keeps completion feedback while replacing transcript from a checkpoint", () => {
    const result = applyMessage([], {
      type: "turn_completed", turn_id: "t1", usage: null,
      transcript: { items: [{ role: "assistant", content: "persisted" }], event_sequence: 20 },
    });
    expect(result.finished).toBe(true);
    expect(result.items).toEqual([{ role: "assistant", content: "persisted" }]);
  });

  it("keeps update_plan in the ordinary tool transcript", () => {
    const messages = toMessages([
      {
        role: "assistant",
        content: null,
        tool_calls: [{ id: "plan-call", name: "update_plan", arguments: { goal: "Ship", steps: [] } }],
      },
      {
        role: "tool",
        tool_call_id: "plan-call",
        content: JSON.stringify({ ok: true, output: { revision: 1 } }),
      },
    ]);

    expect(messages[0]?.content).toMatchObject([
      { type: "tool-call", toolCallId: "plan-call", toolName: "update_plan" },
    ]);
  });

  it("keeps live update_plan calls and results in the transcript", () => {
    const { items } = fold([
      {
        type: "tool_batch_started",
        turn_id: "t1",
        model_call_index: 1,
        tool_calls: [
          { id: "plan-call", name: "update_plan", arguments: { goal: "Ship", steps: [] } },
        ],
      },
      {
        type: "tool_result",
        turn_id: "t1",
        tool_call_id: "plan-call",
        name: "update_plan",
        ok: true,
        error: null,
        tool_index: 1,
        tool_count: 1,
      },
    ]);

    expect(items).toEqual([
      {
        role: "assistant",
        content: null,
        tool_calls: [
          { id: "plan-call", name: "update_plan", arguments: { goal: "Ship", steps: [] } },
        ],
      },
      {
        role: "tool",
        tool_call_id: "plan-call",
        content: JSON.stringify({ ok: true }),
      },
    ]);
  });

  it("reports permission state from session readiness and later changes", () => {
    const ready = applyMessage([], {
      type: "session_ready", protocol_version: 13,
      session_id: "s1",
      workspace: "/tmp/work",
      model_ref: "test/main",
      model: "test/model",
      resumed: false,
      message_count: 0,
      permission_preset: "ask_for_approval",
    });
    expect(ready.permissionPreset).toBe("ask_for_approval");

    const changed = applyMessage([], {
      type: "permission_changed",
      preset: "full_access",
    });
    expect(changed.permissionPreset).toBe("full_access");

    const workspaceChanged = applyMessage([], {
      type: "permission_changed",
      preset: "workspace_access",
    });
    expect(workspaceChanged.permissionPreset).toBe("workspace_access");
  });

  it("appends steering only when the runtime applies it", () => {
    const applied = applyMessage([], {
      type: "user_steer_applied",
      turn_id: "t1",
      steer_id: "s1",
      text: "check tests first",
      timestamp_utc: "2026-09-16T10:00:00Z",
    });

    expect(applied.items).toEqual([
      {
        role: "user",
        content: "check tests first",
        timestamp_utc: "2026-09-16T10:00:00Z",
      },
    ]);
  });
  it("shows warnings from runtime initialization", () => {
    const { feedback } = applyMessage([], {
      type: "runtime_state", cache_usage: null,
      phase: "running",
      turn_id: "t1",
      model_ref: "test/main",
      permission_preset: "ask_for_approval",
      approval: null,
      question: null,
      jobs: [],
      context_window: {
        input_tokens: 10,
        system_prompt_tokens: 4,
        max_input_tokens: 900,
        max_context_tokens: 1000,
        output_reserve_tokens: 100,
        compression_threshold: 720,
        compression_count: 0,
        compression_summary: null,
      },
      runtime_warnings: ["Skipping invalid skill."],
      plan: null,
    });

    expect(feedback).toEqual({
      kind: "alert",
      id: "runtime-warnings",
      level: "warning",
      text: "Skipping invalid skill.",
    });
  });

  it("only persists MCP failures as alerts", () => {
    expect(applyMessage([], {
      type: "mcp_server_status",
      server: "search",
      status: "ready",
      tool_count: 2,
    }).feedback).toBeUndefined();

    expect(applyMessage([], {
      type: "mcp_server_status",
      server: "search",
      status: "unavailable",
      error: "connection refused",
    }).feedback).toEqual({
      kind: "alert",
      id: "mcp:search",
      level: "error",
      text: "MCP search 不可用：connection refused",
    });
  });

  it("streams deltas into a single assistant item", () => {
    const { items } = fold([
      { type: "assistant_delta", turn_id: "t1", text: "he", model_call_index: 1 },
      { type: "assistant_delta", turn_id: "t1", text: "llo", model_call_index: 1 },
    ]);

    expect(items).toEqual([
      { role: "assistant", content: "hello", streaming: true },
    ]);
  });

  it("reports context window state separately from feedback", () => {
    const applied = applyMessage([], {
      type: "context_window",
      turn_id: "t1",
      input_tokens: 120,
      system_prompt_tokens: 40,
      max_input_tokens: 900,
      max_context_tokens: 1000,
      output_reserve_tokens: 100,
      compression_threshold: 720,
      compression_count: 2,
      compression_summary: "Archived context",
    });

    expect(applied.contextWindow?.compression_count).toBe(2);
    expect(applied.contextWindow?.system_prompt_tokens).toBe(40);
    expect(applied.feedback).toBeUndefined();
  });

  it("settles the streamed item with its runtime timestamp", () => {
    const { items } = fold([
      { type: "assistant_delta", turn_id: "t1", text: "hi", model_call_index: 1 },
      {
        type: "assistant_message",
        turn_id: "t1",
        content: "hi there",
        timestamp_utc: "2026-09-09T00:00:00.000000Z",
        model_call_index: 1,
      },
    ]);

    expect(items).toEqual([
      {
        role: "assistant",
        content: "hi there",
        timestamp_utc: "2026-09-09T00:00:00.000000Z",
        streaming: false,
      },
    ]);
  });

  it("records a tool batch and its outcome", () => {
    const { items } = fold([
      {
        type: "tool_batch_started",
        turn_id: "t1",
        model_call_index: 1,
        tool_calls: [TOOL_CALL],
      },
      {
        type: "tool_result",
        turn_id: "t1",
        tool_call_id: "call-1",
        name: "shell",
        ok: true,
        error: null,
        tool_index: 1,
        tool_count: 1,
      },
    ]);

    expect(items[0]).toEqual({
      role: "assistant",
      content: null,
      tool_calls: [TOOL_CALL],
    });
    // The protocol carries no output, only the status.
    expect(JSON.parse(items[1].content as string)).toEqual({ ok: true });
  });

  it("keeps tool observations out of the assistant reply", () => {
    const { items } = fold([
      {
        type: "tool_batch_started",
        turn_id: "t1",
        model_call_index: 1,
        tool_calls: [{ id: "image-call", name: "generate_image", arguments: { prompt: "draw" } }],
      },
      {
        type: "tool_result",
        turn_id: "t1",
        tool_call_id: "image-call",
        name: "generate_image",
        ok: true,
        error: null,
        tool_index: 1,
        tool_count: 1,
      },
      {
        type: "tool_media",
        turn_id: "t1",
        present_to_user: false,
        attachments: [{
          type: "image",
          path: ".nosis/attachments/generated.png",
          filename: "generated.png",
          mime_type: "image/png",
          size_bytes: 123,
        }],
      },
    ]);

    const messages = toMessages(items, "session-1");
    expect(messages).toHaveLength(1);
    expect(messages[0].role).toBe("assistant");
    expect(messages[0].content).toEqual([
      expect.objectContaining({ type: "tool-call", toolCallId: "image-call" }),
    ]);
  });

  it("collects deliveries after the final text and keeps each reply's files separate", () => {
    const image = { type: "image" as const, path: ".nosis/attachments/delivery.png", filename: "delivery.png", mime_type: "image/png", size_bytes: 32 };
    const messages = toMessages([
      { role: "user", content: "first prompt" },
      { role: "assistant", content: "working" },
      { role: "user", origin: "tool_delivery", content: [{ type: "text", text: "" }, image] },
      { role: "assistant", content: "final answer" },
      { role: "user", content: "second prompt" },
      { role: "assistant", content: "second answer" },
      { role: "user", origin: "tool_delivery", content: [image] },
      { role: "assistant", content: "continuation" },
    ], "session-1");
    for (const [index, texts] of [[1, ["working", "final answer"]], [3, ["second answer", "continuation"]]] as const) {
      expect(messages[index].content).toEqual([
        ...texts.map((text) => ({ type: "text", text })),
        { type: "data", name: "workspace-image", data: { path: image.path, filename: image.filename, sessionId: "session-1" } },
      ]);
    }
  });

  it("renders a delivered file with the assistant and preserves its session download URL", () => {
    const { items } = fold([
      { type: "assistant_message", turn_id: "t1", model_call_index: 1, content: "报告已生成", timestamp_utc: "2026-10-31T00:00:00Z" },
      { type: "tool_media", turn_id: "t1", present_to_user: true, attachments: [{
        type: "file", path: ".nosis/attachments/report.pdf", filename: "report.pdf", mime_type: "application/pdf", size_bytes: 32,
      }] },
    ]);
    expect(items.at(-1)?.origin).toBe("tool_delivery");
    const messages = toMessages(items, "session-1");
    expect(messages).toHaveLength(1);
    expect(messages[0].role).toBe("assistant");
    expect(messages[0].content).toContainEqual({
      type: "file", data: "/api/attachments/report.pdf?session_id=session-1&download_name=report.pdf",
      filename: "report.pdf", mimeType: "application/pdf", sourceType: "url",
    });
  });

  it("applies a later tool result before earlier calls finish", () => {
    const calls = [
      { id: "call-a", name: "subagent", arguments: { task: "A" } },
      { id: "call-b", name: "subagent", arguments: { task: "B" } },
      { id: "call-c", name: "subagent", arguments: { task: "C" } },
    ];
    const { items } = fold([
      {
        type: "tool_batch_started",
        turn_id: "t1",
        model_call_index: 1,
        tool_calls: calls,
      },
      {
        type: "tool_result",
        turn_id: "t1",
        tool_call_id: "call-b",
        name: "subagent",
        ok: true,
        error: null,
        tool_index: 2,
        tool_count: 3,
      },
    ]);

    const toolParts = (toMessages(items)[0].content as any[]).filter(
      (part) => part.type === "tool-call",
    );
    expect(toolParts.map((part) => part.toolCallId)).toEqual([
      "call-a",
      "call-b",
      "call-c",
    ]);
    expect(toolParts.map((part) => part.result)).toEqual([
      undefined,
      { ok: true },
      undefined,
    ]);
  });

  it("keeps the error from a failed tool", () => {
    const { items } = fold([
      {
        type: "tool_result",
        turn_id: "t1",
        tool_call_id: "call-1",
        name: "shell",
        ok: false,
        error: { type: "PermissionError", message: "denied" },
        tool_index: 1,
        tool_count: 1,
      },
    ]);

    expect(JSON.parse(items[0].content as string)).toEqual({
      ok: false,
      error: { type: "PermissionError", message: "denied" },
    });
  });

  it("leaves approval cleanup to the runtime snapshot at turn completion", () => {
    const requested = fold([
      {
        type: "approval_request",
        turn_id: "t1",
        request_id: "t1:1",
        command: "rm -rf build",
      },
    ]);
    expect(requested.approval).toEqual({
      requestId: "t1:1",
      command: "rm -rf build",
    });
    expect(requested.question).toBeNull();

    const completed = applyMessage(requested.items, {
      type: "turn_completed",
      turn_id: "t1",
      usage: null,
    });
    expect(completed.approval).toBeUndefined();
    expect(completed.finished).toBe(true);
  });

  it("leaves question cleanup to the runtime snapshot at turn completion", () => {
    const question = {
      type: "user_question" as const,
      turn_id: "t1",
      request_id: "t1:1",
      question: { id: "q1", multiple: false, question: "Which cache?",
      options: [{ id: "sqlite", label: "SQLite", recommended: true }],
      allow_free_text: true }, progress: { current: 1, total: 1 },
    };
    const requested = applyMessage([], question);
    expect(requested.question).toEqual(question);
    expect(requested.approval).toBeNull();

    const completed = applyMessage([], {
      type: "turn_completed",
      turn_id: "t1",
      usage: null,
    });
    expect(completed.question).toBeUndefined();
  });

  it("accumulates reasoning deltas and keeps them before the answer", () => {
    const { items } = fold([
      { type: "reasoning_delta", turn_id: "t1", text: "weighing ", model_call_index: 1 },
      { type: "reasoning_delta", turn_id: "t1", text: "the options", model_call_index: 1 },
      { type: "assistant_delta", turn_id: "t1", text: "Pushing", model_call_index: 1 },
      {
        type: "assistant_message",
        turn_id: "t1",
        content: "Pushing now.",
        timestamp_utc: "2026-09-09T00:00:00.000000Z",
        model_call_index: 1,
      },
    ]);

    expect(items).toEqual([
      {
        role: "assistant",
        content: "Pushing now.",
        reasoning: "weighing the options",
        timestamp_utc: "2026-09-09T00:00:00.000000Z",
        streaming: false,
      },
    ]);

    const messages = toMessages(items);
    const parts = messages[0].content as { type: string; text?: string }[];
    expect(parts).toEqual([
      { type: "reasoning", text: "weighing the options" },
      { type: "text", text: "Pushing now." },
    ]);
  });

  it.each([true, false])("separates an invalid response from its retry (reasoning: %s)", (withReasoning) => {
    const failed = fold([
      { type: "reasoning_delta", turn_id: "t1", model_call_index: 1, text: "failed reasoning" },
      { type: "assistant_delta", turn_id: "t1", model_call_index: 1, text: " \n" },
      { type: "model_completed", turn_id: "t1", model_call_index: 1,
        usage: null, cache_usage: null, response_error: "empty_response" },
    ]);
    expect(failed.finished).toBe(false);
    expect(failed.items[0]).toMatchObject({ reasoning: "failed reasoning", streaming: false });
    let items = failed.items;
    if (withReasoning) {
      items = applyMessage(items, {
        type: "reasoning_delta", turn_id: "t1", model_call_index: 2, text: "retry reasoning",
      }).items;
    }
    items = applyMessage(items, {
      type: "model_completed", turn_id: "t1", model_call_index: 2,
      usage: null, cache_usage: null, response_error: null,
    }).items;
    const completed = applyMessage(items, {
      type: "assistant_message", turn_id: "t1", model_call_index: 2,
      content: "done", timestamp_utc: "2026-12-02T00:00:00Z",
    });
    expect(completed.items).toHaveLength(2);
    expect(completed.items[0]).toMatchObject({ content: " \n", reasoning: "failed reasoning" });
    expect(completed.items[1]).toMatchObject({ content: "done" });
    expect(completed.items[1].reasoning).toBe(withReasoning ? "retry reasoning" : undefined);
  });

  it("settles open text and reports a cancelled turn", () => {
    const { items, feedback, finished } = fold([
      { type: "assistant_delta", turn_id: "t1", text: "partial", model_call_index: 1 },
      { type: "turn_cancelled", turn_id: "t1" },
    ]);

    expect(items).toEqual([
      { role: "assistant", content: "partial", streaming: false },
    ]);
    expect(feedback).toEqual({ kind: "toast", level: "info", text: "已取消。" });
    expect(finished).toBe(true);
  });

  it("reports an opening protocol failure as a connection alert", () => {
    const { feedback, finished } = applyMessage([], {
      type: "fatal",
      error: { type: "ProtocolError", message: "请选择已配置的模型。", details: {} },
    });

    expect(feedback).toEqual({
      kind: "alert",
      id: "connection",
      level: "error",
      text: "ProtocolError: 请选择已配置的模型。",
    });
    expect(finished).toBe(true);
  });

  it("reports a failed turn as a persistent alert", () => {
    const { feedback, finished } = fold([
      {
        type: "turn_failed",
        turn_id: "t1",
        error: { type: "ContextWindowExceededError", message: "too long", details: {} },
      },
    ]);

    expect(feedback).toEqual({
      kind: "alert",
      id: "turn-error",
      level: "error",
      text: "ContextWindowExceededError: too long",
    });
    expect(finished).toBe(true);
  });

  it("ignores messages that carry no transcript change", () => {
    const items: TranscriptItem[] = [{ role: "user", content: "hi" }];
    for (const message of [
      {
        type: "session_ready" as const,
        protocol_version: 13 as const,
        session_id: "s1",
        workspace: "/tmp",
        model_ref: "test/main",
        model: "m",
        resumed: false,
        message_count: 0,
        permission_preset: "ask_for_approval" as const,
      },
      {
        type: "tool_call" as const,
        turn_id: "t1",
        tool_call: TOOL_CALL,
        tool_index: 1,
        tool_count: 1,
      },
    ]) {
      expect(applyMessage(items, message).items).toBe(items);
    }
  });
});
