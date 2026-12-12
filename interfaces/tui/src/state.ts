import { initialRuntimeState } from '@nosis/protocol';
import type {
  ApprovalKind,
  Incoming,
  CacheUsage,
  ContextWindow,
  PermissionPreset,
  PlanSnapshot,
  ProtocolError,
  SessionItem,
  SessionSummary,
  SettingsSnapshot,
  Usage,
  UserQuestion,
  UserQuestionItem,
  UserQuestionAnswer,
} from '@nosis/protocol/internal';

export type Status =
  | 'opening'
  | 'starting'
  | 'idle'
  | 'streaming'
  | 'running'
  | 'awaiting_approval'
  | 'awaiting_user'
  | 'cancelling'
  | 'runtime_failed'
  | 'session_unavailable'
  | 'fatal';

export type Entry =
  | { kind: 'user'; id: string; text: string }
  | { kind: 'assistant'; id: string; text: string; settled: boolean; timestamp_utc?: string }
  | { kind: 'reasoning'; id: string; text: string; settled: boolean }
  | {
      kind: 'tool';
      id: string;
      name: string;
      args: unknown;
      index: number;
      count: number;
      state: 'running' | 'ok' | 'error';
      error?: ProtocolError;
    }
  | { kind: 'notice'; id: string; level: 'info' | 'warning' | 'error'; text: string };

export type ApprovalChoice = 'deny' | 'allow';

export type UserQuestionState = {
  requestId: string;
  questions: UserQuestionItem[];
  questionIndex: number;
  answers: UserQuestionAnswer[];
  selectedOptionIds: string[];
  textDraft: string;
  selectedIndex: number;
};

export type NavigationPicker = (
  | { kind: 'sessions'; list: SessionSummary[] | null }
  | { kind: 'workspaces'; list: string[] | null }
) & { selectedIndex: number };

export type State = {
  status: Status;
  sessionId: string | null;
  workspace: string;
  model: string;
  provider: string;
  permissionPreset: PermissionPreset;
  entries: Entry[];
  /** Latest MCP startup status; cleared once Runtime initialization finishes. */
  mcpStatus: string | null;
  approval: {
    requestId: string;
    command: string;
    kind?: ApprovalKind;
    server?: string;
    toolName?: string;
    choice: ApprovalChoice;
  } | null;
  question: UserQuestionState | null;
  picker: NavigationPicker | null;
  settings: SettingsSnapshot | null;
  turnId: string | null;
  usage: Usage | null;
  cacheUsage: CacheUsage | null;
  contextWindow: ContextWindow | null;
  plan: PlanSnapshot | null;
  pendingSteers: number;
};

type TerminalEvent = Exclude<Incoming, { type: 'session_items' }>;

export type Action =
  | { type: 'message'; message: TerminalEvent }
  | { type: 'submit'; turnId: string; text: string }
  | { type: 'steer_submitted' }
  | { type: 'refresh_submitted' }
  | { type: 'approval_choice'; choice: ApprovalChoice }
  | { type: 'approval_resolved' }
  | { type: 'question_choice'; selectedIndex: number }
  | { type: 'question_next'; answer: UserQuestionAnswer }
  | { type: 'question_toggle'; optionId: string }
  | { type: 'question_text'; text: string }
  | { type: 'question_resolved' }
  | { type: 'picker_opened'; kind: NavigationPicker['kind'] }
  | { type: 'picker_choice'; selectedIndex: number }
  | { type: 'picker_closed' }
  | { type: 'settings_closed' }
  | { type: 'session_opening' }
  | { type: 'session_restored'; state: State }
  | { type: 'cancelling' }
  | { type: 'exited'; code: number | null };

const initialRuntime = initialRuntimeState();

export const initialState: State = {
  status: 'opening',
  sessionId: null,
  workspace: initialRuntime.workspace ?? '',
  model: '',
  provider: initialRuntime.provider ?? '',
  permissionPreset: initialRuntime.permission_preset,
  entries: [],
  mcpStatus: null,
  approval: null,
  question: null,
  picker: null,
  settings: null,
  turnId: initialRuntime.turn_id,
  usage: null,
  cacheUsage: initialRuntime.cache_usage,
  contextWindow: initialRuntime.context_window,
  plan: initialRuntime.plan,
  pendingSteers: 0,
};

