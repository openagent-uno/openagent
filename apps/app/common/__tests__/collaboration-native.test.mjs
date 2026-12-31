import assert from 'node:assert/strict';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
const { build } = await import(process.env.OPENAGENT_TEST_ESBUILD || '../../desktop/node_modules/esbuild/lib/main.js');
async function load(path) {
  const bundle = await build({ entryPoints: [fileURLToPath(new URL(path, import.meta.url))], bundle: true, write: false, platform: 'node', format: 'esm' });
  return import('data:text/javascript;base64,' + Buffer.from(bundle.outputFiles[0].text).toString('base64'));
}
const { OpenAgentWS } = await load('../../universal/services/ws.ts');
const { mergeOutboundTranscript, mergeSharedTranscript, placeSharedTools, reconcileSharedReplies } = await load('../shared-transcript.ts');
const tick = () => new Promise(resolve => setTimeout(resolve, 0));

test('live observation respects canonical ordinals when device clocks disagree', () => {
  const rows = [{ id: 'first', ordinal: 3, timestamp: 500, role: 'user' },
    { id: 'second', ordinal: 4, timestamp: 400, role: 'assistant' }];
  assert.deepEqual(mergeSharedTranscript(rows, {turns: []}), rows);
});

test('a bounded or late observer preserves the published rows of a long run', () => {
  const tool = { id: 'stored-tool', role: 'tool', providerRunId: 'run', ordinal: 4,
    text: '', timestamp: 1500, toolInfo: { tool_name: 'read', tool_call_id: 'earlier' } };
  const turn = { id: 'turn', runId: 'request', providerRunId: 'run', active: true, truncated: true,
    startedAt: 1, messages: [{ id: 'response', role: 'assistant', text: 'draft', timestamp: 2 }],
    tools: [{ id: 'recent', timestamp: 3, toolInfo: { tool_name: 'read', tool_call_id: 'recent' } }] };
  const snapshot = { session_id: 'chat', revision: 4, turns: [turn] };
  const active = mergeSharedTranscript([tool], snapshot);
  assert.deepEqual(active.filter(m => m.role === 'tool').map(m => m.toolInfo.tool_call_id), ['earlier', 'recent']);
  const final = { id: 'published', role: 'assistant', providerRunId: 'run', ordinal: 6, timestamp: 3500,
    text: 'Approved final', durableStatus: 'complete', transcriptSegment: { text: 'final', parts: [] } };
  assert.deepEqual(mergeSharedTranscript([tool, final], snapshot), [tool, final]);
});

test('a failed turn keeps its visible error after canonical user history arrives', () => {
  const snapshot = { session_id: 'chat', revision: 2, turns: [{ id: 'request', runId: 'request',
    providerRunId: 'run', active: false, startedAt: 1, finishedAt: 2,
    error: 'The provider temporarily limited this request.',
    messages: [{ id: 'input', role: 'user', text: 'Hello', timestamp: 1 }] }] };
  const durable = [{ id: 'user', providerRunId: 'run', role: 'user', text: 'Hello', timestamp: 1000 }];
  const merged = mergeSharedTranscript(durable, snapshot);
  assert.deepEqual(merged.map(row => row.text), ['Hello', snapshot.turns[0].error]);
  assert.deepEqual(mergeSharedTranscript(merged, snapshot), merged, 'repeated reconciliation must not duplicate the error');
});

