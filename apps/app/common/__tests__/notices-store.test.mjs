import assert from 'node:assert/strict';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { build } from '../../desktop/node_modules/esbuild/lib/main.js';

const root = fileURLToPath(new URL('../..', import.meta.url));
const bundle = await build({
  absWorkingDir: root, bundle: true, write: false, platform: 'node', format: 'esm',
  stdin: { contents: `export * from './universal/stores/notices';`, resolveDir: root },
  nodePaths: [root + '/universal/node_modules'],
  plugins: [{ name: 'api-fixture', setup(api) {
    api.onResolve({ filter: /^\.\.\/services\/api$/ }, () => ({ path: 'api', namespace: 'fixture' }));
    api.onLoad({ filter: /^api$/, namespace: 'fixture' }, () => ({ contents: `
      export const currentAgentScope = () => globalThis.server.scope;
      export const getNotices = () => globalThis.server.read();
      export const dismissNotice = (id) => globalThis.server.dismiss(id);
    ` }));
  } }],
});
const { useNotices, watchNotices, noticeRoute } = await import(
  'data:text/javascript;base64,' + Buffer.from(bundle.outputFiles[0].text).toString('base64'));

const notice = (id, extra) => ({ id, title: id, body: '', kind: 'scheduled_task', definition_id: 'task', run_id: 'run', ...extra });
const ids = () => useNotices.getState().notices.map(item => item.id);
const settle = () => new Promise(resolve => setTimeout(resolve, 5));

function start() {
  const server = globalThis.server = { scope: 1, notices: [], read: async () => [...server.notices], dismiss: async () => {} };
  const announced = [];
  let emit;
  const watch = () => watchNotices({ onMessage: handler => { emit = handler; return () => { emit = () => {}; }; } },
    item => announced.push(item.id));
  return { server, announced, watch, emit: message => emit(message) };
}

test('notices are read on connection and on each event, and announced once', async () => {
  const { server, announced, watch, emit } = start();
  server.notices = [notice('while-closed')];
  const stop = watch();
  await settle();
  assert.deepEqual([ids(), announced], [['while-closed'], ['while-closed']]);
  server.notices = [notice('live'), ...server.notices];
  emit({ type: 'resource_event', resource: 'scheduled_task', action: 'updated' });
  await settle();
  assert.deepEqual(ids(), ['while-closed']);
  emit({ type: 'resource_event', resource: 'notice', action: 'created' });
  emit({ type: 'auth_ok' });
  await settle();
  assert.deepEqual([ids(), announced], [['live', 'while-closed'], ['while-closed', 'live']]);
  stop();
  assert.deepEqual(ids(), []);
});

test('a dismissed notice leaves at once and returns only if the server kept it', async () => {
  const { server, watch } = start();
  server.notices = [notice('a'), notice('b')];
  const stop = watch();
  await settle();
  server.dismiss = async id => { server.notices = server.notices.filter(item => item.id !== id); };
  const gone = useNotices.getState().dismiss('a');
  assert.deepEqual(ids(), ['b']);
  await gone;
  server.dismiss = async () => { throw new Error('offline'); };
  await useNotices.getState().dismiss('b');
  assert.deepEqual(ids(), ['b']);
  stop();
});

test('an answer for another agent, or from an older server, changes nothing', async () => {
  const { server, announced, watch } = start();
  let answer;
  server.read = () => new Promise(resolve => { answer = resolve; });
  const stop = watch();
  server.scope = 2;
  answer([notice('previous-agent')]);
  await settle();
  server.read = async () => { throw new Error('API 404'); };
  await useNotices.getState().load();
  assert.deepEqual([ids(), announced], [[], []]);
  stop();
});

test('a notice leads to its own run', () => {
  assert.equal(noticeRoute(notice('a')), '/runs/run?kind=task&parentId=task');
  assert.equal(noticeRoute(notice('a', { kind: 'workflow', run_id: 'a/b' })), '/runs/a%2Fb?kind=workflow&parentId=task');
});
