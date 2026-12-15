import { afterEach, describe, expect, it } from 'vitest';
import React from 'react';
import { cleanup, render } from 'ink-testing-library';
import { Prompt, caretPoint, caretPosition } from '../src/input.js';

const wait = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));
afterEach(cleanup);

const COMMANDS = [
  { name: '/permissions', description: 'Choose permissions' },
  { name: '/model', description: 'Switch model' },
];

function lineContaining(frame: string | undefined, text: string): number {
  return (frame ?? '').split('\n').findIndex((line) => line.includes(text));
}

/** Drives Prompt as a controlled input, recording what it submits. */
function renderPrompt(commands?: { name: string; description: string }[]) {
  const submits: string[] = [];
  let value = '';

  function Harness(): React.ReactElement {
    const [draft, setDraft] = React.useState('');
    value = draft;
    return (
      <Prompt
        value={draft}
        onChange={setDraft}
        onSubmit={(text) => {
          submits.push(text);
          setDraft('');
        }}
        focus
        busy={false}
        commands={commands}
      />
    );
  }

  const instance = render(<Harness />);
  return { ...instance, submits, draft: () => value };
}

/** Ink needs a tick to attach stdin and flush the resulting render. */
async function type(stdin: { write: (data: string) => void }, data: string) {
  stdin.write(data);
  await wait(40);
}

describe('Prompt newlines', () => {
  it('submits on plain Enter', async () => {
    const { stdin, submits, draft } = renderPrompt();
    await wait(40);
    await type(stdin, 'hello');
    await type(stdin, '\r');

    expect(submits).toEqual(['hello']);
    expect(draft()).toBe('');
  });

  it.each(['\n', '\u001B[13;2u'])('inserts and renders a newline with %j without submitting', async (key) => {
    const { stdin, submits, draft, lastFrame } = renderPrompt();
    await wait(40);
    await type(stdin, 'first');
    await type(stdin, key);

    const lines = (lastFrame() ?? '').split('\n');
    const firstLine = lines.findIndex((line) => line.includes('first'));
    const rules = lines
      .map((line, index) => (line.includes('─') ? index : -1))
      .filter((index) => index >= 0);
    expect(rules).toHaveLength(2);
    expect(rules[1]).toBe(firstLine + 2);

    await type(stdin, 'second');

    expect(submits).toEqual([]);
    expect(draft()).toBe('first\nsecond');
    const frame = lastFrame() ?? '';
    expect(frame).toContain('first');
    expect(frame).toContain('second');
    expect(frame.split('\n').filter((line) => line.includes('─')).length).toBe(2);
  });
});

describe('Prompt editing', () => {
  it.each([
    ['newline', 'ab', '\u001B[13;2u', 'a\nb'],
    ['text', 'ac', 'b', 'abc'],
    ['backspace', 'abc', '\u007F', 'ac'],
  ])('edits %s at the caret', async (_label, initial, key, expected) => {
    const { stdin, draft } = renderPrompt();
    await wait(40);
    await type(stdin, initial);
    await type(stdin, '\u001B[D');
    await type(stdin, key);
    expect(draft()).toBe(expected);
  });

  it('keeps wide CJK text intact', async () => {
    const { stdin, draft, lastFrame } = renderPrompt();
    await wait(40);
    await type(stdin, '你好');

    expect(draft()).toBe('你好');
    expect(lastFrame() ?? '').toContain('你好');
  });
});

describe('caretPoint', () => {
  it('measures CJK as two columns so the cursor tracks the glyphs', () => {
    expect(caretPoint('你好', 2)).toEqual({ column: 4, row: 0 });
    expect(caretPoint('ab', 2)).toEqual({ column: 2, row: 0 });
  });

  it('reports the column within the caret row for multiline drafts', () => {
    expect(caretPoint('ab\ncd', 4)).toEqual({ column: 1, row: 1 });
    expect(caretPoint('ab\ncd', 3)).toEqual({ column: 0, row: 1 });
  });
});

