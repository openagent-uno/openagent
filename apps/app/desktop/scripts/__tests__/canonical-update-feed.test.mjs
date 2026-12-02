import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import {spawnSync} from 'node:child_process';
import {fileURLToPath} from 'node:url';
import {createRequire} from 'node:module';
import {test} from 'node:test';
const {canonicalMetadata} = createRequire(import.meta.url)('../canonical-update-feed.js');
const bytes = Buffer.from('immutable signed installer');
const name = 'openagent-app-1.2.0-beta.4-macos-arm64.zip';
const sha512 = crypto.createHash('sha512').update(bytes).digest('base64');
const metadata = () => ({version:'1.2.0-beta.4',path:name,sha512,files:[{url:name,size:bytes.length,sha512}]});
test('canonical feed points to immutable release assets and retains their digest', () => {
  const value = canonicalMetadata(metadata(), 'app-v1.2.0-beta.4', () => bytes);
  assert.equal(value.path, `https://github.com/openagent-uno/openagent/releases/download/app-v1.2.0-beta.4/${name}`);
  assert.equal(value.files[0].url, value.path);
  assert.equal(value.files[0].sha512, sha512);
});
test('wrong version, changed bytes, missing primary and path traversal fail closed', () => {
  assert.throws(() => canonicalMetadata(metadata(), 'app-v1.2.0', () => bytes));
  assert.throws(() => canonicalMetadata(metadata(), 'app-v1.2.0-beta.4', () => Buffer.from('changed')));
  assert.throws(() => canonicalMetadata({...metadata(),path:'missing.zip'}, 'app-v1.2.0-beta.4', () => bytes));
  const unsafe = metadata(); unsafe.files[0].url = '../' + name;
  assert.throws(() => canonicalMetadata(unsafe, 'app-v1.2.0-beta.4', () => bytes));
});

test('stable builds publish identical feed entries for stable and installed beta clients', (t) => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'openagent-feed-test-'));
  t.after(() => fs.rmSync(root, {recursive: true, force: true}));
  const payloads = path.join(root, 'payloads');
  const merged = path.join(root, 'merged');
  const output = path.join(root, 'output');
  fs.mkdirSync(payloads);
  fs.mkdirSync(merged);
  const targets = new Map([
    ['', 'windows-x64.exe'],
    ['-mac', 'macos-arm64.zip'],
    ['-linux', 'linux-x86_64.AppImage'],
    ['-linux-arm64', 'linux-arm64.AppImage'],
  ]);
  for (const [suffix, target] of targets) {
    const artifact = 'openagent-app-1.1.0-' + target;
    fs.writeFileSync(path.join(payloads, artifact), bytes);
    const info = {version: '1.1.0', path: artifact, sha512, files: [{url: artifact, size: bytes.length, sha512}]};
    fs.writeFileSync(path.join(merged, 'latest' + suffix + '.yml'), JSON.stringify(info));
  }
  const script = fileURLToPath(new URL('../canonical-update-feed.js', import.meta.url));
  const result = spawnSync(process.execPath, [script, payloads, merged, output, 'app-v1.1.0'], {encoding: 'utf8'});
  assert.equal(result.status, 0, result.stderr);
  assert.equal(fs.readdirSync(output).length, 8);
  for (const suffix of targets.keys()) {
    const stable = fs.readFileSync(path.join(output, 'latest' + suffix + '.yml'), 'utf8');
    assert.equal(fs.readFileSync(path.join(output, 'beta' + suffix + '.yml'), 'utf8'), stable);
    assert.match(stable, /version: 1\.1\.0/);
    assert.match(stable, /openagent-uno\/openagent\/releases\/download\/app-v1\.1\.0\//);
  }
});
