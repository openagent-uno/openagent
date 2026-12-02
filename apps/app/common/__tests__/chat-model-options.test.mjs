import assert from 'node:assert/strict';
import test from 'node:test';
import { chatModelOption, modelAxisPresets } from '../chat-model-options.ts';

const model = { provider_id: 1, provider_name: 'codex-team', model: 'gpt-sol', runtime_id: 'codex-team:gpt-sol',
  settings_schema: [{ key: 'reasoning_effort' }], metadata: {} };
const high = { ...model, model: 'gpt-sol-high', runtime_id: 'codex-team:gpt-sol-high' };
const priority = { ...model, model: 'gpt-sol-priority', runtime_id: 'codex-team:gpt-sol-priority', metadata: { base_model: 'gpt-sol', service_tier: 'priority' } };
const otherAccount = { ...high, provider_id: 2, runtime_id: 'other:gpt-sol-high' };
const options = [model, high, priority, otherAccount].map(row => chatModelOption(row, [model, high, priority, otherAccount]));

test('presets keep connection, base model, and the other setting fixed', () => {
  assert.equal(options[0].vendor, 'codex');
  assert.equal(options[1].model, 'gpt-sol');
  assert.notEqual(options[3].model, 'gpt-sol');
  assert.deepEqual(modelAxisPresets(options[0], options, 'effort').map(([key]) => key), ['default','high']);
  assert.equal(modelAxisPresets(options[0], options, 'speed').find(([key]) => key === 'priority')[1].id, priority.runtime_id);
  assert.deepEqual(modelAxisPresets(options[1], options, 'speed').map(([key]) => key), ['default']);
});
