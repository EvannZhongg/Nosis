import { initialRuntimeState, type Incoming, type Outgoing, type RuntimeState, type UserQuestion } from '@nosis/protocol';
import type { Incoming as HostIncoming, Outgoing as HostOutgoing } from '@nosis/protocol/internal';
// @ts-expect-error Configuration editor schemas are not public exports.
import type { SettingsSnapshot } from '@nosis/protocol';

const initial: RuntimeState = initialRuntimeState();
const open: Outgoing = { type: 'open_session', workspace: '/workspace', session_id: null };
// @ts-expect-error GUI attachment ownership is not a stdio command field.
const attachment: Outgoing = { ...open, attachment_id: 'page' };
// @ts-expect-error First-party settings commands are not public commands.
const settings: Outgoing = { type: 'settings_get' };
// @ts-expect-error GUI notifications are not Bridge process events.
const replaced: Incoming = { type: 'attachment_replaced', phase: 'idle', event_sequence: 1 };

const combinedAnswer: Outgoing = { type: 'user_question_response', request_id: 'job:1',
  answer: { question_id: 'q1', option_ids: ['a'], text: 'additional details' } };
const question: UserQuestion = { type: 'user_question', request_id: 'job:1', job_id: 'job', turn_id: 'turn',
  question: { id: 'q1', question: 'Choice?', multiple: false, allow_free_text: false, options: [{ id: 'a', label: 'A' }] },
  progress: { current: 2, total: 3 } };
// @ts-expect-error The current question is an object, not a single-item array.
const arrayQuestion: UserQuestion = { ...question, question: [question.question] };
const cancelQuestion: Outgoing = { type: 'user_question_cancel', request_id: 'job:1' };

const hostOpen: HostOutgoing = { ...open, attachment_id: 'page' };
const hostReplaced: HostIncoming = { type: 'attachment_replaced', phase: 'idle' };
function inspect(message: Incoming): void {
  void message.replayed;
  // @ts-expect-error Resume cursors are internal to the host.
  void message.resume_after;
  if (message.type === 'assistant_delta') console.log(message.text);
  if (message.type === 'session_ready') {
    const major: 11 = message.protocol_version;
    console.log(major);
  }
}
void [initial, open, attachment, settings, replaced, hostOpen, hostReplaced, inspect, combinedAnswer, cancelQuestion, question, arrayQuestion];
