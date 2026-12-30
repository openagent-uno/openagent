import assert from 'node:assert/strict';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { build } from '../../desktop/node_modules/esbuild/lib/main.js';

const root = fileURLToPath(new URL('../..', import.meta.url));
const bundle = await build({
  absWorkingDir: root, bundle: true, write: false, platform: 'node', format: 'esm',
  entryPoints: [root + '/common/markdown-inline.ts'],
});
const { inlineMarkdownPattern } = await import(
  'data:text/javascript;base64,' + Buffer.from(bundle.outputFiles[0].text).toString('base64'));

const emphasis = (text) => [...text.matchAll(inlineMarkdownPattern())]
  .filter((m) => m[9] || m[12])
  .map((m) => [m[9] || m[12], m[10] || m[13]]);

test('underscores inside words are never emphasis', () => {
  assert.deepEqual(emphasis('Bearer ${secret:OPENAGENT_MCP_SECRET_BUZZ_STAFF_TOKEN}'), []);
  assert.deepEqual(emphasis('call forum_activity and dashboard_tickets_GetQueue'), []);
  assert.deepEqual(emphasis('snake_case_name and my__init__value'), []);
});

test('underscore emphasis still works at word boundaries', () => {
  assert.deepEqual(emphasis('this is _important_ and __strong__.'), [['_', 'important'], ['__', 'strong']]);
  assert.deepEqual(emphasis('(_quoted_)'), [['_', 'quoted']]);
});

test('asterisk emphasis and strike are unchanged', () => {
  assert.deepEqual(emphasis('**bold** and *it* and ~~gone~~'), [['**', 'bold'], ['*', 'it'], ['~~', 'gone']]);
});

test('the other inline tokens keep their groups', () => {
  const m = [...'`a_b_c` [x](https://e.x/a_b_c) $a_b$'.matchAll(inlineMarkdownPattern())];
  assert.equal(m[0][3], 'a_b_c');
  assert.equal(m[1][6], 'x');
  assert.equal(m[2][11], 'a_b');
});

const math = (text) => [...text.matchAll(inlineMarkdownPattern())].filter((m) => m[11]).map((m) => m[11]);

test('money, ranges and shell variables are not formulas', () => {
  for (const text of [
    'Il piano costa $5 al mese e $10 con i backup',
    'It is $5 per month, or $50 per year.',
    'between $5-$10 or $5/$10, up to $1,000.50 and $2k',
    'price: $5, tax: $1',
    'US$5 and US$10',
    'export PATH=$HOME/bin:$PATH',
    'use $HOME and $USER here',
    '**$5** then **$10**',
    'a single $ sign and another $ sign',
  ]) assert.deepEqual(math(text), [], text);
});

test('formulas still render, also next to punctuation, prices and CJK text', () => {
  assert.deepEqual(math('area = $x^2$ and ($y$), $z$.'), ['x^2', 'y', 'z']);
  assert.deepEqual(math('$5 \\times 3$ is $15$'), ['5 \\times 3', '15']);
  assert.deepEqual(math('$2x + 3y = 7$'), ['2x + 3y = 7']);
  assert.deepEqual(math('$\\text{total area}$ costs $5'), ['\\text{total area}']);
  assert.deepEqual(math('It costs $5 and $n$ is a number'), ['n']);
  assert.deepEqual(math('求$x$的值'), ['x']);
  assert.deepEqual(math('inline $$x^2$$ display'), ['x^2']);
});

test('an escaped dollar is a plain dollar', () => {
  const m = [...'\\$5 and \\$10'.matchAll(inlineMarkdownPattern())];
  assert.deepEqual(m.map((entry) => entry[1]), ['$', '$']);
});
