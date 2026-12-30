import type { ThreadMessageLike } from "@assistant-ui/react";
import type { ApprovalKind, CacheUsage, ContextWindow, Incoming, PermissionPreset, UserQuestion } from "@nosis/protocol/internal";
import { attachmentDownloadUrl, type SessionItem } from "./api";
import { PERMISSION_LABELS } from "./permissions";

/** A transcript item, plus the streaming state the live turn needs. */
export type TranscriptItem = SessionItem & { streaming?: boolean };

export type WorkspaceImageData = {
  path: string;
  filename: string;
  sessionId: string | null;
};

export type Feedback =
  | { kind: "toast"; level: "info"; text: string }
  | { kind: "alert"; id: string; level: "warning" | "error"; text: string };

/** What a protocol message changes about the view. */
export type Applied = {
  items: TranscriptItem[];
  feedback?: Feedback;
  contextWindow?: ContextWindow;
  cacheUsage?: CacheUsage | null;
  approval?: {
    requestId: string;
    command: string;
    kind?: ApprovalKind;
    server?: string;
    toolName?: string;
  } | null;
  question?: UserQuestion | null;
  permissionPreset?: PermissionPreset;
  /** Set once the turn ended, so the caller can clean up turn-local state. */
  finished?: boolean;
};

type ToolOutcome = { ok: boolean; error?: { type: string; message: string } };

export const TURN_PROCESS_GROUP = "group-turn-process";

/** Messages that prove the model has started handling the persisted turn. */
export function isTurnActivity(message: Incoming): boolean {
  return message.type === "assistant_delta"
    || message.type === "reasoning_delta"
    || message.type === "tool_batch_started"
    || message.type === "tool_media"
    || message.type === "assistant_message"
    || message.type === "model_completed"
    || message.type === "compression_completed";
}

/**
 * Folds a bridge message into the transcript.
 *
 * Mirrors interfaces/tui/src/state.ts: text arrives as deltas and is
 * settled by the matching assistant_message.
 */