test('one failure per turn through live, accepted and fully published history', () => {
  const error = 'Run failed.';
  const turn = { id: 'one', runId: 'one', providerRunId: 'one', active: false, startedAt: 1, finishedAt: 3,
    error, messages: [{ id: 'user', role: 'user', text: 'Again', timestamp: 1 },
      { id: 'answer', role: 'assistant', text: `Error: ${error}`, timestamp: 2 }] };
  const other = { ...turn, id: 'two', runId: 'two', providerRunId: 'two', startedAt: 661, finishedAt: 663,
    messages: turn.messages.map(row => ({ ...row, timestamp: row.timestamp + 660 })) };
  const snapshot = { turns: [turn, other] };
  const history = turn.messages.map((row, i) => ({ ...row, ordinal: i + 1,
    providerRunId: 'one', timestamp: row.timestamp * 1000 }));
  for (const previous of [[], history.slice(0, 1), history]) {
    const merged = mergeSharedTranscript(previous, snapshot);
    assert.deepEqual(merged.map(row => row.text), ['Again', `Error: ${error}`, 'Again', `Error: ${error}`]);
    assert.deepEqual(mergeSharedTranscript(merged, snapshot), merged);
  }
  const partial = { ...turn, messages: [turn.messages[0], { ...turn.messages[1], text: 'Partial. Run failed.' }] };
  assert.deepEqual(mergeSharedTranscript([], { turns: [partial] }).map(row => row.text),
    ['Again', 'Partial. Run failed.', error]);
});

test('native chat sends text, commands and exact Stop through collaboration', async t => {
  const requests = [];
  t.mock.method(globalThis, 'fetch', async (url, options = {}) => {
    requests.push({ url, body: options.body && JSON.parse(options.body) });
    return { ok: true, status: 200, json: async () => url.endsWith('/api/collaboration') ? { version: 1 } : { response: 'Done' } };
  });
  const ws = new OpenAgentWS('ws://localhost:8765/ws');
  const shared = await ws.enableShared();
  ws.sendMessage('Alice', 'chat'); await tick();
  ws.sendMessage('Bob steers', 'chat'); await tick();
  ws.sendMessage('Read this file', 'chat', {
    attachments: [{ artifact_id: 'art-fixture', type: 'file', filename: 'sample.txt' }],
  }); await tick();
  await ws.sendSharedCommand('chat', '/model auto');
  shared.snapshot = () => ({ turns: [{ active: true, runId: 'active-request' }] });
  ws.sendInterrupt('chat'); await tick();
  const turns = requests.filter(r => r.url.endsWith('/turns')).map(r => r.body);
  assert.deepEqual(turns.map(t => t.message), ['Alice', 'Bob steers', 'Read this file', '/model auto']);
  assert.equal(turns[1].delivery, 'steer');
  assert.equal(turns[2].delivery, 'queue');
  assert.deepEqual(turns[2].attachments, [{ artifact_id: 'art-fixture', type: 'file', filename: 'sample.txt' }]);
  assert.notEqual(turns[0].request_id, turns[1].request_id);
  assert.deepEqual(requests.find(r => r.url.endsWith('/stop')).body, { session_id: 'chat', request_id: 'active-request' });
  ws.disconnect();
});

test('old server fallback is explicit and transient discovery errors do not masquerade as legacy', async t => {
  t.mock.method(globalThis, 'fetch', async () => ({ status: 404, ok: false }));
  assert.equal(await new OpenAgentWS('ws://localhost/ws').enableShared(), null);
  globalThis.fetch = async () => ({ status: 503, ok: false });
  await assert.rejects(new OpenAgentWS('ws://localhost/ws').enableShared());
});

test('a failed collaboration probe cannot pin the whole connection to an error', async t => {
  const calls = [];
  t.mock.method(globalThis, 'fetch', async url => {
    calls.push(url);
    return calls.length === 1 ? new Response(null, { status: 503 }) : Response.json({ version: 1 });
  });
  const ws = new OpenAgentWS('ws://localhost/ws');
  t.after(() => ws.disconnect());
  await assert.rejects(ws.enableShared());
  const [first, second] = await Promise.all([ws.enableShared(), ws.enableShared()]);
  assert.ok(first);
  assert.equal(first, second);
  assert.deepEqual(calls, Array(2).fill('http://localhost/api/collaboration'));
});

