import assert from 'node:assert/strict';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { build } from '../../desktop/node_modules/esbuild/lib/main.js';

const bundle = await build({
  entryPoints: [fileURLToPath(new URL('../../universal/services/shareNativeFile.native.ts',import.meta.url))],
  write:false, bundle:true, platform:'node', format:'esm',
  plugins:[{ name:'native', setup(build) {
    build.onResolve({filter:/^expo-/}, args => ({path:args.path, namespace:'platform'}));
    build.onLoad({filter:/.*/,namespace:'platform'}, () => ({contents: `
      const log = globalThis.nativeFileTest;
      export const Paths = {cache:'/private'};
      export const randomUUID = () => String(++log.n);
      export class Directory {
        constructor(root,id) { this.path = root + '/' + id; }
        create() { this.exists=true; }
        delete() { log.removed.push(this.path); }
      }
      export class File {
        constructor(dir, name) { this.uri = dir.path + '/' + name; }
        static async downloadFileAsync(url, file) {
          log.url=url;
          if (log.offline) throw Error('offline');
          if (log.revoke) log.allowed=false;
          return file;
        }
      }
      export const isAvailableAsync = async () => true;
      export const shareAsync = async uri => { log.shared.push(uri); };
    `}));
  }}],
});
test('native sharing checks scope after download and cleans up on error or account change', async () => {
  const state = {n:0, shared:[], removed:[], allowed:true};
  globalThis.nativeFileTest = state;
  try {
    const {shareNativeFile} = await import('data:text/javascript;base64,'+Buffer.from(bundle.outputFiles[0].text).toString('base64'));
    const share = () => shareNativeFile('http://127.0.0.1:1/api/artifacts/id/content','report.pdf',()=>{
      if (!state.allowed) throw Error('account switched');
    });
    await share();
    state.offline=true;
    await assert.rejects(share(), /offline/);
    state.offline=false;
    state.revoke=true;
    await assert.rejects(share(),/account switched/);
    assert.deepEqual(state.shared,['/private/share-1/report.pdf']);
    assert.deepEqual(state.removed,['/private/share-1','/private/share-2','/private/share-3']);
  } finally { delete globalThis.nativeFileTest; }
});