let entryCounter = 0;
function nextId(prefix: string): string {
  entryCounter += 1;
  return `${prefix}-${entryCounter}`;
}

function questionState(question: UserQuestion): UserQuestionState {
  const recommendedIndex = question.questions[0]!.options.findIndex((option) => option.recommended);
  return {
    requestId: question.request_id,
    questions: question.questions,
    questionIndex: 0,
    answers: [],
    selectedOptionIds: [],
    textDraft: '',
    selectedIndex: recommendedIndex >= 0 ? recommendedIndex : 0,
  };
}

function approvalState(request: Extract<Incoming, { type: 'approval_request' }>): State['approval'] {
  return {
    requestId: request.request_id,
    command: request.command,
    kind: request.kind,
    server: request.server ?? undefined,
    toolName: request.tool_name ?? undefined,
    choice: 'allow',
  };
}

/** Appends to the open assistant entry, creating it on the first delta. */
function appendDelta(entries: Entry[], text: string): Entry[] {
  const last = entries[entries.length - 1];
  if (last && last.kind === 'assistant' && !last.settled) {
    return [...entries.slice(0, -1), { ...last, text: last.text + text }];
  }
  return [...entries, { kind: 'assistant', id: nextId('assistant'), text, settled: false }];
}

/**
 * Appends to the open reasoning entry, creating it on the first delta.
 *
 * A model call streams reasoning as many small deltas, so they are merged
 * into one entry the same way assistant text is.
 */
function appendReasoning(entries: Entry[], text: string): Entry[] {
  const last = entries[entries.length - 1];
  if (last && last.kind === 'reasoning' && !last.settled) {
    return [...entries.slice(0, -1), { ...last, text: last.text + text }];
  }
  return [
    ...entries,
    { kind: 'reasoning', id: nextId('reasoning'), text, settled: false },
  ];
}

/**
 * Closes every reasoning entry that is still open.
 *
 * Only one can be open at a time: deltas extend the trailing entry, and any
 * other action closes it. Ink writes the entries before the open one once
 * and never again, so they must stop changing before they leave the live
 * region.
 */
function settleReasoning(state: State): State {
  const open = state.entries.some((entry) => entry.kind === 'reasoning' && !entry.settled);
  if (!open) return state;
  return {
    ...state,
    entries: state.entries.map((entry) =>
      entry.kind === 'reasoning' && !entry.settled ? { ...entry, settled: true } : entry,
    ),
  };
}

function settleAssistant(entries: Entry[], content: string, timestamp_utc?: string): Entry[] {
  const last = entries[entries.length - 1];
  if (last && last.kind === 'assistant' && !last.settled) {
    return [...entries.slice(0, -1), { ...last, text: content, timestamp_utc, settled: true }];
  }
  return [...entries, { kind: 'assistant', id: nextId('assistant'), text: content, timestamp_utc, settled: true }];
}

function resolveTool(
  entries: Entry[],
  toolCallId: string,
  state: 'ok' | 'error',
  error: ProtocolError | null,
): Entry[] {
  return entries.map((entry) =>
    entry.kind === 'tool' && entry.id === toolCallId
      ? { ...entry, state, ...(error ? { error } : {}) }
      : entry,
  );
}

type ToolOutcome = { ok: boolean; error?: ProtocolError };

/** Stored Tool results keyed by the call each one answers. */
function toolOutcomes(items: SessionItem[]): Map<string, ToolOutcome> {
  const outcomes = new Map<string, ToolOutcome>();
  for (const item of items) {
    if (
      item.role !== 'tool'
      || item.tool_call_id === undefined
      || typeof item.content !== 'string'
    ) {
      continue;
    }
    const parsed = JSON.parse(item.content) as { ok?: boolean; error?: ProtocolError };
    outcomes.set(item.tool_call_id, {
      ok: parsed.ok !== false,
      ...(parsed.error ? { error: parsed.error } : {}),
    });
  }
  return outcomes;
}

function itemText(content: SessionItem['content']): string {
  if (typeof content === 'string') return content;
  if (content === null) return '';
  const texts: string[] = [];
  for (const part of content) {
    if (part.type === 'text') texts.push(part.text);
  }
  return texts.join('\n');
}

