import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
const { openDesktopStore } = require('../../../dist/services/desktop-store.js');
const { CapabilityConsentStore } = require('../../../dist/capabilities/consent-store.js');
const { startupFailureMessage } = require('../../../dist/startup-failure.js');

function directory(t) {
  const value = fs.mkdtempSync(path.join(os.tmpdir(), 'openagent-store-'));
  t.after(() => fs.rmSync(value, { recursive: true, force: true }));
  t.mock.method(console, 'warn', () => {});
  return value;
}
const kept = (cwd, name) => fs.readdirSync(cwd).filter(file => file.startsWith(`${name}.damaged-`));

for (const [label, content] of [['truncated', '{"preventSleep": fal'], ['empty', ''], ['zero-filled', '\0\0\0\0']]) {
  test(`a ${label} settings file is kept aside and replaced by defaults`, t => {
    const cwd = directory(t);
    fs.writeFileSync(path.join(cwd, 'power.json'), content);
    const store = openDesktopStore({ name: 'power', cwd, defaults: { preventSleep: true } });
    assert.equal(store.get('preventSleep'), true);
    store.set('preventSleep', false);
    assert.equal(openDesktopStore({ name: 'power', cwd }).get('preventSleep'), false);
    const [copy, ...others] = kept(cwd, 'power');
    assert.equal(others.length, 0);
    assert.equal(fs.readFileSync(path.join(cwd, copy), 'utf8'), content);
  });
}

test('a readable settings file is left alone', t => {
  const cwd = directory(t);
  fs.writeFileSync(path.join(cwd, 'power.json'), '{"preventSleep":false}');
  assert.equal(openDesktopStore({ name: 'power', cwd, defaults: { preventSleep: true } }).get('preventSleep'), false);
  assert.deepEqual(fs.readdirSync(cwd), ['power.json']);
});

test('a failure other than damaged content is not hidden', t => {
  const cwd = directory(t);
  fs.mkdirSync(path.join(cwd, 'power.json'));
  assert.throws(() => openDesktopStore({ name: 'power', cwd }), { code: 'EISDIR' });
  assert.deepEqual(kept(cwd, 'power'), []);
});

test('damaged device consent never restores access and completes a possible revocation', t => {
  const cwd = directory(t);
  const file = path.join(cwd, 'openagent-device-capabilities.json');
  const intact = new CapabilityConsentStore(cwd);
  intact.cacheCanonical(true);
  assert.equal(new CapabilityConsentStore(cwd).get().enabled, true);
  assert.equal(new CapabilityConsentStore(cwd).getEmergencyRevokePending(), false);
  fs.writeFileSync(file, fs.readFileSync(file, 'utf8').slice(0, 20));
  const recovered = new CapabilityConsentStore(cwd);
  assert.equal(recovered.get().enabled, false);
  assert.equal(recovered.getEmergencyRevokePending(), true);
  assert.equal(new CapabilityConsentStore(cwd).getEmergencyRevokePending(), true);
  assert.equal(kept(cwd, 'openagent-device-capabilities').length, 1);
});

test('the startup message has a code and never the private error text', () => {
  const missing = Object.assign(new Error('missing /Users/someone/secret'), { code: 'ENOENT' });
  for (const [error, code] of [[missing, 'ENOENT'], [new TypeError('/Users/someone'), 'TypeError'],
    [Object.assign(new Error('x'), { code: '/Users/someone' }), 'Error'], ['text', 'Unknown'], [null, 'Unknown']]) {
    const { title, message } = startupFailureMessage(error);
    assert.ok(title.includes('could not open'));
    assert.ok(message.endsWith(`Code: ${code}`), message);
    assert.ok(!message.includes('someone'));
  }
});
