import test from 'node:test';
import assert from 'node:assert/strict';
import { originUrl, handle } from './worker.js';

test('originUrl keeps path and query on the storage host', () => {
  assert.equal(originUrl('https://s.example.com/s/tok/?a=1', 'acct.z6.web.core.windows.net'),
    'https://acct.z6.web.core.windows.net/s/tok/?a=1');
});

function capture() {
  const calls = [];
  globalThis.fetch = async (u, init) => { calls.push({ u: String(u), init }); return new Response('ok'); };
  return calls;
}
const env = { ORIGIN_HOST: 'acct.z6.web.core.windows.net' };

test('forwards only conditional headers, never client or cf-* headers', async () => {
  const calls = capture();
  await handle(new Request('https://s.example.com/s/tok/t/0.jpg', {
    headers: { 'if-none-match': '"x"', 'cf-ipcity': 'Malmö', cookie: 'a=b' },
  }), env);
  assert.equal(calls[0].u, 'https://acct.z6.web.core.windows.net/s/tok/t/0.jpg');
  assert.deepEqual(calls[0].init.headers, { 'if-none-match': '"x"' });
  assert.equal(calls[0].init.cf, undefined);
});

test('only the versioned app bundle is edge-cached', async () => {
  const calls = capture();
  await handle(new Request('https://s.example.com/app/1.2/index.js'), env);
  assert.deepEqual(calls[0].init.cf, { cacheEverything: true });
});

test('rejects writes and a missing configuration', async () => {
  capture();
  assert.equal((await handle(new Request('https://s.example.com/', { method: 'POST' }), env)).status, 405);
  assert.equal((await handle(new Request('https://s.example.com/'), {})).status, 500);
});
