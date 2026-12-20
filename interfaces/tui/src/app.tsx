import React, { useEffect, useReducer, useRef, useState } from 'react';
import { Box, Text, useApp, useInput, useWindowSize } from 'ink';
import type { Incoming, Outgoing, PermissionPreset } from '@nosis/protocol/internal';
import { BridgeClient } from '@nosis/client';
import { randomUUID } from 'node:crypto';
import { COMMANDS, parseCommand } from './commands.js';
import { Prompt } from './input.js';
import {
  ApprovalPrompt,
  PermissionPrompt,
  PlanView,
  ModelPicker,
  ProviderOverview,
  NavigationPicker,
  StatusBar,
  Transcript,
  UserQuestionPrompt,
} from './renderer.js';
import { initialState, reducer, type State } from './state.js';

export type AppProps = {
  python: string;
  workspace: string;
  configDirectory?: string;
};

type SessionSelection = {
  workspace: string;
  sessionId: string | null;
  channelId: string;
};

const PERMISSION_PRESETS: PermissionPreset[] = [
  'ask_for_approval',
  'workspace_access',
  'full_access',
];

function nextPermissionPreset(
  current: PermissionPreset,
  direction: 1 | -1,
): PermissionPreset {
  const index = PERMISSION_PRESETS.indexOf(current);
  return PERMISSION_PRESETS[
    (index + direction + PERMISSION_PRESETS.length) % PERMISSION_PRESETS.length
  ];
}

/** Keep Windows paths unambiguous on the newline-delimited JSON channel. */
function protocolPath(path: string): string {
  return path.replaceAll('\\', '/');
}