function itemImagePaths(content: SessionItem['content']): string[] {
  if (content === null || typeof content === 'string') return [];
  const paths: string[] = [];
  for (const part of content) {
    if (part.type === 'image') paths.push(part.path);
  }
  return paths;
}

function itemFilePaths(content: SessionItem['content']): string[] {
  if (content === null || typeof content === 'string') return [];
  return content
    .filter((part) => part.type === 'file')
    .map((part) => `${part.filename} (${part.path})`);
}

/**
 * Rebuilds transcript entries from a stored conversation.
 *
 * A resumed Session is replayed from the items the model itself saw, so the
 * entries mirror what the live protocol messages would have produced: one
 * user entry per turn, reasoning ahead of the answer, and one entry per Tool
 * call whose outcome comes from the item answering it.
 */
function historyEntries(items: SessionItem[]): Entry[] {
  const outcomes = toolOutcomes(items);
  const entries: Entry[] = [];

  for (const item of items) {
    // Tool results only carry an outcome; the call entry shows it.
    if (item.role === 'tool') continue;

    if (item.origin === 'tool_media' || item.origin === 'tool_delivery') {
      const paths = itemImagePaths(item.content);
      if (paths.length > 0) {
        entries.push({
          kind: 'notice',
          id: nextId('notice'),
          level: 'info',
          text: `Viewing ${paths.length} image(s): ${paths.join(', ')}`,
        });
      }
      continue;
    }
    if (item.origin === 'job_result' || item.origin === 'user_interaction' || item.origin === 'hook_feedback') continue;

    if (item.reasoning) {
      entries.push({
        kind: 'reasoning',
        id: nextId('reasoning'),
        text: item.reasoning,
        settled: true,
      });
    }

    const text = itemText(item.content);
    if (item.role === 'user') {
      if (text) entries.push({ kind: 'user', id: nextId('user'), text });
      const files = itemFilePaths(item.content);
      if (files.length > 0) {
        entries.push({
          kind: 'notice',
          id: nextId('notice'),
          level: 'info',
          text: `Attached file(s): ${files.join(', ')}`,
        });
      }
      continue;
    }

    if (text) {
      entries.push({
        kind: 'assistant',
        id: nextId('assistant'),
        text,
        settled: true,
        ...(item.timestamp_utc ? { timestamp_utc: item.timestamp_utc } : {}),
      });
    }

    const calls = item.tool_calls ?? [];
    calls.forEach((call, index) => {
      const outcome = outcomes.get(call.id);
      entries.push({
        kind: 'tool',
        id: call.id,
        name: call.name,
        args: call.arguments,
        index: index + 1,
        count: calls.length,
        // A call the journal never settled was interrupted, and nothing
        // in a replay is still running.
        state: outcome === undefined || !outcome.ok ? 'error' : 'ok',
        ...(outcome?.error ? { error: outcome.error } : {}),
      });
    });
  }

  return entries;
}

export function reducer(state: State, action: Action): State {
  const next = reduceAction(state, action);
  // Reasoning deltas extend the open entry; any other action means the model
  // moved on to content, a tool call, or the end of the turn.
  const streaming =
    action.type === 'message' && action.message.type === 'reasoning_delta';
  return streaming ? next : settleReasoning(next);
}

