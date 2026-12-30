import assert from 'node:assert/strict';
import fs from 'node:fs';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
const { WindowPreferences, WINDOW_BACKGROUND, listenOnLoopback, isWindowTheme } = require('../../../dist/services/window-preferences.js');

function directory(t) {
  const value = fs.mkdtempSync(path.join(os.tmpdir(), 'openagent-window-'));
  t.after(() => fs.rmSync(value, { recursive: true, force: true }));
  return value;
}

test('the theme and port survive a restart, and unusable values are ignored', t => {
  const cwd = directory(t);
  const first = new WindowPreferences(cwd);
  assert.deepEqual([first.theme, first.rendererPort], ['dark', null]);
  first.theme = 'light';
  first.rendererPort = 50123;
  const second = new WindowPreferences(cwd);
  assert.deepEqual([second.theme, second.rendererPort], ['light', 50123]);
  fs.writeFileSync(path.join(cwd, 'openagent-window.json'), JSON.stringify({ theme: 'neon', rendererPort: 80 }));
  const third = new WindowPreferences(cwd);
  assert.deepEqual([third.theme, third.rendererPort], ['dark', null]);
  assert.equal(isWindowTheme('neon'), false);
});

test('the window background matches the background of each palette', () => {
  const source = fs.readFileSync(new URL('../../../../universal/theme.ts', import.meta.url), 'utf8');
  for (const mode of ['dark', 'light']) {
    const palette = source.slice(source.indexOf(`export const ${mode}Colors: Palette = {`));
    assert.equal(/^ {2}bg: '(#[0-9A-F]{6})',$/m.exec(palette)[1], WINDOW_BACKGROUND[mode]);
  }
});

test('the page keeps its origin when the port is free and still opens when it is not', async t => {
  const servers = [];
  const server = () => { const value = http.createServer((_, response) => response.end('ok')); servers.push(value); return value; };
  t.after(() => { for (const value of servers) value.close(); });
  const first = server();
  const port = await listenOnLoopback(first, null);
  assert.ok(port > 0);
  const other = await listenOnLoopback(server(), port);
  assert.notEqual(other, port);
  await new Promise(resolve => first.close(resolve));
  assert.equal(await listenOnLoopback(server(), port), port);
});

test('a listen failure that another port cannot solve is reported', async () => {
  const broken = http.createServer();
  broken.listen = () => { queueMicrotask(() => broken.emit('error', Object.assign(new Error('no'), { code: 'EADDRNOTAVAIL' }))); };
  await assert.rejects(listenOnLoopback(broken, 50123), { code: 'EADDRNOTAVAIL' });
});