test('replay replaces stable turns, keeps identical inputs and reconciles canonical runs', () => {
  const turn = (id, name, active) => ({ id, runId: id, providerRunId: `run:chat:${id}`, active, startedAt: 1,
    messages: [{ id: 'input', role: 'user', text: 'Same', timestamp: 1, author: { kind: 'human', handle: name } },
      { id: 'response', role: 'assistant', text: 'Answer', timestamp: 2 }] });
  const snapshot = { session_id: 'chat', revision: 1, turns: [turn('a', 'alice', false), turn('b', 'bob', true)] };
  const first = mergeSharedTranscript([], snapshot);
  assert.equal(first.filter(m => m.role === 'user').length, 2);
  assert.deepEqual(mergeSharedTranscript(first, snapshot), first);
  const canonical = { id: 'durable', providerRunId: 'run:chat:a', role: 'user', text: 'Same', timestamp: 1000 };
  const merged = mergeSharedTranscript([canonical, ...first], snapshot);
  assert.deepEqual(merged.filter(m => m.providerRunId === 'run:chat:a').map(m => m.id), ['durable', 'shared:a:response']);
  assert.equal(merged.find(m => m.id === 'shared:b:input').author.handle, 'bob');
});

test('a completed reply stays visible while only the input and tools are durable', () => {
  const run = 'request';
  const input = { id: 'input', role: 'user', text: 'Read the attachment', timestamp: 1000, providerRunId: run };
  const tool = { id: 'tool', role: 'tool', text: '', timestamp: 2000, providerRunId: run };
  const response = { id: 'reply', role: 'assistant', text: 'Read it', timestamp: 3 };
  const snapshot = { session_id: 'chat', revision: 1, turns: [{
    id: 'turn', runId: run, providerRunId: run, active: false, startedAt: 1,
    messages: [{ ...input, timestamp: 1 }, response],
  }] };
  const incomplete = mergeSharedTranscript([input, tool], snapshot);
  assert.deepEqual(incomplete.map(row => row.id), ['input', 'tool', 'shared:turn:reply']);
  assert.deepEqual(mergeSharedTranscript(incomplete, snapshot), incomplete);

  const durableReply = { ...response, id: 'canonical', timestamp: 3000, providerRunId: run };
  assert.deepEqual(mergeSharedTranscript([input, tool, durableReply, ...incomplete.slice(-1)], snapshot),
    [input, tool, durableReply]);
});

test('a rejected send keeps its chronological position as later replies arrive', () => {
  const first = { id: 'first', role: 'assistant', timestamp: 1000, text: 'First answer' };
  const failed = { id: 'failed', role: 'user', delivery: 'failed', timestamp: 2000, text: 'Unsent attachment' };
  const last = { id: 'last', role: 'assistant', timestamp: 3000, text: 'Later answer' };
  const pending = { id: 'pending', role: 'user', delivery: 'pending', timestamp: 4000, text: 'Latest message' };
  assert.deepEqual(mergeOutboundTranscript([first, last], [failed, pending]), [first, failed, last, pending]);
});

test('retry of a shared turn never publishes through a legacy socket', async t => {
  const requests = [];
  t.mock.method(globalThis, 'fetch', async url => { requests.push(url); return { ok: false, status: 404 }; });
  const connection = new OpenAgentWS('ws://localhost/ws');
  const frames = [], failures = [];
  connection.send = frame => frames.push(frame);
  connection.sendMessage('Sample', 'chat', { requestId: 'same-id', retrySharedTurn: true,
    onRejected: (...args) => failures.push(args), onLegacy: () => assert.fail('legacy replay') });
  await tick();
  assert.deepEqual(frames, []);
  assert.deepEqual(requests, ['http://localhost/api/collaboration']);
  assert.equal(failures.length, 1);
  assert.equal(failures[0][2], true);
});

test('a reconnect can drop the observer snapshot while the durable reply is still being projected', () => {
  const input = { id: 'accepted', role: 'user', providerRunId: 'run', timestamp: 1000, text: 'Input' };
  const live = { id: 'live', sharedTurnId: 'turn', role: 'assistant', providerRunId: 'run', timestamp: 2000, text: 'Visible reply' };
  const durable = { id: 'exact', role: 'assistant', providerRunId: 'run', timestamp: 2000, text: 'Durable reply' };
  assert.deepEqual(reconcileSharedReplies([live], [input]), [input, live]);
  assert.deepEqual(reconcileSharedReplies([live], [input, durable]), [input, durable]);
  assert.deepEqual(reconcileSharedReplies([live], []), []);
  assert.deepEqual(reconcileSharedReplies([], [input, durable, live]), [input, durable]);
});

