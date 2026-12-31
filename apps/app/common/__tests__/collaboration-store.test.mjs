import assert from 'node:assert/strict';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { build } from '../../desktop/node_modules/esbuild/lib/main.js';

const root = fileURLToPath(new URL('../..', import.meta.url));
const bundle = await build({
  absWorkingDir: root, bundle: true, write: false, platform: 'node', format: 'esm',
  stdin: { contents: `export { useChat, watchLateReplies, sendTypedChat, retryTypedChat } from './universal/stores/chat';
    export { bindShared, observeShared } from './universal/stores/collaboration';
    export { setOutboxAccount, rememberInterrupted, reconcileInterrupted, clearInterruptedAccount } from './universal/stores/interruptedSends';
    export { CollaborationClient } from './universal/services/collaboration';
    export { OpenAgentWS } from './universal/services/ws';
    export { hasTerminalReply, placeSharedTools } from './common/shared-transcript';`, resolveDir: root },
  nodePaths: [root + '/universal/node_modules', root + '/desktop/node_modules'],
  plugins: [{ name: 'api-fixture', setup(api) {
    api.onResolve({ filter: /^\.\.\/services\/api$/ }, () => ({ path: 'api', namespace: 'fixture' }));
    api.onLoad({ filter: /^api$/, namespace: 'fixture' }, () => ({ contents: `
      export const deleteSession = async () => {};
      export const fetchSessionRuns = (...args) => globalThis.__sharedHistory(...args);
      export const listSessionMessages = (...args) => globalThis.__sharedPage(...args);
      export const getSessionContext = async () => ({});
      export const getSessionModelPin = async () => ({});
      export const runMsgToChat = message => message;
      export const updateSessionMetadata = async () => ({});
    ` }));
  } }],
});
const { useChat, watchLateReplies, sendTypedChat, retryTypedChat, OpenAgentWS, hasTerminalReply, placeSharedTools, bindShared, observeShared, CollaborationClient, setOutboxAccount, rememberInterrupted,
  reconcileInterrupted, clearInterruptedAccount } = await import(
  'data:text/javascript;base64,' + Buffer.from(bundle.outputFiles[0].text).toString('base64'));
class Socket {
  readyState = 1;
  send() {}
  close() { this.readyState = 3; this.onclose?.({}); }
  receive(frame) { this.onmessage?.({ data: JSON.stringify(frame) }); }
}
const message = text => ({ id: 'reply', role: 'assistant', text, timestamp: 1 });
const snapshot = (revision, active = true, text = 'Secret') => ({
  type: 'shared_state', session_id: 'chat', revision,
  turns: [{ id: 'turn', runId: 'request', active, startedAt: 1, messages: [message(text)] }],
});
function setup(t) {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  globalThis.__sharedHistory = async () => [];
  globalThis.__sharedPage = async sessionId => ({ session_id: sessionId, messages: [] });
  useChat.getState().clearAll();
  useChat.setState({ sessions: [{ id: 'chat', title: 'Chat', messages: [], isProcessing: false }], sessionHistoryMode: 'legacy' });
  const sockets = [];
  const client = new CollaborationClient('http://localhost', () => { const ws = new Socket(); sockets.push(ws); return ws; });
  client.commands = async () => ({ session_id: 'chat', revision: 0, turns: [] });
  const unbind = bindShared(client), release = observeShared(['chat'], { kind: 'session', id: 'chat' });
  sockets[0].receive({ type: 'auth_ok', shared: true });
  t.after(() => { client.dispose(); release(); unbind(); useChat.getState().clearAll(); });
  return { client, sockets, texts: () => useChat.getState().sessions.find(s => s.id === 'chat')?.messages.map(m => m.text) ?? [] };
}
const flush = async () => { for (let i = 0; i < 10; i++) await Promise.resolve(); };

function tabStorage(t) {
  const stored = new Map();
  const previous = Object.getOwnPropertyDescriptor(globalThis, 'sessionStorage');
  Object.defineProperty(globalThis, 'sessionStorage', { configurable: true, value: {
    getItem: key => stored.get(key), setItem: (key, value) => stored.set(key, value), removeItem: key => stored.delete(key),
  } });
  t.after(() => {
    if (previous) Object.defineProperty(globalThis, 'sessionStorage', previous);
    else delete globalThis.sessionStorage;
  });
  return stored;
}

test('reloading a local draft remembers only its ID for the same account until creation or logout', t => {
  setup(t);
  const stored = tabStorage(t);
  setOutboxAccount('owner');
  t.after(() => { clearInterruptedAccount('owner'); setOutboxAccount(null); });
  const state = useChat.getState();
  const id = state.createSession();
  state.setDraftInput(id, 'unsent content');
  assert.deepEqual([...stored.values()], [JSON.stringify([id])]);
  const reopen = owner => {
    state.clearAll();
    setOutboxAccount(owner);
    state.setActiveSession(id);
    return !!useChat.getState().sessions.find(s => s.id === id).localDraft;
  };
  assert.equal(reopen('other'), false);
  assert.equal(reopen('owner'), true);
  state.hydrateFromServer([{ session_id: id, title: 'Confirmed' }]);
  assert.equal(reopen('owner'), false);
  state.createSession();
  clearInterruptedAccount('owner');
  assert.equal(stored.size, 0);
});