export function App(props: AppProps): React.ReactElement {
  const { exit } = useApp();
  const { rows } = useWindowSize();
  const [state, dispatch] = useReducer(reducer, initialState);
  const [draft, setDraft] = useState('');
  const questionDraft = state.question?.textDraft ?? '';
  const currentQuestion = state.question?.question;
  const [permissionChoice, setPermissionChoice] = useState<PermissionPreset | null>(null);
  const [selection, setSelection] = useState<SessionSelection>(() => ({ workspace: props.workspace, sessionId: null, channelId: randomUUID() }));
  const [settingsMode, setSettingsMode] = useState<'model' | 'provider' | null>(null);
  const [providerIndex, setProviderIndex] = useState<number | null>(null);
  const [modelChoice, setModelChoice] = useState(0);
  const [elapsed, setElapsed] = useState(0);
  const bridgeRef = useRef<BridgeClient<Incoming, Outgoing> | null>(null);
  const activeChannel = useRef(selection.channelId);
  const sessionChannels = useRef(new Set<string>());
  const previousView = useRef<{ channelId: string; state: State } | null>(null);
  const currentState = useRef(state);
  currentState.current = state;
  const steerCounter = useRef(0);
  const startedAt = useRef<number | null>(null);

  /**
   * The TUI owns one resident Bridge; each visited Session keeps its own Runtime channel.
   */
  useEffect(() => {
    sessionChannels.current.clear();
    const client = new BridgeClient<Incoming, Outgoing>({
      command: props.python,
      args: [
        '-m', 'interfaces.bridge',
        ...(props.configDirectory ? ['--config-directory', props.configDirectory] : []),
      ],
      cwd: props.workspace,
      onMessage: (message, channelId) => {
        if (bridgeRef.current !== client || channelId !== activeChannel.current || message.type === 'session_items') return;
        if (message.type === 'session_ready') {
          sessionChannels.current.add(channelId);
          previousView.current = null;
        }
        if (message.type === 'session_open_failed' && previousView.current) {
          const retained = previousView.current;
          previousView.current = null;
          activeChannel.current = retained.channelId;
          dispatch({ type: 'session_restored', state: retained.state });
          client.closeChannel(channelId);
        }
        dispatch({ type: 'message', message });
        if (message.type === 'session_open_failed') {
          client.send({ type: message.error.type === 'SessionInUseError' ? 'list_sessions' : 'list_workspaces' }, activeChannel.current);
        }
      },
      onChannelClosed: (channelId) => {
        sessionChannels.current.delete(channelId);
      },
      onExit: (code) => {
        if (bridgeRef.current !== client) return;
        if (code === 0) exit();
        else dispatch({ type: 'exited', code });
      },
      onProtocolError: (error) => {
        if (bridgeRef.current !== client) return;
        dispatch({
          type: 'message',
          message: {
            type: 'fatal',
            error: { type: 'ProtocolError', message: error.message, details: {} },
          },
        });
      },
      onProcessError: (error) => {
        if (bridgeRef.current !== client) return;
        dispatch({
          type: 'message',
          message: { type: 'fatal', error: { type: 'ProcessError', message: error.message, details: {} } },
        });
      },
    });
    bridgeRef.current = client;
    return () => {
      bridgeRef.current = null;
      client.shutdown();
    };
  }, [props.python, props.workspace, props.configDirectory]);

  useEffect(() => {
    const client = bridgeRef.current;
    if (!client) return;
    if (sessionChannels.current.has(selection.channelId)) {
      client.send({ type: 'session_snapshot' }, selection.channelId);
    } else {
      client.send({
        type: 'open_session',
        workspace: protocolPath(selection.workspace),
        session_id: selection.sessionId,
      }, selection.channelId);
    }
  }, [selection, props.python, props.workspace, props.configDirectory]);

  function send(message: Outgoing): void {
    bridgeRef.current?.send(message, activeChannel.current);
  }

  const busy =
    state.status === 'starting' ||
    state.status === 'streaming' ||
    state.status === 'running' ||
    state.status === 'cancelling';
  const inputBusy = state.status !== 'idle' && state.status !== 'runtime_failed' && state.status !== 'session_unavailable';

  useEffect(() => {
    if (!busy) {
      startedAt.current = null;
      setElapsed(0);
      return;
    }
    if (startedAt.current === null) startedAt.current = Date.now();
    const timer = setInterval(() => {
      if (startedAt.current !== null) {
        setElapsed((Date.now() - startedAt.current) / 1000);
      }
    }, 100);
    return () => clearInterval(timer);
  }, [busy]);

  const answerApproval = (approved: boolean): void => {
    if (!state.approval) return;
    send({
      type: 'approval_response',
      request_id: state.approval.requestId,
      approved,
    });
    dispatch({ type: 'approval_resolved' });
  };

  const answerQuestion = (text = questionDraft): void => {
    if (!state.question || !currentQuestion) return;
    const option_ids = state.question.selectedOptionIds;
    text = text.trim();
    if (!option_ids.length && !text) return;
    const response = { question_id: currentQuestion.id, option_ids, ...(text ? { text } : {}) };
    send({ type: 'user_question_response', request_id: state.question.requestId,
      answer: response });
    dispatch({ type: 'question_resolved' });
  };

  const questionChoiceCount = currentQuestion
    ? currentQuestion.options.length + (currentQuestion.allow_free_text ? 1 : 0) + 1
    : 0;
  const freeTextSelected = Boolean(currentQuestion?.allow_free_text
    && state.question?.selectedIndex === currentQuestion.options.length);

  useEffect(() => {
    if (settingsMode !== 'model' || !state.settings) return;
    const index = state.settings.providers.findIndex((provider) => provider.id === state.model_ref.split('/')[0]);
    setProviderIndex(null);
    setModelChoice(index >= 0 ? index : 0);
  }, [settingsMode, state.model_ref, state.settings]);

  useInput(
    (_input, key) => {
      if (!state.question || !currentQuestion) return;
      if ((key.ctrl && _input === 'c') || key.escape) {
        send({ type: 'user_question_cancel', request_id: state.question.requestId });
        return;
      }
      if (key.upArrow || (key.tab && key.shift)) {
        dispatch({
          type: 'question_choice',
          selectedIndex:
            (state.question.selectedIndex - 1 + questionChoiceCount) % questionChoiceCount,
        });
        return;
      }
      if (key.downArrow || key.tab) {
        dispatch({
          type: 'question_choice',
          selectedIndex: (state.question.selectedIndex + 1) % questionChoiceCount,
        });
        return;
      }
      const option = currentQuestion.options[state.question.selectedIndex];
      if (option && !freeTextSelected && (_input === ' ' || key.return)) {
        dispatch({ type: 'question_toggle', optionId: option.id });
      }
      if (key.return && state.question.selectedIndex === questionChoiceCount - 1) {
        answerQuestion();
      }
    },
    { isActive: state.question !== null },
  );

  // Approval answers are handled here while the text input is unfocused.
  useInput(
    (_input, key) => {
      if (key.leftArrow || key.rightArrow || key.tab) {
        dispatch({
          type: 'approval_choice',
          choice: state.approval?.choice === 'allow' ? 'deny' : 'allow',
        });
        return;
      }
      if (key.return) {
        answerApproval(state.approval?.choice === 'allow');
        return;
      }
      if (key.escape) {
        answerApproval(false);
      }
    },
    { isActive: state.approval !== null },
  );

  useInput(
    (_input, key) => {
      if (key.upArrow || key.leftArrow) {
        setPermissionChoice((current) => current === null ? current : nextPermissionPreset(current, -1));
        return;
      }
      if (key.downArrow || key.rightArrow || key.tab) {
        setPermissionChoice((current) => current === null ? current : nextPermissionPreset(current, 1));
        return;
      }
      if (key.return && permissionChoice) {
        send({ type: 'permission_set', preset: permissionChoice });
        setPermissionChoice(null);
        return;
      }
      if (key.escape) setPermissionChoice(null);
    },
    { isActive: permissionChoice !== null },
  );

  const openSession = (workspace: string, sessionId: string | null): void => {
    const current = currentState.current;
    if (current.sessionId !== null) {
      previousView.current = { channelId: activeChannel.current, state: current };
    } else {
      bridgeRef.current?.closeChannel(activeChannel.current);
    }
    const channelId = sessionId ?? randomUUID();
    activeChannel.current = channelId;
    dispatch({ type: 'session_opening' });
    setSelection({ workspace, sessionId, channelId });
  };

  useInput(
    (_input, key) => {
      const picker = state.picker;
      if (picker === null) return;
      if (key.escape) {
        dispatch({ type: 'picker_closed' });
        return;
      }
      if (!picker.list?.length) return;
      if (key.upArrow || (key.tab && key.shift)) {
        dispatch({
          type: 'picker_choice',
          selectedIndex:
            (picker.selectedIndex - 1 + picker.list.length) % picker.list.length,
        });
        return;
      }
      if (key.downArrow || key.tab) {
        dispatch({
          type: 'picker_choice',
          selectedIndex: (picker.selectedIndex + 1) % picker.list.length,
        });
        return;
      }
      if (key.return) {
        if (picker.kind === 'workspaces') {
          const workspace = picker.list[picker.selectedIndex];
          if (workspace) openSession(workspace, null);
        } else {
          const session = picker.list[picker.selectedIndex];
          if (session) openSession(state.workspace || selection.workspace, session.session_id);
        }
      }
    },
    { isActive: state.picker !== null },
  );

  useInput(
    (_input, key) => {
      if (!settingsMode || !state.settings) return;
      if (settingsMode === 'model' && providerIndex !== null && (key.escape || key.leftArrow)) {
        setModelChoice(providerIndex);
        setProviderIndex(null);
        return;
      }
      if (key.escape) {
        setSettingsMode(null);
        dispatch({ type: 'settings_closed' });
        return;
      }
      const providers = state.settings.providers;
      if (settingsMode !== 'model' || !providers.length) return;
      const provider = providerIndex === null ? null : providers[providerIndex];
      const aliases = provider ? Object.keys(provider.models) : [];
      const count = provider ? aliases.length : providers.length;
      if (key.upArrow || (key.tab && key.shift)) {
        setModelChoice((index) => (index - 1 + count) % count);
      } else if (key.downArrow || key.tab) {
        setModelChoice((index) => (index + 1) % count);
      } else if (!provider && (key.return || key.rightArrow)) {
        const selected = providers[modelChoice];
        const index = Object.keys(selected.models).findIndex((alias) => `${selected.id}/${alias}` === state.model_ref);
        setProviderIndex(modelChoice);
        setModelChoice(Math.max(0, index));
      } else if (provider && key.return) {
        send({ type: 'model_set', model_ref: `${provider.id}/${aliases[modelChoice]}` });
        setSettingsMode(null);
        dispatch({ type: 'settings_closed' });
      }
    },
    { isActive: settingsMode !== null && state.settings !== null },
  );

  // Global keys. Ink delivers Ctrl+C as input, so cancelling is explicit.
  useInput(
    (input, key) => {
      if (key.ctrl && input === 'c') {
        if (busy) {
          if (state.turnId) bridgeRef.current?.cancel(state.turnId, activeChannel.current);
          dispatch({ type: 'cancelling' });
        } else if (draft === '') {
          exit();
        } else {
          setDraft('');
        }
        return;
      }

      if (key.escape) {
        if (busy) {
          if (state.turnId) bridgeRef.current?.cancel(state.turnId, activeChannel.current);
          dispatch({ type: 'cancelling' });
        } else {
          setDraft('');
        }
        return;
      }

      if (key.ctrl && input === 'd' && !busy && draft === '') exit();
    },
    {
      isActive:
        state.approval === null && state.question === null && permissionChoice === null
        && state.picker === null && settingsMode === null,
    },
  );

  const submit = (value: string): void => {
    const text = value.trim();
    if (text === '') return;
    // runtime_state is the synchronization barrier. Keep the draft editable
    // while the Session opens, but do not let a command overtake its initial
    // execution snapshot and then get reset back to idle by that snapshot.
    if (state.status === 'opening') return;
    if (state.status === 'session_unavailable' && text !== '/sessions' && text !== '/workspaces') return;
    const parsed = parseCommand(text);
    if ((parsed?.command.name === '/sessions' || parsed?.command.name === '/workspaces') && inputBusy) return;
    if (parsed?.command.name === '/refresh' && inputBusy) return;
    if (!parsed && busy && state.turnId === null) return;
    setDraft('');
    // Commands are answered by the TUI, so the agent never sees them.
    if (parsed) {
      if (parsed.command.name === '/permissions') setPermissionChoice(state.permissionPreset);
      else if (parsed.command.name === '/sessions') {
        send({ type: 'list_sessions' });
        dispatch({ type: 'picker_opened', kind: 'sessions' });
      } else if (parsed.command.name === '/workspaces') {
        send({ type: 'list_workspaces' });
        dispatch({ type: 'picker_opened', kind: 'workspaces' });
      } else if (parsed.command.name === '/model') {
        if (busy) return;
        setSettingsMode('model');
        setModelChoice(0);
        send({ type: 'settings_get' });
      } else if (parsed.command.name === '/provider') {
        setSettingsMode('provider');
        send({ type: 'settings_get' });
      } else if (parsed.command.name === '/refresh') {
        dispatch({ type: 'refresh_submitted' });
        send({ type: 'runtime_refresh' });
      }
      return;
    }
    if (busy && state.turnId !== null) {
      steerCounter.current += 1;
      dispatch({ type: 'steer_submitted' });
      send({
        type: 'user_steer',
        turn_id: state.turnId,
        steer_id: `steer-${steerCounter.current}`,
        text,
      });
      return;
    }
    sendTurn(text);
  };

  const sendTurn = (text: string): void => {
    const turnId = randomUUID();
    dispatch({ type: 'submit', turnId, text });
    send({ type: 'user_turn', turn_id: turnId, text });
  };

  return (
    <Box height={Math.max(1, rows - 1)} flexDirection="column">
      <Box flexGrow={1} flexShrink={1} flexDirection="column" overflowY="hidden">
        {state.status !== 'opening' && state.entries.length === 0 ? (
          <Box flexShrink={0}>
            <Text dimColor>Nosis · {state.workspace}</Text>
          </Box>
        ) : null}

        <Transcript state={state} />

        {state.plan ? <PlanView plan={state.plan} /> : null}

        {state.approval ? (
          <Box flexShrink={0}>
            <ApprovalPrompt command={state.approval.command} kind={state.approval.kind} choice={state.approval.choice} />
          </Box>
        ) : null}
        {state.question ? (
          <Box flexShrink={0}>
            <UserQuestionPrompt question={state.question} />
          </Box>
        ) : null}
        {permissionChoice ? (
          <Box flexShrink={0}>
            <PermissionPrompt selected={permissionChoice} />
          </Box>
        ) : null}
        {state.picker ? (
          <Box flexShrink={0}>
            <NavigationPicker picker={state.picker} />
          </Box>
        ) : null}
        {settingsMode === 'model' && state.settings ? <Box flexShrink={0}><ModelPicker settings={state.settings} current={state.model_ref} providerIndex={providerIndex} selectedIndex={modelChoice} /></Box> : null}
        {settingsMode === 'provider' && state.settings ? <Box flexShrink={0}><ProviderOverview settings={state.settings} /></Box> : null}
        {settingsMode && !state.settings ? <Box flexShrink={0} marginTop={1}><Text dimColor>Loading configuration…</Text></Box> : null}
      </Box>

      {state.status === 'fatal' ? (
        <Box flexShrink={0} marginTop={1}>
          <Text dimColor>Press Ctrl+C to exit.</Text>
        </Box>
      ) : permissionChoice || state.picker || settingsMode ? null : state.question && freeTextSelected ? (
        <Prompt
          value={questionDraft}
          onChange={(text) => dispatch({ type: 'question_text', text })}
          onSubmit={(value) => {
            answerQuestion(value);
          }}
          focus
          busy={false}
          docked
          placeholder="补充文字或自定义答案…"
        />
      ) : state.question ? null : (
        <Prompt
          value={draft}
          onChange={setDraft}
          onSubmit={submit}
          focus={state.approval === null && permissionChoice === null && state.picker === null && settingsMode === null}
          busy={inputBusy}
          docked
          commands={state.status === 'session_unavailable' ? COMMANDS.filter((command) => command.name === '/sessions' || command.name === '/workspaces') : COMMANDS}
          placeholder={inputBusy ? 'steer the current turn…' : undefined}
        />
      )}

      <StatusBar state={state} elapsed={elapsed} />
    </Box>
  );
}
