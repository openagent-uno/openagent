import assert from 'node:assert/strict';
import test from 'node:test';
import { normalizeMessageParts } from '../ui-views.ts';
import { transcriptBody, safeFilename, isViewAssetPath } from '../response-export.ts';

test('preserves block, attachment and text while exporting a safe transcript', () => {
  const attachment = { type: 'file', artifact_id: 'private', filename: '/private/folder/report.pdf', caption: 'Full comparison' };
  const parts = normalizeMessageParts([
    {kind: 'text', text: 'Before'},
    {kind: 'ui_block', block: { version: 1, type: 'list', fallback: 'Two choices', program: 'do not export' }},
    {kind: 'unknown'},
    {kind: 'attachment', attachment},
    {kind: 'text', text: 'After'},
  ]);
  assert.deepEqual(parts.map(p => p.kind), ['text', 'ui_block', 'attachment', 'text']);
  assert.equal(transcriptBody({text: 'BeforeTwo choicesAfter', parts, attachments:[attachment]}),
    'Before\n\nTwo choices\n\n- attached file: `report.pdf` — Full comparison\n\nAfter');
  assert.equal(transcriptBody({text:'',attachments:[attachment]}), '- attached file: `report.pdf` — Full comparison');
  assert.equal(safeFilename('..\\report.pdf'), 'report.pdf');
  assert.equal(safeFilename('..'), 'attachment');
});
test('view asset revision is resolved without the legacy path endpoint', () => {
  const path = '/api/ui/views/view_abcdef/revisions/12/assets/';
  assert.equal(isViewAssetPath(path+'reports/file-2.pdf'), true);
  for (const ref of ['../a','nested/../a','a/./b','a%2Fb','a?other=x','a#hash','/x','a//b']) {
    assert.equal(isViewAssetPath(path+ref), false);
  }
  assert.equal(isViewAssetPath(path.replace('/12/','/0/')+'report'), false);
});
