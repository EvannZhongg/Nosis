import React from 'react';
import { Box, Static, Text, useBoxMetrics } from 'ink';
import type { DOMElement } from 'ink';
import Spinner from 'ink-spinner';
import { cacheHitPercent, formatArguments } from '@nosis/protocol';
import type { ApprovalKind, PermissionPreset, PlanSnapshot, SettingsSnapshot } from '@nosis/protocol/internal';
import type { ApprovalChoice, Entry, NavigationPicker as NavigationPickerState, State, UserQuestionState } from './state.js';

function EntryView({ entry }: { entry: Entry }): React.ReactElement {
  if (entry.kind === 'user') {
    return (
      <Box marginTop={1}>
        <Text color="cyan" bold>
          {'> '}
        </Text>
        <Text>{entry.text}</Text>
      </Box>
    );
  }

  if (entry.kind === 'assistant') {
    return (
      <Box marginTop={1}>
        <Text>{entry.text}</Text>
        {entry.timestamp_utc ? <Text dimColor>  {new Date(entry.timestamp_utc).toLocaleString()}</Text> : null}
      </Box>
    );
  }

  if (entry.kind === 'reasoning') {
    return (
      <Box>
        <Text dimColor italic>
          {entry.text}
        </Text>
      </Box>
    );
  }

  if (entry.kind === 'notice') {
    return (
      <Box marginTop={1}>
        <Text color={entry.level === 'error' ? 'red' : 'yellow'}>{entry.text}</Text>
      </Box>
    );
  }

  const args = formatArguments(entry.args);
  const marker =
    entry.state === 'running' ? (
      <Text color="yellow">
        <Spinner type="dots" />
      </Text>
    ) : entry.state === 'ok' ? (
      <Text color="green">✓</Text>
    ) : (
      <Text color="red">✗</Text>
    );

  const index = `[${entry.index}/${entry.count}] `;

  return (
    <Box>
      <Box flexShrink={0}>
        <Text dimColor>{index}</Text>
        {marker}
        <Text> {entry.name}</Text>
      </Box>
      {args ? (
        <Text dimColor wrap="truncate-end">
          {' '}
          {args}
        </Text>
      ) : null}
      {entry.state === 'error' && entry.error ? (
        <Text color="red" wrap="truncate-end">
          {' '}
          — {entry.error.message}
        </Text>
      ) : null}
    </Box>
  );
}

type TextEntry = Extract<Entry, { kind: 'assistant' | 'reasoning' }>;

type TranscriptItem =
  | { id: string; kind: 'entry'; entry: Entry }
  | {
      id: string;
      kind: 'text-line';
      entryKind: TextEntry['kind'];
      text: string;
      first: boolean;
      timestamp?: string;
    };

function TextLineView({
  item,
}: {
  item: Extract<TranscriptItem, { kind: 'text-line' }>;
}): React.ReactElement {
  if (item.entryKind === 'reasoning') {
    return (
      <Box>
        <Text dimColor italic>
          {item.text || ' '}
        </Text>
      </Box>
    );
  }

  return (
    <Box marginTop={item.first ? 1 : 0}>
      <Text>{item.text || ' '}</Text>
      {item.timestamp ? <Text dimColor> {new Date(item.timestamp).toLocaleString()}</Text> : null}
    </Box>
  );
}

function TranscriptItemView({ item }: { item: TranscriptItem }): React.ReactElement {
  return item.kind === 'entry' ? <EntryView entry={item.entry} /> : <TextLineView item={item} />;
}

