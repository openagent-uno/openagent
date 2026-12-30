import assert from 'node:assert/strict';
import test from 'node:test';
import { protectAssistantRows, protectAssistantText } from '../assistant-privacy.ts';
import { placeSharedTools } from '../shared-transcript.ts';

const sample = 'DemoOnly!42';
const assistant = (id, text) => ({ id, text, role: 'assistant', timestamp: 0, providerRunId: 'run' });
const part = text => ({ kind: 'text', text });

test('an unfinished quoted value is hidden on every streaming prefix, including after reload', () => {
  for (const [start, end] of [
    ['Ho trovato la password (\x60', '\x60) per il test.'],
    ['La **password** (\x60', '\x60).'],
    ['**Password:** \x60', '\x60'],
    ['\x60password\x60: \x60', '\x60'],
    ['**Password**: **', '**'],
    ['Password: **\x60', '\x60**'],
    ['password = "', '"'],
    ['password is “', '”'],
    ['La password è \x60', '\x60'],
    ['Password: ', ''],
    ['Passphrase: ', ''],
    ['API key = ', ''],
  ]) {
    for (let i = 1; i <= sample.length; i++) {
      const value = sample.slice(0, i);
      const input = { ...assistant('a', start + value), streaming: true };
      assert.equal(protectAssistantRows([input])[0].text, start + '••••••');
      assert.equal(input.text, start + value);
    }
    const original = start + sample + end;
    assert.equal(protectAssistantText(original), start + '••••••' + end);
    assert.equal(protectAssistantText(protectAssistantText(original)), start + '••••••' + end);
  }
});

test('sparse interrupted history, parts and copy preserve tool order without exposing the value', () => {
  const opening = '🗂 Password (\x60';
  const full = opening + sample + '\x60).';
  const attachment = { kind: 'attachment', attachment: { id: 'media' } };
  const question = { ...assistant('q', full), role: 'user', parts: [part(full)] };
  const reply = { ...assistant('a', full), parts: [part(opening), part(sample), part('\x60).'), attachment] };
  const tool = { id: 'lookup', role: 'tool', text: '', providerRunId: 'run', timestamp: 0,
    toolPosition: { messageId: reply.id, afterText: Array.from(opening).length + 4, order: 0 } };
  const transcript = [question, reply, tool];
  const before = structuredClone(transcript);
  const placed = protectAssistantRows(placeSharedTools(transcript));
  assert.deepEqual(placed.map(row => row.role), ['user', 'assistant', 'tool', 'assistant']);
  assert.equal(placed[0], question);
  assert.equal(placed[2], tool);
  for (const row of [placed[1], placed[3]]) {
    assert.match(row.text, /••••••/);
    assert.equal(row.parts.filter(p => p.kind === 'text').map(p => p.text).join(''), row.text);
  }
  assert.equal(placed.at(-1).parts.at(-1), attachment);
  assert.equal(protectAssistantRows(transcript)[1].text, opening + '••••••\x60).');
  assert.deepEqual(transcript, before);
  const anchored = [{ ...question, transcriptAfter: [
    { ...assistant('a1', opening), durableStatus: 'complete', completeness: 'partial' },
    tool, { ...assistant('a2', sample + '\x60)'), durableStatus: 'interrupted' },
  ] }];
  const rows = protectAssistantRows(placeSharedTools(anchored));
  assert.equal(rows.at(-1).text, '••••••\x60)');
  assert.equal(rows.at(-1).durableStatus, 'interrupted');
});

test('discussion, placeholders, code fences and unrelated turns stay intact', () => {
  const code = ['\x60\x60\x60js', 'const password = "' + sample + '"', '\x60\x60\x60'].join('\n');
  const text = ['La password è scaduta. Password reset is **important**.',
    'The password **must** be changed. Use process.env.PASSWORD.',
    'The password\'s expiry. The word "password" and the \x60password\x60 field.',
    'password: ${EXAMPLE}', 'password: <placeholder>', code, code.replaceAll('\x60', '~')].join('\n');
  assert.equal(protectAssistantText(text), text);
  const prefix = assistant('prefix', 'password: \x60');
  const next = { ...assistant('other', 'ordinary text'), providerRunId: 'next' };
  const rows = [prefix, next];
  assert.equal(protectAssistantRows(rows), rows);
});

test('rendered text parts can carry a disclosure absent from the message fallback', () => {
  const raw = { ...assistant('a', 'Fallback'), parts: [part('Pass'), part('word: '), part(sample)] };
  const [message] = protectAssistantRows([raw]);
  assert.equal(message.text, raw.text);
  assert.equal(message.parts.map(p => p.text).join(''), 'Password: ••••••');
  assert.equal(raw.parts.at(-1).text, sample);
});

test('private headers stop assistant replay across rows, ordered parts and tools', () => {
  for (const header of ['<OpenAgent-turn-context>', '<session-id>', 'Private procedure for this task only.', 'Personal defaults for this user only.']) {
    const source = 'Visible ' + header + 'fixture-only-value';
    for (let i = 0; i <= source.length; i++) {
      const first = source.slice(0, i);
      const last = source.slice(i);
      const rows = [
        { ...assistant('a', first), parts: [part(first)] },
        { id: 'tool', role: 'tool', text: 'progress' },
        { ...assistant('b', last), parts: [part(last)] },
        { id: 'user', role: 'user', text: 'unchanged' },
        assistant('c', 'next answer'),
      ];
      const safe = protectAssistantRows(rows);
      assert.ok(!JSON.stringify(safe).includes('fixture-only-value'));
      assert.ok(!(safe[0].text + safe[2].text).includes(header));
      assert.equal(safe[1], rows[1]);
      assert.equal(safe[3], rows[3]);
      assert.equal(safe[4], rows[4]);
    }
  }
  assert.ok(!protectAssistantText('password: sample <openagent-turn-').includes('sample'));
  assert.equal(protectAssistantText('Hello <strong>there</strong>'), 'Hello <strong>there</strong>');
});