describe('caretPosition', () => {
  it('anchors a docked multiline caret to the stable bottom edge', () => {
    const caret = { column: 0, row: 1 };

    expect(
      caretPosition({
        metrics: { left: 0, top: 20, height: 3 },
        caret,
        lineCount: 2,
        docked: true,
      }),
    ).toEqual({ x: 1, y: 21 });
    expect(
      caretPosition({
        metrics: { left: 0, top: 19, height: 4 },
        caret,
        lineCount: 2,
        docked: true,
      }),
    ).toEqual({ x: 1, y: 21 });
  });
});

describe('Prompt placeholder', () => {
  it('shows the placeholder only when the draft is empty', async () => {
    const { lastFrame, rerender } = render(
      <Prompt value="" onChange={() => {}} onSubmit={() => {}} focus busy={false} />,
    );
    await wait(60);
    expect(lastFrame() ?? '').toContain('ask anything');

    rerender(<Prompt value="" onChange={() => {}} onSubmit={() => {}} focus busy />);
    await wait(60);
    expect(lastFrame() ?? '').toContain('steer the current turn');

    rerender(<Prompt value="typed" onChange={() => {}} onSubmit={() => {}} focus busy={false} />);
    await wait(60);
    const frame = lastFrame() ?? '';
    expect(frame).toContain('typed');
    expect(frame).not.toContain('ask anything');
  });
});

describe('Prompt command menu', () => {
  it('lists the commands above the input box after a slash', async () => {
    const { stdin, lastFrame } = renderPrompt(COMMANDS);
    await wait(40);
    await type(stdin, '/');

    const frame = lastFrame() ?? '';
    expect(frame).toContain('❯ /permissions');
    expect(frame).toContain('Choose permissions');
    expect(frame).toContain('/model');

    const menuLine = lineContaining(frame, 'Choose permissions');
    const ruleLine = frame.split('\n').findIndex((line) => line.includes('─'));
    expect(menuLine).toBeLessThan(ruleLine);
  });

  it('narrows the menu to the name being typed', async () => {
    const { stdin, lastFrame } = renderPrompt(COMMANDS);
    await wait(40);
    await type(stdin, '/m');

    const frame = lastFrame() ?? '';
    expect(frame).toContain('❯ /model');
    expect(frame).not.toContain('/permissions');
  });

  it('wraps the highlight with the arrow keys and runs the highlighted command', async () => {
    const { stdin, lastFrame, submits } = renderPrompt(COMMANDS);
    await wait(40);
    await type(stdin, '/');

    await type(stdin, '\u001B[A'); // up from the first command wraps to the last
    expect(lastFrame()).toContain('❯ /model');
    await type(stdin, '\u001B[B'); // down from the last wraps back
    expect(lastFrame()).toContain('❯ /permissions');
    await type(stdin, '\u001B[B');
    expect(lastFrame()).toContain('❯ /model');

    await type(stdin, '\r');
    expect(submits).toEqual(['/model']);
  });

  it('returns the highlight to the first match when the name grows', async () => {
    const { stdin, lastFrame } = renderPrompt(COMMANDS);
    await wait(40);
    await type(stdin, '/');
    await type(stdin, '\u001B[B');
    expect(lastFrame()).toContain('❯ /model');

    await type(stdin, 'p');
    expect(lastFrame()).toContain('❯ /permissions');
  });

  it('closes the menu once the name is followed by an argument', async () => {
    const { stdin, lastFrame, submits } = renderPrompt(COMMANDS);
    await wait(40);
    await type(stdin, '/model gpt');

    expect(lastFrame()).not.toContain('Switch model');
    await type(stdin, '\r');
    expect(submits).toEqual(['/model gpt']);
  });

  it('sends an unmatched slash draft instead of running a command', async () => {
    const { stdin, lastFrame, submits } = renderPrompt(COMMANDS);
    await wait(40);
    await type(stdin, '/unknown');

    expect(lastFrame()).not.toContain('/permissions');
    await type(stdin, '\r');
    expect(submits).toEqual(['/unknown']);
  });

  it('offers no commands when the prompt does not own the keyboard', async () => {
    const { lastFrame } = render(
      <Prompt value="/" onChange={() => {}} onSubmit={() => {}} focus={false} busy={false} commands={COMMANDS} />,
    );
    await wait(60);

    expect(lastFrame()).not.toContain('/permissions');
  });
});