test('only the owning account and session recover interrupted text and CAS references until revocation or logout', t => {
  const { sockets } = setup(t);
  const stored = tabStorage(t);
  const input = { id: 'request', role: 'user', text: 'My sample', timestamp: 18, delivery: 'failed', retryable: true,
    attachments: [{ type: 'file', filename: 'sample.txt', artifact_id: 'art_sample', path: '/internal/only', data: 'raw-bytes' }] };
  const restored = id => reconcileInterrupted({ id, messages: [] }, []) ?? [];
  setOutboxAccount('owner');
  t.after(() => { clearInterruptedAccount('owner'); setOutboxAccount(null); });
  rememberInterrupted('chat', input);
  assert.equal(restored('other').length, 0);
  assert.deepEqual(restored('chat')[0].attachments, [{ type: 'file', filename: 'sample.txt', artifact_id: 'art_sample' }]);
  assert.doesNotMatch([...stored.values()].join(''), /internal|raw-bytes/);
  setOutboxAccount('other');
  assert.deepEqual(restored('chat'), []);
  setOutboxAccount('owner');
  sockets[0].receive({ type: 'shared_state', session_id: 'chat', revision: 1, turns: [] });
  assert.equal(useChat.getState().sessions[0].outbound[0].id, 'request');
  sockets[0].receive({ type: 'shared_revoked', session_id: 'chat' });
  assert.deepEqual(restored('chat'), []);
  assert.equal(stored.size, 0);
  rememberInterrupted('other', input);
  clearInterruptedAccount('owner');
  assert.deepEqual(restored('other'), []);
  assert.equal(stored.size, 0);
});

test('a shared run acknowledgement retires a local draft, but an empty observation does not', async t => {
  const { sockets } = setup(t);
  useChat.setState(s => ({ sessions: s.sessions.map(session => ({ ...session, localDraft: true })) }));
  sockets[0].receive({ type: 'shared_state', session_id: 'chat', revision: 0, turns: [] });
  await flush();
  assert.equal(useChat.getState().sessions[0].localDraft, true);
  sockets[0].receive(snapshot(1, true, 'Accepted run'));
  assert.equal(useChat.getState().sessions[0].localDraft, false);
});

test('native live frames and canonical history also retire the local draft', async t => {
  setup(t);
  useChat.setState(s => ({ sessions: s.sessions.map(session => ({ ...session, localDraft: true })) }));
  useChat.getState().applyLiveState('chat', [{ type: 'delta', session_id: 'chat', text: 'Native reply' }], true);
  assert.equal(useChat.getState().sessions[0].localDraft, false);
  useChat.setState(s => ({ sessions: s.sessions.map(session => ({ ...session, localDraft: true, isProcessing: false })) }));
  globalThis.__sharedHistory = async () => [message('Durable reply')];
  await useChat.getState().reconcileSession('chat');
  assert.equal(useChat.getState().sessions[0].localDraft, false);
});

test('revocation after a disconnect clears the retained transcript', t => {
  const { sockets, texts } = setup(t);
  sockets[0].receive(snapshot(1));
  sockets[0].close();
  assert.deepEqual(texts(), ['Secret']);
  t.mock.timers.tick(250);
  sockets[1].receive({ type: 'auth_ok', shared: true });
  sockets[1].receive({ type: 'shared_revoked', session_id: 'chat' });
  assert.deepEqual(texts(), []);
});

test('logout after disconnect clears the retained transcript', t => {
  const { client, sockets, texts } = setup(t);
  sockets[0].receive(snapshot(1)); sockets[0].close(); client.dispose();
  assert.deepEqual(texts(), []);
});

test('history begun before revocation cannot restore a revoked transcript', async t => {
  const { sockets, texts } = setup(t);
  let resolve;
  globalThis.__sharedHistory = () => new Promise(done => { resolve = done; });
  sockets[0].receive(snapshot(1, false));
  assert.equal(typeof resolve, 'function');
  sockets[0].receive({ type: 'shared_revoked', session_id: 'chat' });
  assert.deepEqual(texts(), []);
  resolve([message('Old private history')]);
  await flush();
  assert.deepEqual(texts(), []);
});

test('regrant cannot accept a history response from the previous grant', async t => {
  const { sockets, texts } = setup(t);
  let resolve;
  globalThis.__sharedHistory = () => new Promise(done => { resolve = done; });
  sockets[0].receive(snapshot(1, false));
  sockets[0].receive({ type: 'shared_revoked', session_id: 'chat' });
  globalThis.__sharedHistory = async () => [];
  sockets[0].receive(snapshot(2, false, 'Fresh'));
  resolve([message('Old private history')]);
  await flush();
  assert.deepEqual(texts(), ['Fresh']);
});