function textItems(entry: TextEntry): {
  settled: TranscriptItem[];
  live: TranscriptItem | null;
} {
  const lines = entry.text.split('\n');
  const settledCount = entry.settled ? lines.length : lines.length - 1;
  const settled = lines.slice(0, settledCount).map(
    (text, index): TranscriptItem => ({
      id: `${entry.id}:line:${index}`,
      kind: 'text-line',
      entryKind: entry.kind,
      text,
      first: index === 0,
      ...(entry.kind === 'assistant' &&
      entry.settled &&
      index === settledCount - 1 &&
      entry.timestamp_utc
        ? { timestamp: entry.timestamp_utc }
        : {}),
    }),
  );

  if (entry.settled || lines.at(-1) === '') return { settled, live: null };
  return {
    settled,
    live: {
      id: `${entry.id}:tail`,
      kind: 'text-line',
      entryKind: entry.kind,
      text: lines.at(-1)!,
      first: settledCount === 0,
    },
  };
}

export function Transcript({ state }: { state: State }): React.ReactElement {
  const items: TranscriptItem[] = [];
  let committableCount = 0;
  let reachedLiveEntry = false;

  for (const entry of state.entries) {
    if (reachedLiveEntry) {
      items.push({ id: entry.id, kind: 'entry', entry });
      continue;
    }

    if (entry.kind === 'assistant' || entry.kind === 'reasoning') {
      const text = textItems(entry);
      items.push(...text.settled);
      committableCount += text.settled.length;
      if (text.live) {
        items.push(text.live);
        reachedLiveEntry = true;
      }
      continue;
    }

    if (entry.kind === 'tool' && entry.state === 'running') {
      items.push({ id: entry.id, kind: 'entry', entry });
      reachedLiveEntry = true;
      continue;
    }

    items.push({ id: entry.id, kind: 'entry', entry });
    committableCount += 1;
  }

  const [committedCount, setCommittedCount] = React.useState(0);
  const viewportRef = React.useRef<DOMElement>(null);
  const contentRef = React.useRef<DOMElement>(null);
  const viewport = useBoxMetrics(viewportRef);
  const content = useBoxMetrics(contentRef);
  const overflowing =
    viewport.hasMeasured && content.hasMeasured && content.height > viewport.height;

  React.useEffect(() => {
    // Committed in one step rather than one item per render: a resumed
    // conversation arrives as a whole transcript, and a per-item cascade
    // walks into React's nested-update limit. Items only become committable
    // once they are settled, so no live entry is written early.
    if (overflowing && committedCount < committableCount) {
      setCommittedCount(committableCount);
    }
  }, [committableCount, committedCount, overflowing]);

  React.useEffect(() => {
    // A new conversation replaces the transcript. Following it keeps the
    // cursor on settled items: a stale one would commit the live turn to
    // Static, which writes it once and never updates it again.
    if (committedCount > committableCount) setCommittedCount(committableCount);
  }, [committableCount, committedCount]);

  const committed = items.slice(0, committedCount);
  const visible = items.slice(committedCount);

  return (
    <>
      <Static items={committed}>
        {(item) => <TranscriptItemView key={item.id} item={item} />}
      </Static>
      <Box
        ref={viewportRef}
        flexGrow={1}
        flexShrink={1}
        flexDirection="column"
        justifyContent={overflowing ? 'flex-end' : 'flex-start'}
        overflowY="hidden"
      >
        <Box ref={contentRef} flexShrink={0} flexDirection="column">
          {visible.map((item) => (
            <TranscriptItemView key={item.id} item={item} />
          ))}
        </Box>
      </Box>
    </>
  );
}

export function PlanView({ plan }: { plan: PlanSnapshot }): React.ReactElement {
  return (
    <Box flexShrink={0} flexDirection="column" marginTop={1} marginBottom={1}>
      <Text bold>Plan</Text>
      {plan.steps.map((step) => {
        const marker = step.status === 'completed'
          ? '✓'
          : step.status === 'in_progress'
            ? '◉'
            : step.status === 'blocked'
              ? '×'
              : '○';
        const color = step.status === 'completed'
          ? 'green'
          : step.status === 'in_progress'
            ? 'cyan'
            : step.status === 'blocked'
              ? 'red'
              : undefined;
        return (
          <Box key={step.id} flexDirection="column">
            <Text color={color} dimColor={step.status === 'pending'}>
              {marker} {step.title}
            </Text>
            {step.outcome ? <Text dimColor>  {step.outcome}</Text> : null}
          </Box>
        );
      })}
    </Box>
  );
}