export function applyMessage(
  items: TranscriptItem[],
  message: Incoming,
): Applied {
  if (message.transcript) {
    const { transcript, ...event } = message;
    return { ...applyMessage(items, event), items: transcript.items };
  }
  switch (message.type) {
    case "session_open_failed":
      return {
        items,
        feedback: {
          kind: "alert", id: "session-open", level: "warning",
          text: message.error.type === "SessionInUseError"
            ? "此会话正在其他窗口中使用。请从侧栏选择其他会话，或返回正在使用它的窗口。"
            : message.error.message,
        },
      };

    case "session_ready":
      return {
        items,
        permissionPreset: message.permission_preset,
      };

    case "automation_turn_started":
      return { items: [...items, { role: "user", origin: "automation", content: message.text }] };

    case "runtime_state":
      return {
        items,
        permissionPreset: message.permission_preset,
        contextWindow: message.context_window ?? undefined,
        cacheUsage: message.cache_usage,
        feedback: message.runtime_warnings?.length
          ? {
              kind: "alert",
              id: "runtime-warnings",
              level: "warning",
              text: message.runtime_warnings.join("\n"),
            }
          : undefined,
      };

    case "mcp_server_status":
      return message.status === "unavailable" || message.error
        ? {
            items,
            feedback: {
              kind: "alert",
              id: `mcp:${message.server}`,
              level: "error",
              text: `MCP ${message.server} 不可用${message.error === undefined ? "" : `：${message.error}`}`,
            },
          }
        : { items };

    case "assistant_delta":
      return { items: appendDelta(items, message.text) };
    case "reasoning_delta":
      return { items: appendReasoning(items, message.text) };

    case "assistant_message":
      return { items: settleAssistant(items, message.content, message.timestamp_utc) };

    case "context_window":
      return { items, contextWindow: message };

    case "tool_batch_started": {
      if (message.tool_calls.length === 0) return { items };
      return {
        items: [
          ...items,
          { role: "assistant", content: null, tool_calls: message.tool_calls },
        ],
      };
    }

    case "tool_result":
      return {
        items: [
          ...items,
          {
            role: "tool",
            tool_call_id: message.tool_call_id,
            // The protocol omits tool output; it is filled in from the
            // stored session once the turn completes.
            content: JSON.stringify(
              message.ok
                ? ({ ok: true } satisfies ToolOutcome)
                : ({ ok: false, error: message.error ?? undefined }),
            ),
          },
        ],
      };

    case "tool_media":
      return {
        items: [
          ...items,
          {
            role: "user",
            origin: message.present_to_user ? "tool_delivery" : "tool_media",
            content: message.attachments,
          },
        ],
      };

    case "job_status":
      return { items };

    case "user_steer_applied":
      return {
        items: [
          ...items,
          {
            role: "user",
            content: message.text,
            timestamp_utc: message.timestamp_utc,
          },
        ],
      };

    case "user_steer_received":
      return { items };

    case "user_steer_rejected":
      return {
        items,
        feedback: {
          kind: "toast",
          level: "info",
          text: "本轮已结束或不接受引导，消息未写入上下文。",
        },
      };

    case "approval_request":
      return {
        items,
        question: null,
        approval: {
          requestId: message.request_id,
          command: message.command,
          kind: message.kind,
          server: message.server ?? undefined,
          toolName: message.tool_name ?? undefined,
        },
      };

    case "permission_changed":
      return {
        items,
        permissionPreset: message.preset,
        feedback: {
          kind: "toast",
          level: "info",
          text: `权限模式已切换为${PERMISSION_LABELS[message.preset]}。`,
        },
      };

    case "model_changed":
      return {
        items,
        feedback: {
          kind: "toast",
          level: "info",
          text: `模型已切换为 ${message.model}。`,
        },
      };

    case "workspace_changed":
      return {
        items,
        feedback: {
          kind: "toast",
          level: "info",
          text: `工作区已切换为 ${message.workspace}`,
        },
      };

    case "user_question":
      return { items, approval: null, question: message };

    case "model_completed":
      return {
        items: message.response_error === null ? items : settle(items),
        cacheUsage: message.cache_usage,
      };
    case "compression_completed":
      return { items, cacheUsage: message.cache_usage };

    case "turn_completed":
      return { items, finished: true };

    case "turn_cancelled":
      return {
        items: settle(items),
        finished: true,
        feedback: {
          kind: "toast",
          level: "info",
          text: "已取消。",
        },
      };

    case "turn_failed":
    case "fatal":
      return {
        items: settle(items),
        ...(message.type === "fatal" ? { approval: null, question: null } : {}),
        finished: true,
        feedback: {
          kind: "alert",
          id: message.type === "fatal" ? "connection" : "turn-error",
          level: "error",
          text: `${message.error.type}: ${message.error.message}`,
        },
      };

    // 'tool_call' carries no transcript change: the batch already listed it.
    default:
      return { items };
  }
}

function appendDelta(items: TranscriptItem[], text: string): TranscriptItem[] {
  const last = items[items.length - 1];
  if (last?.role === "assistant" && last.streaming) {
    return [
      ...items.slice(0, -1),
      { ...last, content: (last.content ?? "") + text },
    ];
  }
  return [...items, { role: "assistant", content: text, streaming: true }];
}

function appendReasoning(items: TranscriptItem[], text: string): TranscriptItem[] {
  const last = items[items.length - 1];
  if (last?.role === "assistant" && last.streaming && last.reasoning !== undefined) {
    return [...items.slice(0, -1), { ...last, reasoning: (last.reasoning ?? "") + text }];
  }
  return [...items, { role: "assistant", content: null, reasoning: text, streaming: true }];
}

function settleAssistant(
  items: TranscriptItem[],
  content: string,
  timestamp_utc?: string,
): TranscriptItem[] {
  const last = items[items.length - 1];
  if (last?.role === "assistant" && last.streaming) {
    return [...items.slice(0, -1), { ...last, content, timestamp_utc, streaming: false }];
  }
  return [...items, { role: "assistant", content, timestamp_utc }];
}

/** Closes any open assistant text when a turn ends without settling it. */
function settle(items: TranscriptItem[]): TranscriptItem[] {
  const last = items[items.length - 1];
  if (last?.role !== "assistant" || !last.streaming) return items;
  return [...items.slice(0, -1), { ...last, streaming: false }];
}

/** One rendered part of a message. */
type Part = Exclude<ThreadMessageLike["content"], string>[number];