test('account reset fences in-flight reads even when the new account has the same session id', async t => {
  const { texts } = setup(t);
  let resolve;
  globalThis.__sharedHistory = () => new Promise(done => { resolve = done; });
  const pending = useChat.getState().reconcileSession('chat');
  useChat.getState().clearAll();
  useChat.setState({ sessions: [{ id: 'chat', title: 'Other account', messages: [], isProcessing: false }] });
  resolve([message('Previous account')]);
  await pending;
  assert.deepEqual(texts(), []);
});

for (const loader of ['focus', 'hydrate']) {
  test(`${loader} history cannot apply after revocation before the first snapshot`, async t => {
    const { sockets, texts } = setup(t);
    let resolve;
    globalThis.__sharedHistory = () => new Promise(done => { resolve = done; });
    if (loader === 'focus') {
      useChat.setState({ sessionsHydrated: true });
      useChat.getState().setActiveSession('chat');
    } else {
      useChat.setState({ sessions: [], activeSessionId: null });
      useChat.getState().hydrateFromServer([{ session_id: 'chat', title: 'Chat' }]);
    }
    assert.equal(typeof resolve, 'function');
    sockets[0].receive({ type: 'shared_revoked', session_id: 'chat' });
    resolve([message('Old history')]);
    await flush();
    assert.deepEqual(texts(), []);
    assert.equal(useChat.getState().sessions[0].accessRevoked, true);
    useChat.getState().handleServerMessage({ type: 'delta', session_id: 'chat', text: 'late frame' });
    assert.deepEqual(texts(), []);
  });
}

test('revocation clears pagination and rejects a page started under the old grant', async t => {
  const { sockets, texts } = setup(t);
  let resolve;
  globalThis.__sharedPage = () => new Promise(done => { resolve = done; });
  useChat.setState({ sessionHistoryMode: 'v2', sessions: [{ id: 'chat', title: 'Chat', isProcessing: false,
    messages: [message('Current')], messageWindow: { beforeCursor: 'older', hasMoreBefore: true } }] });
  const pending = useChat.getState().loadEarlierMessages('chat');
  sockets[0].receive({ type: 'shared_revoked', session_id: 'chat' });
  assert.equal(useChat.getState().sessions[0].messageWindow, undefined);
  resolve({ session_id: 'chat', messages: [{ id: 'old', role: 'assistant', text: 'Old page', author: { kind: 'agent' }, created_at: '2026-01-01' }] });
  await pending;
  assert.deepEqual(texts(), []);
});

test('a late history update repairs an earlier closed turn behind a later failure', t => checkLateReply(t, false));
test('a late history update replaces an interrupted partial answer', t => checkLateReply(t, true));

async function checkLateReply(t, partial) {
  const { client, sockets, texts } = setup(t);
  useChat.setState({ sessionHistoryMode: 'v2', activeSessionId: 'chat' });
  const observer = watchLateReplies();
  t.after(observer.dispose);
  client.onResource = observer.onResource;
  const updated = id => sockets[0].receive({ type: 'resource_event', resource: 'session', action: 'updated', id });
  const row = (id, run, ordinal, role, text, time) => ({ id, run_id: run, ordinal, role, text,
    status: 'complete', author: { kind: role === 'user' ? 'user' : 'agent' },
    created_at: new Date(time * 1000).toISOString() });
  const initial = [row('u1', 'first', 16, 'user', 'Question', 1),
    { ...row('u2', 'second', 17, 'user', 'Follow-up', 661), parts: [{ kind: 'text', text: 'Question' }] }];
  let requests = 0;
  let page = { session_id: 'chat', revision: '1', messages: initial };
  globalThis.__sharedPage = async () => { requests++; return page; };
  const turns = initial.map(({ id, run_id, text }, i) => ({
    id: 'turn-' + id, runId: run_id, providerRunId: run_id, active: false, startedAt: i ? 661 : 1,
    messages: [{ id, text, role: 'user', timestamp: i ? 661 : 1 }],
  }));
  if (partial) turns[0].messages.push({ ...message('Working…'), timestamp: 2 });
  turns[1].error = 'Run failed.';
  turns[1].finishedAt = 662;
  turns[1].messages.push({ ...message('Error: Run failed.'), timestamp: 662 });
  sockets[0].receive({ type: 'shared_state', session_id: 'chat', revision: 1, turns });
  await flush();
  const prompts = () => useChat.getState().sessions[0].messages
    .filter(row => row.role === 'user').map(row => row.parts?.[0]?.text ?? row.text);
  assert.deepEqual(prompts(), ['Question', 'Question'], 'pre-repair history has stale presentation parts');
  page = { ...page, revision: '2', messages: [initial[0], { ...initial[1], parts: [] },
    row('tool', 'first', 18, 'tool', '', 700), row('answer', 'first', 19, 'assistant', 'Late reply', 1081)] };
  updated('other');
  assert.equal(requests, 1);
  updated('chat');
  await flush();
  assert.deepEqual(prompts(), ['Question', 'Follow-up']);
  assert.deepEqual(texts(), ['Question', 'Follow-up', 'Error: Run failed.', '', 'Late reply']);
  assert.equal(useChat.getState().sessions[0].messages.at(-1).ordinal, 19);
  updated('chat');
  t.mock.timers.tick(60_000);
  assert.equal(requests, 2, 'no more reads after the visible reply');
}

