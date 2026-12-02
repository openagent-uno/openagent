import assert from 'node:assert/strict';
import test from 'node:test';
import { chatModelOption, modelAxisPresets, modelConnectionOptions, pickerModelSections } from '../chat-model-options.ts';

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


test('provider model classes put the latest generation first and retain both account routes', () => {
  const ids = ['claude-haiku-5-5', 'claude-opus-4-8', 'claude-opus-5', 'claude-sonnet-4-6', 'claude-sonnet-5'];
  const models = ids.map(id => ({ provider_id: 1, provider_name: 'anthropic', model: id, runtime_id: `main:${id}`, metadata: {} }));
  models.push({ ...models[2], provider_id: 2, provider_name: 'anthropic-backup', runtime_id: 'backup:claude-opus-5' });
  const rows = models.map(row => chatModelOption(row, models));
  const groups = pickerModelSections(rows, 'anthropic', '', 'backup:claude-opus-5');
  assert.deepEqual(groups.map(group => [group.label, ...group.rows.map(row => row.label)]), [
    ['Opus', 'Claude Opus 5', 'Claude Opus 4.8'],
    ['Sonnet', 'Claude Sonnet 5', 'Claude Sonnet 4.6'],
    ['Haiku', 'Claude Haiku 5.5'],
  ]);
  assert.equal(groups[0].rows[0].id, 'backup:claude-opus-5');
  assert.deepEqual(modelConnectionOptions(groups[0].rows[0], rows).map(row => row.id), [
    'main:claude-opus-5', 'backup:claude-opus-5',
  ]);
  rows[2].accountTone = 'bad';
  assert.equal(pickerModelSections(rows, 'anthropic', '')[0].rows[0].id, 'backup:claude-opus-5');
});

test('complete provider release dates take priority over numeric model names', () => {
  const models = [
    { ...model, model: 'gpt-6.1-sol', runtime_id: 'codex-team:gpt-6.1-sol', metadata: { released_at: '2026-04-04' } },
    { ...model, model: 'gpt-6.2-sol', runtime_id: 'codex-team:gpt-6.2-sol', metadata: { released_at: '2026-03-03' } },
  ];
  const rows = models.map(row => chatModelOption(row, models));
  assert.deepEqual(pickerModelSections(rows, 'codex', '')[0].rows.map(row => row.model), ['gpt-6.1-sol', 'gpt-6.2-sol']);
});