/** A message whose parts are still being appended, item by item. */
type OpenMessage = {
  id: string;
  role: ThreadMessageLike["role"];
  content: Part[];
  createdAt?: Date;
  metadata: { custom: { itemIndexes: number[]; automation?: boolean } };
};

/** The parts one transcript item contributes, in the order the model emitted them. */
function itemParts(
  item: TranscriptItem,
  results: Map<string, ToolOutcome>,
  sessionId?: string,
): Part[] {
  const parts: Part[] = [];
  // The model reasons before it answers, so reasoning comes first.
  if (item.reasoning) parts.push({ type: "reasoning", text: item.reasoning });
  if (typeof item.content === "string" && item.content) parts.push({ type: "text", text: item.content });
  if (Array.isArray(item.content)) {
    for (const part of item.content) {
      if (part.type === "text") parts.push({ type: "text", text: part.text });
      else if (part.type === "image") parts.push({
        type: "data",
        name: "workspace-image",
        data: {
          path: part.path,
          filename: part.filename,
          sessionId: sessionId ?? null,
        } satisfies WorkspaceImageData,
      });
      else parts.push({
        type: "file",
        data: attachmentDownloadUrl(part.path, part.filename, sessionId),
        filename: part.filename,
        mimeType: part.mime_type,
        sourceType: "url",
      });
    }
  }
  for (const call of item.tool_calls ?? []) {
    parts.push({
      type: "tool-call",
      toolCallId: call.id,
      toolName: call.name,
      args: typeof call.arguments === "string" ? undefined : call.arguments,
      argsText: typeof call.arguments === "string" ? call.arguments : JSON.stringify(call.arguments),
      result: results.get(call.id),
      isError: results.get(call.id)?.ok === false,
    });
  }
  return parts;
}

/** Only reasoning and tool calls belong to the collapsible process. */
export function turnProcessPartIndexes(parts: readonly { type: string }[]): number[] {
  return parts.flatMap((part, index) => (
    part.type === "reasoning" || part.type === "tool-call" ? [index] : []
  ));
}

/**
 * Groups stored items into the messages assistant-ui renders.
 *
 * One turn writes several assistant items — text, tool calls, then more
 * text — and they are a single reply, so consecutive assistant items
 * accumulate into one message and share one avatar. A user item starts
 * the next group.
 */
export function toMessages(items: TranscriptItem[], sessionId?: string): ThreadMessageLike[] {
  const results = new Map(
    items
      .filter(
        (item): item is TranscriptItem & { tool_call_id: string; content: string } =>
        item.role === "tool" && typeof item.content === "string" && Boolean(item.content),
      )
      .map((item) => [item.tool_call_id, JSON.parse(item.content)]),
  );
  const messages: ThreadMessageLike[] = [];
  let open: OpenMessage | null = null;
  let deliveries: Part[] = [];

  for (const [index, item] of items.entries()) {
    if (item.role === "tool" || item.origin === "tool_media") continue;
    // The session id travels into the URL builder, so an image is
    // addressed against the session's own workspace from the start.
    const parts = itemParts(item, results, sessionId);

    // Explicit deliveries follow the whole reply, including any continuation.
    if (item.role === "user" && item.origin === "tool_delivery") {
      if (open) deliveries.push(...parts.filter((part) => part.type === "file"
        || (part.type === "data" && part.name === "workspace-image")));
      continue;
    }
    if (
      item.role === "user"
      && (item.origin === "job_result" || item.origin === "user_interaction" || item.origin === "hook_feedback")
    ) continue;

    if (item.role === "assistant" && open) {
      open.content.push(...parts);
      open.metadata.custom.itemIndexes.push(index);
      // The timestamp belongs to the finished turn, so the newest item wins.
      if (item.timestamp_utc) open.createdAt = new Date(item.timestamp_utc);
      continue;
    }

    if (open) open.content.push(...deliveries);
    deliveries = [];
    const message: OpenMessage = {
      id: String(index),
      role: item.role,
      content: parts,
      metadata: { custom: { itemIndexes: [index], ...(item.origin === "automation" && { automation: true }) } },
      createdAt: item.timestamp_utc
        ? new Date(item.timestamp_utc)
        : undefined,
    };
    open = item.role === "assistant" ? message : null;
    messages.push(message);
  }

  if (open) open.content.push(...deliveries);
  return messages;
}
