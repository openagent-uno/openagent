import assert from 'node:assert/strict';
import test from 'node:test';
import { restoreWorkFile } from '../../universal/services/restoreWorkFile.ts';

for (const mode of ['correct', 'refused', 'wrong name', 'external edit', 'drift during write', 'revoked', 'invalid UTF-8']) {
  test('private file recovery · ' + mode, async () => {
    let owner = true, staged, closed = false, aborted = false, text = 'new';
    const file = {
      name: mode === 'wrong name' ? 'other.md' : 'draft.md',
      async getFile() {
        const bytes = mode === 'invalid UTF-8' ? new Uint8Array([255]) : new TextEncoder().encode(text);
        return {size: bytes.length, arrayBuffer: async () => bytes.buffer};
      },
      async createWritable(options) {
        assert.equal(options.mode, 'exclusive');
        return {
          async write(value) {
            staged = value;
            if (mode === 'drift during write') text = 'external';
            if (mode === 'revoked') owner = false;
          },
          async close() { closed = true; text = staged; },
          async abort() { aborted = true; },
        };
      },
    };
    const op = restoreWorkFile(file, {name: 'draft.md', text: 'new'}, 'old', () => owner, async () => {
      if (mode === 'external edit') text = 'external';
      return mode !== 'refused';
    });
    if (mode === 'correct') assert.equal(await op, true);
    else if (mode === 'refused') assert.equal(await op, false);
    else await assert.rejects(op);
    assert.equal(closed, mode === 'correct');
    assert.equal(aborted, mode === 'revoked' || mode === 'drift during write');
    assert.equal(text, closed ? 'old' : mode.includes('edit') || mode.includes('drift') ? 'external' : 'new');
  });
}