test('lost notifications get bounded history reads, stopped on revocation', async t => {
  const { sockets } = setup(t);
  const input = { id: 'u', role: 'user', text: 'Question', ordinal: 1, providerRunId: 'run', timestamp: 1 };
  useChat.setState({ sessionHistoryMode: 'v2', activeSessionId: 'chat',
    sessions: [{ id: 'chat', isProcessing: false, messages: [input] }] });
  let requests = 0;
  globalThis.__sharedPage = async () => { requests++; return { session_id: 'chat', messages: [] }; };
  const observer = watchLateReplies();
  t.after(observer.dispose);
  t.mock.timers.tick(5_000);
  await flush();
  assert.equal(requests, 1);
  sockets[0].receive({ type: 'shared_revoked', session_id: 'chat' });
  t.mock.timers.tick(20_000);
  observer.onResource({ resource: 'session', action: 'updated', id: 'chat' });
  assert.equal(requests, 1);
  useChat.setState({ activeSessionId: 'next', sessions: [{ id: 'next', messages: [input], isProcessing: false }] });
  for (let i = 0; i < 10; i++) { t.mock.timers.tick(300_000); await flush(); }
  assert.equal(requests, 7);
});

test('a completed turn receives its durable fork anchor while the next turn streams', async t => {
  const { sockets } = setup(t);
  useChat.setState({ sessionHistoryMode: 'v2' });
  globalThis.__sharedPage = async () => ({
    session_id: 'chat',
    revision: 'test-revision',
    messages: [{
      id: 'durable-answer', run_id: 'first-run', ordinal: 3, status: 'complete',
      role: 'assistant', text: 'Earlier answer', created_at: '2026-01-01T00:00:00Z',
      author: { kind: 'agent' },
    }],
  });
  const now = Date.parse('2026-01-01T00:00:00Z') / 1000;
  sockets[0].receive({
    type: 'shared_state', session_id: 'chat', revision: 1, turns: [
      { id: 'first-turn', runId: 'first-run', providerRunId: 'first-run', active: false,
        startedAt: now, messages: [{ ...message('Earlier answer'), timestamp: now }] },
      { id: 'second-turn', runId: 'second-run', providerRunId: 'second-run', active: true,
        startedAt: now + 1, messages: [{ ...message('Still streaming'), timestamp: now + 1 }] },
    ],
  });
  await flush();
  const session = useChat.getState().sessions[0];
  assert.equal(session.isProcessing, true);
  assert.deepEqual(session.messages.map(row => [row.id, row.ordinal, !!row.streaming]), [
    ['durable-answer', 3, false], ['shared:second-turn:reply', undefined, true],
  ]);
});

test('six parallel tool completions replace a frozen live projection after the terminal HTTP receipt', async t => {
  const { client, sockets } = setup(t);
  useChat.setState({ sessionHistoryMode: 'v2' });
  const calls = Array.from({ length: 6 }, (_, i) => ({ tool_name: 'vault_write_note', tool_call_id: `save-${i}` }));
  const live = { id: 'turn', runId: 'request', providerRunId: 'request', active: true, startedAt: 1,
    messages: [{ id: 'input', role: 'user', text: 'Save notes', timestamp: 1 }],
    tools: calls.map((toolInfo, i) => ({ id: toolInfo.tool_call_id, timestamp: 1, afterText: 0,
      toolInfo: i < 2 ? { ...toolInfo, result: 'Saved' } : toolInfo })) };
  sockets[0].receive({ type: 'shared_state', session_id: 'chat', revision: 1, turns: [live] });
  const rows = calls.map((toolInfo, i) => ({ id: `durable-${i}`, run_id: 'request', ordinal: i + 1,
    status: 'complete', role: 'tool', text: '', tool_summary: { ...toolInfo, status: 'success' },
    created_at: '2026-01-01T00:00:00Z', author: { kind: 'agent' } }));
  globalThis.__sharedPage = async () => ({ session_id: 'chat', revision: 'finished', messages: [...rows, {
    id: 'final-answer', run_id: 'request', ordinal: 7, status: 'complete', role: 'assistant',
    text: 'All notes saved', model: 'provider:turn-model', created_at: '2026-01-01T00:00:01Z', author: { kind: 'agent' },
  }] });
  const posts = [];
  t.mock.method(globalThis, 'fetch', async (_url, init) => {
    posts.push(JSON.parse(init.body));
    return { ok: true, json: async () => ({ session_id: 'chat', request_id: 'request', response: 'All notes saved' }) };
  });
  await client.sendTurn('chat', 'request', 'Save notes');
  // The exact terminal receipt must retire the old live overlay immediately,
  // before the read socket is repaired or a final snapshot arrives.
  await useChat.getState().reconcileSession('chat');
  assert.equal(useChat.getState().sessions[0].isProcessing, false);
  assert.equal(useChat.getState().sessions[0].messages.filter(row => row.toolInfo?.status === 'success').length, 6);
  sockets[0].receive({ type: 'shared_state', session_id: 'chat', revision: 2, turns: [live] });
  await flush();
  assert.equal(useChat.getState().sessions[0].isProcessing, false);
  assert.equal(useChat.getState().sessions[0].messages.filter(row => row.toolInfo?.status === 'success').length, 6);
  t.mock.timers.tick(500); t.mock.timers.tick(250);
  sockets[1].receive({ type: 'auth_ok', shared: true });
  // Completed projections may already have been pruned after one minute.
  sockets[1].receive({ type: 'shared_state', session_id: 'chat', revision: 3, turns: [] });
  await flush();
  const session = useChat.getState().sessions[0];
  assert.equal(session.isProcessing, false);
  assert.equal(session.messages.filter(row => row.toolInfo?.status === 'success').length, 6);
  assert.equal(session.messages.some(row => row.text === 'All notes saved'), true);
  assert.equal(session.messages.find(row => row.text === 'All notes saved').model, 'provider:turn-model');
  assert.equal(session.messages.some(row => row.streaming), false);
  assert.equal(posts.length, 1);
});