/** The state transition for a single action. */
function reduceAction(state: State, action: Action): State {
  switch (action.type) {
    case 'submit':
      return {
        ...state,
        status: 'streaming',
        turnId: action.turnId,
        entries: [
          ...state.entries,
          { kind: 'user', id: nextId('user'), text: action.text },
        ],
      };

    case 'steer_submitted':
      return { ...state, pendingSteers: state.pendingSteers + 1 };

    case 'refresh_submitted':
      return { ...state, status: 'starting', turnId: null };

    case 'approval_choice':
      return state.approval === null
        ? state
        : { ...state, approval: { ...state.approval, choice: action.choice } };

    case 'approval_resolved':
      // The runtime resumes the turn once the answer is sent.
      return { ...state, status: state.turnId === null ? 'idle' : 'running', approval: null };

    case 'question_choice':
      return state.question === null
        ? state
        : {
            ...state,
            question: { ...state.question, selectedIndex: action.selectedIndex },
          };

    case 'question_text':
      return state.question === null ? state
        : { ...state, question: { ...state.question, textDraft: action.text } };

    case 'question_toggle': {
      if (!state.question) return state;
      const ids = state.question.selectedOptionIds;
      return {
        ...state,
        question: {
          ...state.question,
          selectedOptionIds: ids.includes(action.optionId)
            ? ids.filter(id => id !== action.optionId)
            : state.question.questions[state.question.questionIndex]!.multiple
              ? [...ids, action.optionId] : [action.optionId],
        },
      };
    }

    case 'question_next': {
      if (!state.question) return state;
      const questionIndex = state.question.questionIndex + 1;
      const next = state.question.questions[questionIndex]!;
      return {
        ...state,
        question: {
          ...state.question,
          questionIndex,
          answers: [...state.question.answers, action.answer],
          selectedOptionIds: [],
          textDraft: '',
          selectedIndex: Math.max(0, next.options.findIndex(option => option.recommended)),
        },
      };
    }

    case 'question_resolved':
      return { ...state, status: state.turnId === null ? 'idle' : 'running', question: null };

    case 'picker_opened':
      return { ...state, picker: { kind: action.kind, list: null, selectedIndex: 0 } };

    case 'picker_choice':
      return state.picker === null
        ? state
        : {
            ...state,
            picker: { ...state.picker, selectedIndex: action.selectedIndex },
          };

    case 'picker_closed':
      return { ...state, picker: null };

    case 'settings_closed':
      return { ...state, settings: null };

    case 'session_opening':
      return { ...state, status: 'opening', picker: null };

    case 'session_restored':
      return action.state;

    case 'cancelling':
      return state.status === 'idle' || state.status === 'fatal'
        ? state
        : { ...state, status: 'cancelling' };

    case 'exited':
      return {
        ...state,
        status: 'fatal',
        entries: [
          ...state.entries,
          {
            kind: 'notice',
            id: nextId('notice'),
            level: 'error',
            text: `Agent process exited (code ${action.code ?? 'unknown'}).`,
          },
        ],
      };

    case 'message':
      return applyMessage(state, action.message);
  }
}

