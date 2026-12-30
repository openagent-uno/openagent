import assert from 'node:assert/strict';
import test from 'node:test';
import { matchesHostToolsRef } from '../host-tools-ref.js';

test('native release tags cannot resolve to a server, guest or different version', () => {
  const version = '1.0.2';
  assert.ok(matchesHostToolsRef({ version, source_ref: 'host-tools-v1.0.2' }));
  for (const source_ref of ['v1.0.2', 'host-tools-python-v1.0.2', 'host-tools-v1.0.3', 'main']) {
    assert.equal(matchesHostToolsRef({ version, source_ref }), false);
  }
  for (const legacy of ['0.1.0', '1.0.0b22']) {
    assert.ok(matchesHostToolsRef({ version: legacy, source_ref: 'v' + legacy }));
  }
});