export function StatusBar({ state, elapsed }: { state: State; elapsed: number }) {
  if (state.status === 'session_unavailable') {
    return (
      <Box flexShrink={0} paddingX={1}>
        <Text color="yellow"> session unavailable · /sessions or /workspaces to choose another conversation</Text>
      </Box>
    );
  }
  if (state.status === 'opening') {
    return (
      <Box flexShrink={0} paddingX={1}>
        <Text dimColor wrap="truncate-end"> opening session…</Text>
      </Box>
    );
  }
  if (state.status === 'starting') {
    return (
      <Box flexShrink={0} paddingX={1}>
        <Box flexShrink={0}>
          <Text color="yellow">
            <Spinner type="dots" />
          </Text>
        </Box>
        <Text dimColor wrap="truncate-end">
          {state.mcpStatus ? ` ${state.mcpStatus}` : ' starting agent…'}
        </Text>
      </Box>
    );
  }

  if (state.status === 'runtime_failed') {
    return (
      <Box flexShrink={0} paddingX={1}>
        <Text color="red" wrap="truncate-end">
          runtime unavailable · change configuration or restart the session
        </Text>
      </Box>
    );
  }

  const busy =
    state.status === 'streaming' ||
    state.status === 'running' ||
    state.status === 'cancelling';
  const cachePercent = cacheHitPercent(state.cacheUsage);
  const model = `${state.model}${
    state.contextWindow
      ? ` · Cache hit: ${cachePercent === null ? 'unknown' : `${cachePercent.toFixed(1)}%`}`
      : ''
  }${
    state.usage?.total_tokens ? ` · ${state.usage.total_tokens} tokens` : ''
  }${state.sessionId ? ` · ${state.sessionId.slice(0, 8)}` : ''}${
    state.contextWindow
      ? ` · Context window: ${state.contextWindow.input_tokens}/${state.contextWindow.max_input_tokens}`
      : ''
  }`;

  return (
    <Box flexShrink={0} paddingX={1}>
      {busy ? (
        <Box flexShrink={0}>
          <Text color="yellow">
            <Spinner type="dots" />
          </Text>
        </Box>
      ) : null}
      <Text dimColor wrap="truncate-end">
        {busy
          ? `${state.status === 'cancelling' ? ' cancelling…' : ' working'} ${elapsed.toFixed(
              1,
            )}s${state.pendingSteers ? ` · ${state.pendingSteers} steer pending` : ''} · esc to cancel · ${model}`
          : model}
      </Text>
    </Box>
  );
}

function Option({
  label,
  selected,
  color,
}: {
  label: string;
  selected: boolean;
  color: string;
}): React.ReactElement {
  return (
    <Box marginRight={2}>
      <Text color={selected ? color : undefined} dimColor={!selected} bold={selected}>
        {selected ? `❯ ${label}` : `  ${label}`}
      </Text>
    </Box>
  );
}

export function ApprovalPrompt({
  command,
  kind,
  choice,
}: {
  command: string;
  kind?: ApprovalKind;
  choice: ApprovalChoice;
}): React.ReactElement {
  const title = kind === 'computer'
    ? 'Computer interaction requires approval'
    : kind === 'mcp'
      ? 'MCP tool call requires approval'
      : kind === 'file'
        ? 'File change requires approval'
        : 'Shell command requires approval';
  return (
    <Box
      marginTop={1}
      flexDirection="column"
      borderStyle="round"
      borderColor="yellow"
      paddingX={1}
    >
      <Text color="yellow" bold>
        {title}
      </Text>
      <Box marginTop={1}>
        <Text>{command}</Text>
      </Box>
      <Box marginTop={1}>
        <Option label="Allow" selected={choice === 'allow'} color="green" />
        <Option label="Deny" selected={choice === 'deny'} color="red" />
      </Box>
      <Text dimColor>←/→ select · enter confirm · esc deny</Text>
    </Box>
  );
}