function applyMessage(state: State, message: TerminalEvent): State {
  switch (message.type) {
    case 'runtime_state': {
      const startupNotices: Entry[] = (message.runtime_warnings ?? []).map((text) => ({
        kind: 'notice',
        id: nextId('notice'),
        level: 'warning',
        text,
      }));
      const status: Status = message.phase === 'starting'
        ? 'starting'
        : message.phase === 'running'
          ? 'running'
          : message.phase === 'waiting_approval'
            ? 'awaiting_approval'
            : message.phase === 'waiting_user'
              ? 'awaiting_user'
              : message.phase === 'failed'
                ? 'runtime_failed'
                : 'idle';
      return {
        ...state,
        status,
        turnId: message.turn_id,
        permissionPreset: message.permission_preset,
        contextWindow: message.context_window,
        cacheUsage: message.cache_usage,
        plan: visiblePlan(message.plan),
        mcpStatus: message.phase === 'starting' ? state.mcpStatus : null,
        approval: message.approval ? approvalState(message.approval) : null,
        question: message.question
          ? state.question?.requestId === message.question.request_id ? state.question : questionState(message.question)
          : null,
        entries: [...state.entries, ...startupNotices],
      };
    }

    case 'attachment_replaced':
      return {
        ...state,
        status: 'session_unavailable',
        turnId: null,
        approval: null,
        question: null,
        entries: [...state.entries, {
          kind: 'notice', id: nextId('notice'), level: 'warning',
          text: 'Another client took control of this session.',
        }],
      };

    case 'mcp_server_status':
      return {
        ...state,
        mcpStatus: `MCP ${message.server}: ${message.status}${message.tool_count === undefined ? '' : ` (${message.tool_count} tools)`}${message.error === undefined ? '' : ` — ${message.error}`}`,
      };

    case 'session_open_failed': {
      const retained = state.sessionId !== null
        ? message.runtime ? applyMessage(state, message.runtime) : state
        : { ...initialState, status: 'session_unavailable' as const, workspace: state.workspace };
      return {
        ...retained,
        picker: { kind: message.error.type === 'SessionInUseError' ? 'sessions' : 'workspaces', list: null, selectedIndex: 0 },
        entries: [...retained.entries, {
          kind: 'notice', id: nextId('notice'), level: 'warning',
          text: message.error.type === 'SessionInUseError'
            ? retained.sessionId !== null
              ? 'This session is in use in another window. Press Esc to continue the current conversation, or select another session.'
              : 'This session is in use in another window. Select another session, or return to its current window.'
            : message.error.message,
        }],
      };
    }

    case 'session_ready':
      return {
        ...initialState,
        sessionId: message.session_id,
        usage: null,
        workspace: message.workspace,
        provider: message.provider,
        model: message.model,
        permissionPreset: message.permission_preset,
        entries: [
          ...(message.resumed ? [
              {
                kind: 'notice' as const,
                id: nextId('notice'),
                level: 'info' as const,
                text: `Resumed session with ${message.message_count} message(s).`,
              },
            ] : []),
          ...historyEntries(message.transcript?.items ?? []),
        ],
      };

    case 'assistant_delta':
      return {
        ...state,
        status: state.status === 'cancelling' ? state.status : 'streaming',
        entries: appendDelta(state.entries, message.text),
      };
    case 'reasoning_delta':
      return {
        ...state,
        entries: appendReasoning(state.entries, message.text),
      };

    case 'assistant_message':
      return { ...state, entries: settleAssistant(state.entries, message.content, message.timestamp_utc) };

    case 'tool_batch_started':
      return { ...state, status: state.status === 'cancelling' ? state.status : 'running' };

    case 'tool_call':
      return {
        ...state,
        status: state.status === 'cancelling' ? state.status : 'running',
        entries: [
          ...state.entries,
          {
            kind: 'tool',
            id: message.tool_call.id,
            name: message.tool_call.name,
            args: message.tool_call.arguments,
            index: message.tool_index,
            count: message.tool_count,
            state: 'running',
          },
        ],
      };

    case 'context_window':
      return { ...state, contextWindow: message };

    case 'tool_result':
      return {
        ...state,
        entries: resolveTool(
          state.entries,
          message.tool_call_id,
          message.ok ? 'ok' : 'error',
          message.error,
        ),
      };

    case 'tool_media':
      // Show paths for the attachments published by a tool batch.
      return {
        ...state,
        entries: [
          ...state.entries,
          {
            kind: 'notice',
            id: nextId('notice'),
            level: 'info',
            text: `Viewing ${message.attachments.length} ${message.attachments.every((part) => part.type === 'image') ? 'image(s)' : 'attachment(s)'}: ${message.attachments
              .map((attachment) => attachment.path)
              .join(', ')}`,
          },
        ],
      };

    case 'hook_completed':
      if (message.status === 'completed' && message.decision !== 'deny') return state;
      return {
        ...state,
        entries: [...state.entries, {
          kind: 'notice', id: nextId('notice'),
          level: message.status === 'failed' ? 'error' : 'info',
          text: message.reason ?? `Hook ${message.hook_id}: ${message.status}.`,
        }],
      };

    case 'job_status':
      return {
        ...state,
        entries: [
          ...state.entries,
          {
            kind: 'notice',
            id: nextId('notice'),
            level: message.status === 'failed' ? 'error' : 'info',
            text: `Background ${message.kind} ${message.job_id}: ${message.status}.`,
          },
        ],
      };

    case 'plan_updated':
      return { ...state, plan: visiblePlan(message.plan) };

    case 'user_turn_received':
    case 'user_steer_received':
      return state;

    case 'scheduled_turn_started':
      return {
        ...state,
        turnId: message.turn_id,
        status: 'starting',
        entries: [...state.entries, { kind: 'user', id: nextId('user'), text: message.text }],
      };

    case 'user_steer_applied':
      return {
        ...state,
        pendingSteers: Math.max(0, state.pendingSteers - 1),
        entries: [
          ...state.entries,
          { kind: 'user', id: nextId('user'), text: message.text },
        ],
      };

    case 'user_steer_rejected':
      return {
        ...state,
        pendingSteers: Math.max(0, state.pendingSteers - 1),
        entries: [
          ...state.entries,
          {
            kind: 'notice',
            id: nextId('notice'),
            level: 'info',
            text: 'Steering arrived after the turn finished and was not applied.',
          },
        ],
      };

    case 'approval_request':
      return {
        ...state,
        status: message.job_id ? state.status : 'awaiting_approval',
        approval: approvalState(message),
        question: null,
      };

    case 'permission_changed':
      const permissionLabel =
        message.preset === 'full_access'
          ? 'Full Access'
          : message.preset === 'workspace_access'
            ? 'Workspace Access'
            : 'Ask for approval';
      return {
        ...state,
        permissionPreset: message.preset,
        entries: [
          ...state.entries,
          {
            kind: 'notice',
            id: nextId('notice'),
            level: 'info',
            text: `Permissions changed to ${permissionLabel}.`,
          },
        ],
      };

    case 'provider_changed':
      return { ...state, provider: message.provider, model: message.model, usage: null };

    case 'runtime_refreshed':
      return {
        ...state, status: 'idle', provider: message.provider, model: message.model,
        entries: [...state.entries, { kind: 'notice', id: nextId('notice'), level: 'info', text: 'Runtime refreshed.' }],
      };

    case 'runtime_refresh_failed':
      return {
        ...state,
        entries: [...state.entries, { kind: 'notice', id: nextId('notice'), level: 'error', text: `Runtime refresh failed: ${message.error.message}` }],
      };

    case 'settings_snapshot':
      return { ...state, settings: message.settings };

    case 'settings_update_failed':
      return {
        ...state,
        entries: [...state.entries, { kind: 'notice', id: nextId('notice'), level: 'error', text: message.error.message }],
      };

    case 'workspace_changed':
      return { ...state, usage: null };

    case 'sessions_listed':
      return state.picker?.kind === 'sessions'
        ? { ...state, picker: { kind: 'sessions', list: message.sessions, selectedIndex: 0 } }
        : state;

    case 'workspaces_listed':
      return state.picker?.kind === 'workspaces'
        ? { ...state, picker: { kind: 'workspaces', list: message.workspaces, selectedIndex: 0 } }
        : state;

    case 'session_title_updated':
      return state.picker?.kind !== 'sessions' ? state : {
        ...state,
        picker: { ...state.picker, list: state.picker.list?.map((item) =>
          item.session_id === message.session_id ? { ...item, title: message.title } : item) ?? null },
      };

    case 'user_question': {
      return {
        ...state,
        status: message.job_id ? state.status : 'awaiting_user',
        approval: null,
        question: state.question?.requestId === message.request_id ? state.question : questionState(message),
      };
    }

    case 'model_completed':
      return {
        ...state, usage: message.usage, cacheUsage: message.cache_usage,
        entries: message.response_error === null ? state.entries : state.entries.map((entry) =>
          entry.kind === 'assistant' && !entry.settled ? { ...entry, settled: true } : entry,
        ),
      };

    case 'compression_completed':
      return { ...state, cacheUsage: message.cache_usage };

    case 'turn_completed':
      return { ...state, turnId: null, pendingSteers: 0, usage: message.usage };

    case 'turn_cancelled':
      return {
        ...state,
        turnId: null,
        pendingSteers: 0,
        entries: [
          ...state.entries,
          {
            kind: 'notice',
            id: nextId('notice'),
            level: 'info',
            text: 'Cancelled.',
          },
        ],
      };

    case 'turn_failed':
      return {
        ...state,
        turnId: null,
        pendingSteers: 0,
        entries: [
          ...state.entries,
          {
            kind: 'notice',
            id: nextId('notice'),
            level: 'error',
            text: `${message.error.type}: ${message.error.message}`,
          },
        ],
      };

    case 'fatal':
      return {
        ...state,
        status: 'fatal',
        entries: [
          ...state.entries,
          {
            kind: 'notice',
            id: nextId('notice'),
            level: 'error',
            text: `${message.error.type}: ${message.error.message}`,
          },
        ],
      };
  }
}

function visiblePlan(plan: PlanSnapshot | null): PlanSnapshot | null {
  return plan !== null && plan.steps.some((step) => step.status !== 'completed')
    ? plan
    : null;
}