test('catalog tool cards preserve exact destination and reconcile with durable run history', () => {
  const toolInfo = { tool_name: 'read_text_file', tool_call_id: 'call-1', result: 'done',
    execution_host: { kind: 'capability', device_label: 'Alice laptop', source_id: 'app/verified/filesystem', instance_id: 'device-instance' } };
  const snapshot = { session_id: 'chat', revision: 1, turns: [{ id: 'turn', runId: 'request',
    providerRunId: 'run:chat:request', active: true, startedAt: 1,
    messages: [{ id: 'input', role: 'user', text: 'Read', timestamp: 1 }],
    tools: [{ id: 'call-1', toolInfo, timestamp: 2 }] }] };
  const live = mergeSharedTranscript([], snapshot);
  assert.equal(live.length, 2);
  assert.deepEqual(live[1].toolInfo.execution_host, toolInfo.execution_host);
  snapshot.turns[0].active = false;
  const canonical = [{ id: 'canonical-tool', role: 'tool', text: '', timestamp: 2000,
    providerRunId: 'run:chat:request', toolInfo }];
  assert.deepEqual(mergeSharedTranscript([...live, ...canonical], snapshot), canonical);
});

test('shared replies interleave prose and tool calls even with identical timestamps and late results', () => {
  const tool = (id, afterText) => ({ id, afterText, timestamp: 1, toolInfo: { tool_name: id, tool_call_id: id } });
  const turn = { id: 'turn', runId: 'request', providerRunId: 'run', active: true, startedAt: 1,
    messages: [{ id: 'input', role: 'user', text: 'Read', timestamp: 1 },
      { id: 'response', role: 'assistant', text: '🔍 Read. Checked. Done.', timestamp: 1 }],
    tools: [tool('start', 0), tool('read', 8), tool('parallel', 8), tool('check', 17)] };
  const snapshot = { session_id: 'chat', revision: 1, turns: [turn] };
  const projected = rows => placeSharedTools(rows).map(row => row.toolInfo?.tool_call_id ?? row.text);
  const order = ['Read', 'start', '🔍 Read. ', 'read', 'parallel', 'Checked. ', 'check', 'Done.'];
  const live = mergeSharedTranscript([], snapshot);
  assert.deepEqual(projected(live), order);
  turn.tools[1].toolInfo.result = 'late completion';
  assert.deepEqual(projected(mergeSharedTranscript(live, snapshot)), order);

  turn.active = false;
  const durable = [
    { id: 'user', role: 'user', text: 'Read', timestamp: 1000, providerRunId: 'run' },
    { id: 'persisted-tool', role: 'tool', text: '', timestamp: 1000, providerRunId: 'run',
      toolInfo: { tool_name: 'read', tool_call_id: 'read' }, toolInvocationId: 'invocation' },
    { id: 'answer', role: 'assistant', text: turn.messages[1].text, timestamp: 1000, providerRunId: 'run',
      parts: [{ kind: 'text', text: '🔍 Read. Checked. ' }, { kind: 'ui_view', view_id: 'view', revision: 1 },
        { kind: 'text', text: 'Done.' }] },
  ];
  const reconciled = mergeSharedTranscript([...live, ...durable], snapshot);
  assert.deepEqual(projected(reconciled), order);
  assert.equal(placeSharedTools(reconciled).find(row => row.id === 'persisted-tool').toolInvocationId, 'invocation');
  assert.deepEqual(placeSharedTools(reconciled).at(-1).parts, durable.at(-1).parts.slice(1));
  assert.deepEqual(mergeSharedTranscript(reconciled, snapshot), reconciled);

  const revised = [...durable.slice(0, -1), { ...durable.at(-1), text: 'Authorized replacement' }];
  assert.deepEqual(mergeSharedTranscript(revised, snapshot), revised);
});