const wire = (ordinal, role, text, run = 'request') => ({
  id: 'm' + ordinal, session_id: 'chat', ordinal, role, text, run_id: run, status: 'complete',
  author: { kind: role === 'user' ? 'user' : 'agent' }, created_at: new Date((ordinal + 1) * 1000).toISOString(),
});
const toolRow = (ordinal, call = 't' + ordinal) => ({
  ...wire(ordinal, 'tool', ''), tool_summary: { id: 'inv' + ordinal, tool_name: 'read', tool_call_id: call, status: 'success' },
});
const tail = (messages, revision = '1') => ({
  session_id: 'chat', revision, messages: messages.slice(-60),
  has_more_before: messages.length > 60, has_more_after: false,
});
const session = () => useChat.getState().sessions[0];
const update = { type: 'resource_event', resource: 'session', action: 'updated', id: 'chat' };
const rendered = () => placeSharedTools(session().messages);

async function uncertainTurn(t, { text = 'Review the sample', durable = true } = {}) {
  const sockets = [], posts = [], reads = [];
  const previous = Object.getOwnPropertyDescriptor(globalThis, 'WebSocket');
  Object.defineProperty(globalThis, 'WebSocket', { configurable: true, value: class extends Socket {
    static CONNECTING = 0;
    static OPEN = 1;
    constructor() { super(); sockets.push(this); }
  } });
  const state = { durable, receipt: () => new Response(null, { status: 404 }) };
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    if (url.endsWith('/api/collaboration')) return Response.json({ version: 1, durable_turn_replay: state.durable });
    if (url.endsWith('/api/runtime/runs/input')) {
      reads.push(init.method ?? 'GET');
      return state.receipt();
    }
    if (url.endsWith('/api/collaboration/turns')) {
      posts.push(JSON.parse(init.body));
      return new Response(null, { status: 409 });
    }
    throw new Error('Unexpected request');
  });
  const stored = tabStorage(t);
  setOutboxAccount('manual');
  useChat.getState().clearAll();
  const outbound = [{ id: 'input', providerRunId: 'input', text, role: 'user', delivery: 'unconfirmed',
    attachments: [{ type: 'file', artifact_id: 'sample', filename: 'sample.txt' }], timestamp: 1 }];
  useChat.setState({ sessionHistoryMode: 'legacy', activeSessionId: 'chat',
    sessions: [{ id: 'chat', messages: [], outbound, isProcessing: false }] });
  const ws = new OpenAgentWS('ws://test.invalid/ws', undefined, 'device');
  t.after(() => {
    ws.disconnect();
    useChat.getState().clearAll();
    clearInterruptedAccount('manual');
    setOutboxAccount(null);
    if (previous) Object.defineProperty(globalThis, 'WebSocket', previous);
    else delete globalThis.WebSocket;
  });
  ws.connect();
  sockets[0].receive({ type: 'auth_ok' });
  const client = await ws.enableShared();
  client.observe(['chat']);
  sockets[1].receive({ type: 'auth_ok', shared: true });
  const row = () => useChat.getState().sessions[0].outbound?.[0];
  const click = async () => {
    assert.equal(retryTypedChat(ws, 'chat', 'input'), true);
    assert.equal(retryTypedChat(ws, 'chat', 'input'), false);
    await new Promise(resolve => setImmediate(resolve));
  };
  return { sockets, state, posts, reads, stored, row, click };
}

