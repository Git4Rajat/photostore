import test from 'node:test';
import assert from 'node:assert/strict';
import { shellKey, handle } from './worker.js';

test('shellKey picks the UI shell only', () => {
  assert.equal(shellKey('/'), '/index.html');
  assert.equal(shellKey('/index.html'), '/index.html');
  assert.equal(shellKey('/env.js'), '/env.js');
  assert.equal(shellKey('/albums/123'), '/index.html');
  assert.equal(shellKey('/assets/index-abc.js'), null);
  assert.equal(shellKey('/health'), null);
});

function harness(originBody) {
  const store = new Map();
  const cache = {
    match: async (req) => { const r = store.get(req.url); return r ? r.clone() : undefined; },
    put: async (req, res) => { store.set(req.url, res); },
  };
  const calls = [];
  globalThis.fetch = async (u, init) => { calls.push({ u: String(u?.url || u), init }); return new Response(originBody, { status: 200 }); };
  const pending = [];
  const ctx = { waitUntil: (p) => pending.push(p) };
  return { cache, calls, ctx, store, settle: () => Promise.all(pending.splice(0)) };
}

test('miss fetches the origin once and stores; hit serves without the origin', async () => {
  const h = harness('<html>');
  const req = () => new Request('https://app.example.com/');
  const r1 = await handle(req(), { ORIGIN_AUTH_SECRET: 's' }, h.ctx, h.cache);
  assert.equal(r1.headers.get('X-Edge-Cache'), 'MISS');
  await h.settle();
  assert.equal(h.calls.length, 2);                       // visitor fetch + store fetch
  assert.equal(h.calls[0].init.headers['X-Origin-Auth'], 's');
  h.calls.length = 0;
  const r2 = await handle(req(), {}, h.ctx, h.cache);
  assert.equal(r2.headers.get('X-Edge-Cache'), 'HIT');
  assert.equal(await r2.text(), '<html>');
  assert.equal(h.calls.length, 0);                       // origin stays asleep
});

test('stale copy is served at once and refreshed in the background', async () => {
  const h = harness('new');
  const stored = new Response('old', { headers: { 'x-edge-cached-at': String(Date.now() - 120000) } });
  h.store.set('https://app.example.com/index.html', stored);
  const r = await handle(new Request('https://app.example.com/'), {}, h.ctx, h.cache);
  assert.equal(r.headers.get('X-Edge-Cache'), 'STALE');
  assert.equal(await r.text(), 'old');
  await h.settle();
  assert.equal(h.calls.length, 1);
  assert.equal(await (await h.cache.match(new Request('https://app.example.com/index.html'))).text(), 'new');
});

test('non-shell requests and non-GET pass through untouched', async () => {
  const h = harness('x');
  await handle(new Request('https://app.example.com/assets/a.js'), {}, h.ctx, h.cache);
  await handle(new Request('https://app.example.com/', { method: 'POST', body: 'b' }), {}, h.ctx, h.cache);
  assert.equal(h.calls.length, 2);
  assert.equal(h.store.size, 0);
});