export function PermissionPrompt({
  selected,
}: {
  selected: PermissionPreset;
}): React.ReactElement {
  return (
    <Box
      marginTop={1}
      flexDirection="column"
      borderStyle="round"
      borderColor="cyan"
      paddingX={1}
    >
      <Text color="cyan" bold>Permissions</Text>
      <Box marginTop={1} flexDirection="column">
        <Text color={selected === 'ask_for_approval' ? 'cyan' : undefined} dimColor={selected !== 'ask_for_approval'} bold={selected === 'ask_for_approval'}>
          {selected === 'ask_for_approval' ? '❯ ' : '  '}Ask for approval
        </Text>
        <Text dimColor>    Ask before operations that require authorization.</Text>
        <Text color={selected === 'workspace_access' ? 'cyan' : undefined} dimColor={selected !== 'workspace_access'} bold={selected === 'workspace_access'}>
          {selected === 'workspace_access' ? '❯ ' : '  '}Workspace Access
        </Text>
        <Text dimColor>    Allow workspace-confined operations; ask before host access.</Text>
        <Text color={selected === 'full_access' ? 'cyan' : undefined} dimColor={selected !== 'full_access'} bold={selected === 'full_access'}>
          {selected === 'full_access' ? '❯ ' : '  '}Full Access
        </Text>
        <Text dimColor>    Skip approval and execute directly on the current host.</Text>
      </Box>
      <Text dimColor>↑/↓ select · enter confirm · esc close</Text>
    </Box>
  );
}

export function NavigationPicker({ picker }: { picker: NavigationPickerState }): React.ReactElement {
  const workspaces = picker.kind === 'workspaces';
  const items = picker.kind === 'sessions'
    ? picker.list?.map((session) => ({ id: session.session_id, label: session.title }))
    : picker.list?.map((workspace) => ({ id: workspace, label: workspace }));
  return (
    <Box
      marginTop={1}
      flexDirection="column"
      borderStyle="round"
      borderColor="cyan"
      paddingX={1}
    >
      <Text color="cyan" bold>{workspaces ? 'Workspaces' : 'Sessions'}</Text>
      <Box marginTop={1} flexDirection="column">
        {items === undefined ? (
          <Text dimColor>Loading…</Text>
        ) : items.length === 0 ? (
          <Text dimColor>{workspaces ? 'No workspaces with conversation history.' : 'No conversations in this workspace.'}</Text>
        ) : (
          items.map((item, index) => {
            const selected = index === picker.selectedIndex;
            return (
              <Box key={item.id}>
                <Text
                  color={selected ? 'cyan' : undefined}
                  dimColor={!selected}
                  bold={selected}
                  wrap="truncate-end"
                >
                  {selected ? '❯ ' : '  '}
                  {item.label}
                </Text>
              </Box>
            );
          })
        )}
      </Box>
      <Text dimColor>↑/↓ select · enter {workspaces ? 'new session' : 'switch'} · esc close</Text>
    </Box>
  );
}