test('only an explicit second action can replay a missing receipt, with identical ID and file references', async t => {
  const { click, reads, stored, row, posts } = await uncertainTurn(t);
  await click();
  assert.equal(row().retryable, true);
  assert.equal(JSON.parse([...stored.values()][0])[0].message.retryable, false, 'reload must check again');
  assert.deepEqual(posts, []);
  await click();
  assert.deepEqual(reads, ['GET', 'GET']);
  assert.deepEqual(posts, [{ session_id: 'chat', request_id: 'input', message: 'Review the sample',
    delivery: 'queue', client_instance_id: 'device', attachments: row().attachments }]);
  assert.equal(row().delivery, 'unconfirmed');
  assert.ok(!row().retryable, 'a conflict must return to Check delivery');
});

for (const options of [{ durable: false }, { durable: 'true' }, { text: '   /compact' }]) {
  test('missing receipt remains check-only for ' + JSON.stringify(options), async t => {
    const { click, reads, row, posts } = await uncertainTurn(t, options);
    await click();
    assert.ok(!row().retryable);
    await click();
    assert.deepEqual(reads, ['GET', 'GET']);
    assert.deepEqual(posts, []);
  });
}

for (const cause of ['late receipt', 'forbidden', 'outage', 'downgrade', 'disconnect', 'chat changed', 'revoked']) {
  test('a manual retry does not resubmit after ' + cause, async t => {
    const { click, state, sockets, row, posts } = await uncertainTurn(t);
    await click();
    assert.equal(row().retryable, true);
    if (cause === 'downgrade') state.durable = false;
    if (cause === 'disconnect') sockets[1].close();
    state.receipt = () => {
      if (cause === 'late receipt') return Response.json({ run_id: 'input', session_id: 'chat', status: 'running' });
      if (cause === 'forbidden') return new Response(null, { status: 403 });
      if (cause === 'outage') return new Response(null, { status: 503 });
      if (cause === 'chat changed') useChat.setState({ activeSessionId: 'elsewhere' });
      if (cause === 'revoked') sockets[1].receive({ type: 'shared_revoked', session_id: 'chat' });
      return new Response(null, { status: 404 });
    };
    await click();
    assert.deepEqual(posts, []);
    assert.ok(!row()?.retryable);
    if (cause !== 'late receipt') assert.equal(row().delivery, 'unconfirmed');
  });
}

test('a terminal POST cannot join a stale initial GET when the final observer frame is lost', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const old = Promise.withResolvers();
  let requests = 0, posts = 0, socket;
  const previous = Object.getOwnPropertyDescriptor(globalThis, 'WebSocket');
  Object.defineProperty(globalThis, 'WebSocket', { configurable: true, value: class extends Socket {
    constructor() { super(); socket = this; }
  } });
  t.after(() => {
    if (previous) Object.defineProperty(globalThis, 'WebSocket', previous);
    else delete globalThis.WebSocket;
  });
  const earlier = [wire(0, 'user', 'Again', 'original'), wire(1, 'assistant', 'Prior answer', 'original')];
  let page = tail(earlier);
  globalThis.__sharedPage = async () => ++requests === 1 ? old.promise : page;
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    if (url.endsWith('/api/collaboration')) return Response.json({ version: 1 });
    if (url.endsWith('/commands')) return Response.json({ turns: [] });
    if (url.endsWith('/api/sessions/chat')) return Response.json({ id: 'chat' });
    assert.ok(url.endsWith('/turns'));
    posts++;
    const { message, request_id } = JSON.parse(init.body);
    // Older servers can return identical revisions for different pages.
    page = tail([...earlier, wire(2, 'user', message, request_id), wire(3, 'assistant', 'New answer', request_id)]);
    return Response.json({ session_id: 'chat', request_id, response: 'New answer' });
  });
  useChat.getState().clearAll();
  useChat.setState({ sessionHistoryMode: 'v2', activeSessionId: 'chat',
    sessions: [{ id: 'chat', messages: [], isProcessing: false }] });
  const ws = new OpenAgentWS('ws://test.invalid/ws');
  const shared = await ws.enableShared();
  const observer = watchLateReplies();
  ws.onMessage(observer.onResource);
  const unbind = bindShared(shared), release = observeShared(['chat'], null);
  t.after(() => { observer.dispose(); unbind(); release(); ws.disconnect(); useChat.getState().clearAll(); });
  const initial = useChat.getState().loadInitialTranscript('chat');
  socket.receive({ type: 'auth_ok', shared: true });
  socket.receive({ type: 'shared_state', session_id: 'chat', revision: 1, turns: [] });
  assert.equal(sendTypedChat(ws, 'chat', 'Again'), true);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(requests, 2, 'a fresh read starts before the earlier one finishes');
  old.resolve(tail(earlier));
  await initial;
  socket.receive(update);
  await flush();
  assert.equal(posts, 1);
  assert.deepEqual(session().messages.map(m => m.text), ['Again', 'Prior answer', 'Again', 'New answer']);
  assert.equal(session().outbound, undefined);
});

