import assert from 'node:assert/strict';
import test from 'node:test';
import { accountModel, sessionContextPercent, sessionEntryModel, sessionHandoffDraft } from '../session-usage.ts';

const entry = { model: 'text', runtime_id: 'a:text', provider_id: 1, provider_name: 'a', kind: 'llm', enabled: true };
const alternate = { ...entry, runtime_id: 'b:text', provider_id: 2, provider_name: 'b', is_classifier: true };
const account = { id: 'b1', status: 'ok', quota: { primary_used_percent: 5 } };
const provider = { provider: 'b', provider_id: 2, enabled: true, reachable: true, accounts: [account] };

test('context requires a reported window and a finite usage reading', () => {
  assert.equal(sessionContextPercent({ context_window: 0, used_pct: 8 }), null);
  assert.equal(sessionContextPercent({ context_window: 8_000 }), null);
  assert.equal(sessionContextPercent({ context_window: 8_000, used_tokens: 4_000 }), 50);
  assert.equal(sessionContextPercent({ context_window: 8_000, used_pct: 102.2 }), 102);
});

test('account switching pins the same model on a reachable, available exact connection', () => {
  assert.equal(sessionEntryModel([entry, alternate])?.runtime_id, 'b:text');
  assert.equal(sessionEntryModel([entry, alternate], 'a:text'), entry);
  assert.equal(sessionEntryModel([entry, alternate], 'missing'), undefined);
  assert.equal(accountModel([entry, alternate], entry, provider, account), alternate);
  assert.equal(accountModel([entry, alternate], entry, { ...provider, accounts: [account, { id: 'b2' }] }, account), undefined);
  assert.equal(accountModel([entry, alternate], entry, { ...provider, enabled: false }, account), undefined);
  assert.equal(accountModel([entry, alternate], entry, provider, { ...account, quota: { secondary_used_percent: 100 } }), undefined);
  assert.equal(accountModel([entry, alternate], entry, provider, { ...account, status: 'auth_expired' }), undefined);
  assert.equal(accountModel([entry, { ...alternate, model: 'other' }], entry, provider, account), undefined);
});

test('handoff has an editable bounded text excerpt and excludes provisional sends and tool rows', () => {
  const draft = sessionHandoffDraft([
    { role: 'user', text: 'Task' },
    { role: 'assistant', text: 'Progress' },
    { role: 'tool', text: 'Tool payload' },
    { role: 'assistant', text: 'Unfinished output', streaming: true },
    { role: 'user', text: 'Did it send?', delivery: 'unconfirmed' },
    { role: 'user', text: 'Rejected request', delivery: 'failed' },
  ], 'Editable note');
  assert.match(draft, /Task[\s\S]*Progress[\s\S]*Rejected request[\s\S]*Editable note/);
  assert.doesNotMatch(draft, /Tool payload|Unfinished output|Did it send\?/);
  assert.equal(sessionHandoffDraft([], '  '), '');
  assert.ok(sessionHandoffDraft(Array.from({ length: 20 }, () => ({ role: 'user', text: 'x'.repeat(5_000) })), 'y'.repeat(5_000)).length <= 12_000);
});