export function ModelPicker({ settings, current, providerIndex, selectedIndex }: {
  settings: SettingsSnapshot;
  current: string;
  providerIndex: number | null;
  selectedIndex: number;
}): React.ReactElement {
  const provider = providerIndex === null ? null : settings.providers[providerIndex];
  const rows = provider
    ? Object.entries(provider.models).map(([alias, entry]) => {
        const ref = `${provider.id}/${alias}`;
        const label = alias === entry.model ? alias : `${alias} · ${entry.model}`;
        return { id: ref, label: label + (current === ref ? ' · current' : '') + (settings.default_model === ref ? ' · default' : '') };
      })
    : settings.providers.map(({ id, models }) => ({ id, label: `${id} · ${Object.keys(models).length} ›` }));
  return <Box marginTop={1} flexDirection="column" borderStyle="round" borderColor="cyan" paddingX={1}>
    <Text color="cyan" bold>{provider ? `Models / ${provider.id}` : 'Providers'}</Text>
    <Box marginTop={1} flexDirection="column">{rows.map((row, index) =>
      <Text key={row.id} color={index === selectedIndex ? 'cyan' : undefined} dimColor={index !== selectedIndex} bold={index === selectedIndex}>
        {index === selectedIndex ? '❯ ' : '  '}{row.label}
      </Text>)}</Box>
    <Text dimColor>↑/↓ select · {provider ? 'enter switch · esc back' : 'enter expand · esc close'}</Text>
  </Box>;
}

export function ProviderOverview({ settings }: { settings: SettingsSnapshot }): React.ReactElement {
  return <Box marginTop={1} flexDirection="column" borderStyle="round" borderColor="cyan" paddingX={1}>
    <Text color="cyan" bold>Configuration · {settings.config_directory}</Text>
    <Box marginTop={1} flexDirection="column">
      <Text bold>Providers</Text>
      {settings.providers.map((provider) => <Text key={provider.id}>{settings.default_model.startsWith(provider.id + '/') ? '●' : '○'} {provider.id} · {Object.keys(provider.models).join(', ')} · key {provider.credential.configured ? 'configured' : 'missing'}</Text>)}
      <Text bold>Skills</Text><Text>{settings.skills.length ? settings.skills.map((skill) => skill.id).join(', ') : 'none'}</Text>
      <Text bold>Plugins</Text><Text>{settings.plugins.length ? settings.plugins.map((plugin) => `${plugin.name} (${plugin.enabled ? 'enabled' : 'disabled'})`).join(', ') : 'none'}</Text>
      <Text bold>MCP</Text><Text>{settings.agent.mcp_enabled ? settings.mcp_servers.map((server) => server.id).join(', ') || 'enabled, no servers' : 'disabled'}</Text>
    </Box>
    <Text dimColor>Use the GUI Settings screen to edit provider secrets and Agent configuration · esc close</Text>
  </Box>;
}

export function UserQuestionPrompt({
  question,
}: {
  question: UserQuestionState;
}): React.ReactElement {
  const item = question.question;
  const choices = [
    ...item.options,
    ...(item.allow_free_text
      ? [{ id: '__free_text__', label: '补充文字或自定义答案', description: '可与已选项一起提交' }]
      : []),
    { id: '__confirm__', label: '确认本题', description: '' },
  ];
  return (
    <Box
      marginTop={1}
      flexDirection="column"
      borderStyle="round"
      borderColor="cyan"
      paddingX={1}
    >
      <Text color="cyan" bold>第 {question.progress.current}/{question.progress.total} 题 · {item.question}{item.multiple ? "（可多选）" : "（单选）"}</Text>
      <Box marginTop={1} flexDirection="column">
        {choices.map((option, index) => {
          const selected = question.selectedIndex === index;
          return (
            <Box key={index} flexDirection="column">
              <Text color={selected ? 'cyan' : undefined} dimColor={!selected} bold={selected}>
                {selected ? '❯ ' : '  '}{index < item.options.length ? (question.selectedOptionIds.includes(option.id) ? '[x] ' : '[ ] ') : ''}{option.label}
                {'recommended' in option && option.recommended ? '  推荐' : ''}
              </Text>
              {option.description ? <Text dimColor>      {option.description}</Text> : null}
            </Box>
          );
        })}
      </Box>
      {question.textDraft && <Text dimColor>补充文字：{question.textDraft}</Text>}
      <Text dimColor>↑/↓ 移动 · space/enter 选择 · 确认本题提交 · esc 取消本题</Text>
    </Box>
  );
}