for (const count of [0, 59, 60, 61, 190]) {
  test('a pruned reconnect recovers the answer after ' + count + ' tools without resending', async t => {
    const { sockets, client } = setup(t);
    useChat.setState({ activeSessionId: 'chat', sessionHistoryMode: 'v2' });
    const observer = watchLateReplies();
    t.after(observer.dispose);
    client.onResource = observer.onResource;
    const history = [wire(0, 'user', 'Check'), ...Array.from({ length: count }, (_, i) => toolRow(i + 1))];
    // No input yet on the replica, or enough tools to displace it from the tail.
    let page = count ? tail(history) : tail([wire(0, 'assistant', 'Previous', 'old')]);
    globalThis.__sharedPage = async () => page;
    const active = snapshot(1);
    Object.assign(active.turns[0], { providerRunId: 'request', messages: [
      { id: 'input', role: 'user', text: 'Check', timestamp: 1 },
      { ...message('Progress'), timestamp: count + 2 },
    ] });
    sockets[0].receive(active);
    sockets[0].close();
    t.mock.timers.tick(250);
    sockets[1].receive({ type: 'auth_ok', shared: true });
    sockets[1].receive({ type: 'shared_state', session_id: 'chat', revision: 2, turns: [] });
    await flush();
    assert.ok(rendered().some(m => m.text === 'Progress'));
    if (!count) assert.ok(rendered().some(m => m.text === 'Check'));
    page = tail([...history, wire(count + 1, 'assistant', 'Public answer')], '2');
    sockets[1].receive(update);
    await flush();
    assert.deepEqual(rendered().filter(m => m.role === 'assistant').map(m => m.text), ['Public answer']);
    assert.equal(session().isProcessing, false);
  });

  if (count) test('a completed layout cannot hide the prefix across ' + count + ' tools', async t => {
    setup(t);
    useChat.setState({ activeSessionId: 'chat', sessionHistoryMode: 'v2' });
    const state = useChat.getState();
    const tools = Array.from({ length: count }, (_, i) => toolRow(i + 1));
    const input = wire(0, 'user', 'Read');
    const page = [input, ...tools];
    for (let from = 0; from < page.length; from += 60) {
      state.mergeMessageWindow({ ...tail(page.slice(from, from + 60)),
        has_more_before: from > 0, has_more_after: from + 60 < page.length });
    }
    const segment = text => ({ text, parts: text ? [{ kind: 'text', text }] : [] });
    const completed = [input, ...tools.map((m, i) => ({ ...m, transcript_segment: segment(i ? '' : 'Before. ') })),
      { ...wire(count + 1, 'assistant', 'Before. Done.'), transcript_segment: segment('Done.') }];
    globalThis.__sharedPage = async () => tail(completed, '2');
    const answer = () => rendered().filter(m => m.role === 'assistant').map(m => m.text).join('');
    await state.reconcileSession('chat');
    assert.equal(answer(), 'Before. Done.');
    assert.equal(rendered().filter(m => m.role === 'tool').length, count);
    state.mergeMessageWindow({ ...tail(completed.slice(0, 2), '2'), has_more_after: true });
    assert.equal(answer(), 'Before. Done.');
    assert.equal(rendered()[1].pageAnchorId, tools[0].id);
  });
}

test('commands survive tail refresh and page merges in time order until access is revoked', async t => {
  const { sockets, client, texts } = setup(t);
  useChat.setState({ activeSessionId: 'chat', sessionHistoryMode: 'v2' });
  const first = [wire(0, 'user', 'First', 'a'), wire(1, 'assistant', 'A', 'a')];
  globalThis.__sharedPage = async () => tail([...first, wire(3, 'user', 'Second', 'b'), wire(4, 'assistant', 'B', 'b')]);
  client.commands = async () => ({ session_id: 'chat', revision: 0, turns: [
    { id: 'command', runId: 'command-id', active: false, startedAt: 3, messages: [
      { id: 'input', role: 'user', text: '/model auto', timestamp: 3 },
      { ...message('Changed'), timestamp: 3 },
    ] },
  ] });
  sockets[0].receive({ type: 'shared_state', session_id: 'chat', revision: 1, turns: [] });
  await flush(); await flush();
  const expected = ['First', 'A', '/model auto', 'Changed', 'Second', 'B'];
  assert.deepEqual(texts(), expected);
  useChat.getState().mergeMessageWindow({ ...tail(first), has_more_after: true });
  assert.deepEqual(texts(), expected);
  await useChat.getState().reconcileSession('chat');
  assert.deepEqual(texts(), expected);
  sockets[0].receive({ type: 'shared_revoked', session_id: 'chat' });
  assert.deepEqual(texts(), []);
  assert.equal(session().commandSnapshot, undefined);
});

test('a search window overlapping an active tool keeps one input and one canonical anchor', async t => {
  const { sockets } = setup(t);
  useChat.setState({ activeSessionId: 'chat', sessionHistoryMode: 'v2' });
  const live = snapshot(1);
  Object.assign(live.turns[0], { providerRunId: 'request',
    messages: [{ id: 'input', role: 'user', text: 'Read', timestamp: 1 }, { ...message('Reading'), timestamp: 2 }],
    tools: [{ id: 'call', timestamp: 2, afterText: 0, toolInfo: { tool_call_id: 'call', tool_name: 'read' } }] });
  sockets[0].receive(live);
  const page = tail([wire(0, 'user', 'Read'), toolRow(1, 'call')]);
  for (let i = 0; i < 2; i++) {
    useChat.getState().mergeMessageWindow(page);
    assert.deepEqual(rendered().map(m => m.id), ['m0', 'm1', 'shared:turn:reply']);
  }
});

for (const status of ['cancelled', 'failed', 'interrupted']) {
  test('anchored cards and ' + status + ' outcome survive history, without synthetic cursors', async t => {
    const { sockets, client } = setup(t);
    useChat.setState({ activeSessionId: 'chat', sessionHistoryMode: 'v2' });
    const child = { ...toolRow(0, 'child'), id: 'delegation' };
    Object.assign(child.tool_summary, { tool_name: 'delegate_task', child_session_id: 'chat::sub::one', status: 'failed' });
    const result = { ...wire(1, 'assistant', status === 'failed' ? '' : 'Partial'), status, id: 'terminal' };
    let reads = 0;
    globalThis.__sharedPage = async () => {
      reads++;
      return tail([
        { ...wire(0, 'user', 'Help'), transcript_after: [child, { ...child, session_id: 'other', id: 'foreign' }] },
        { ...toolRow(1), transcript_after: [result, { ...result, id: 'other', run_id: 'other' }] },
      ]);
    };
    const observer = watchLateReplies();
    t.after(observer.dispose);
    client.onResource = observer.onResource;
    const frame = snapshot(1, false, 'Stale draft');
    Object.assign(frame.turns[0], { providerRunId: 'request', error: 'Transient failure' });
    sockets[0].receive(frame);
    await flush();
    sockets[0].receive(update);
    await flush();
    assert.equal(reads, 1, 'the stored outcome settles this run');
    for (let i = 0; i < 2; i++) {
      const rows = rendered();
      assert.deepEqual(session().messages.map(m => m.id), ['m0', 'm1']);
      assert.deepEqual(rows.map(m => m.id), ['m0', 'delegation', 'm1', 'terminal']);
      assert.equal(rows[1].pageAnchorId, 'm0');
      assert.equal(rows[1].toolInfo.child_session_id, 'chat::sub::one');
      assert.equal(rows[1].toolInfo.details_deferred, false);
      assert.equal(rows[1].toolInfo.tool_invocation_id, undefined);
      assert.equal(rows[3].pageAnchorId, 'm1');
      assert.equal(rows[3].durableStatus, status);
      assert.equal(rows[3].text, result.text);
      useChat.setState({ sessions: [{ id: 'chat', messages: [], isProcessing: false }] });
      await useChat.getState().reconcileSession('chat');
    }
  });
}

test('a new observer turn ID replaces the draft of the same provider run', t => {
  const { sockets, texts } = setup(t);
  for (const revision of [1, 2]) {
    const live = snapshot(revision);
    Object.assign(live.turns[0], { id: 'observer-' + revision, providerRunId: 'request',
      messages: [{ id: 'input', role: 'user', text: 'Read', timestamp: 1 }, { ...message('Draft ' + revision), timestamp: 2 }] });
    sockets[0].receive(live);
    assert.deepEqual(texts(), ['Read', 'Draft ' + revision]);
  }
});

for (const finalText of ['', 'Final fragment']) {
  test('interleaved partial prose only settles at the terminal outcome ' + (finalText ? 'with text' : 'after a tool'), t => {
    setup(t);
    const fragment = { ...wire(0, 'assistant', 'Before lookup'), id: 'lead', completeness: 'partial' };
    const prompt = { ...wire(0, 'user', 'Inspect'), transcript_after: [
      { ...fragment, id: 'wrong', completeness: 'complete' }, { ...fragment, id: 'empty', text: ' ' },
      { ...fragment, id: 'stream', status: 'streaming' }, { ...fragment, id: 'foreign', ordinal: 1 },
      fragment, { ...toolRow(0), id: 'logical' }, { ...fragment, id: 'middle', text: 'Before next tool' },
    ] };
    const state = useChat.getState();
    state.mergeMessageWindow(tail([prompt]));
    assert.deepEqual(rendered().map(m => m.id), ['m0', 'lead', 'logical', 'middle']);
    assert.equal(hasTerminalReply(session().messages[0]), false);
    assert.equal(hasTerminalReply(rendered()[1]), false);
    const outcome = { ...wire(1, 'assistant', finalText), id: 'outcome', status: 'interrupted', completeness: 'partial' };
    state.mergeMessageWindow(tail([prompt, { ...toolRow(1), transcript_after: [outcome] }], '2'));
    assert.deepEqual(rendered().map(m => m.id), ['m0', 'lead', 'logical', 'middle', 'm1', 'outcome']);
    assert.deepEqual(rendered().filter(m => m.role === 'assistant').map(m => m.text),
      ['Before lookup', 'Before next tool', finalText]);
    assert.deepEqual(session().messages.map(hasTerminalReply), [false, true]);
  });
}
