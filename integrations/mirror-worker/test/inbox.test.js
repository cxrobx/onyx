import assert from 'node:assert/strict';
import test from 'node:test';
import { readFile } from 'node:fs/promises';
import { handle } from '../src/index.js';

// Only synthetic credentials, hosts and ciphertext.
const READ = 'synthetic-read-0123456789', UPLOAD = 'synthetic-upload-9876543210';
const ID = 'abcdef0123456789'.repeat(4), DATA = new Uint8Array(32).fill(42), MAX = 8 * 1024 * 1024;
function setup(entries = {}, pageSize = 64) {
  const objects = new Map(Object.entries(entries)), calls = [], ages = new Map();
  let clock = 0;
  const bucket = {
    objects, calls, ages, fail: null, failAfterCommit: false,
    async get(key) {
      calls.push(['get', key]);
      if (this.fail === 'get') throw new Error('synthetic-storage-error');
      const bytes = objects.get(key);
      return bytes ? { body: new Blob([bytes]).stream(), size: bytes.length, httpEtag: '"synthetic-etag"' } : null;
    },
    async list(options) {
      calls.push(['list', options]);
      if (this.fail === 'list') throw new Error('synthetic-storage-error');
      assert.equal(options.prefix, 'in/');
      assert.ok(options.limit > 0 && options.limit <= 64);
      const keys = [...objects.keys()].filter(k => k.startsWith(options.prefix)).sort();
      const offset = Number(options.cursor ?? 0);
      const page = keys.slice(offset, offset + Math.min(pageSize, options.limit)), next = offset + page.length;
      return { objects: page.map(key => ({ key, size: objects.get(key).length })),
        truncated: next < keys.length, ...(next < keys.length ? { cursor: String(next) } : {}) };
    },
    async put(key, bytes, options) {
      calls.push(['put', key]);
      assert.equal(options.onlyIf.get('If-None-Match'), '*');
      assert.deepEqual(options.httpMetadata, { contentType: 'application/octet-stream' });
      if (this.fail === 'put') throw new Error('synthetic-storage-error');
      // Atomic R2 condition + commit: no await between these operations.
      // Failed preconditions return null and never refresh retention age.
      if (objects.has(key)) return null;
      objects.set(key, bytes.slice()); ages.set(key, ++clock);
      if (this.failAfterCommit) { this.failAfterCommit = false; throw new Error('synthetic-response-loss'); }
      return { key };
    },
  };
  return { bucket, env: { BUCKET: bucket, READ_TOKEN: READ, UPLOAD_TOKEN: UPLOAD } };
}
function request({ path = `/in/${ID}`, method = 'PUT', token = UPLOAD, body = DATA, headers = {} } = {}) {
  return new Request(`https://worker.test${path}`, { method,
    headers: { 'Content-Type': 'application/octet-stream', ...(token === null ? {} : { Authorization: `Bearer ${token}` }), ...headers },
    ...(method === 'PUT' ? { body, duplex: 'half' } : {}) });
}
async function call(env, options) { return handle(request(options), env); }
async function empty(response, status) {
  assert.equal(response.status, status); assert.equal(await response.text(), '');
  assert.equal(response.headers.get('cache-control'), 'no-store');
  assert.equal(response.headers.get('content-type'), null); assert.equal(response.headers.get('etag'), null);
  for (const [name, value] of response.headers) {
    assert.ok(!name.startsWith('access-control-'));
    assert.ok(!value.includes(READ) && !value.includes(UPLOAD));
  }
}

test('PUT accepts only the separate upload bearer on /in/<64 lowercase hex>', async () => {
  const cases = [null, '', READ, UPLOAD.slice(1), UPLOAD + 'x', UPLOAD.slice(0, -1) + 'x'].map(token => ({ token }));
  cases.push(...['/', '/in', '/in/', `/in/${ID.toUpperCase()}`, `/in/${ID}/`, `/in/${ID}0`, `/in/${ID.slice(1)}`, `/in/%61${ID.slice(1)}`, `/o/${ID}`, `/in/${ID}/extra`, `/in/${'g'.repeat(64)}`].map(path => ({ path })));
  for (const options of cases) {
    const { bucket, env } = setup(), req = request(options);
    Object.defineProperty(req, 'body', { get() { throw new Error('must not read body'); } });
    await empty(await handle(req, env), 404); assert.deepEqual(bucket.calls, []);
  }
  for (const value of [undefined, null, '', ' \n', 42, {}, READ, `\n${READ}\n`]) {
    const { bucket, env } = setup(); env.UPLOAD_TOKEN = value;
    await empty(await call(env), 404); assert.deepEqual(bucket.calls, []);
  }
  const { env } = setup(); env.UPLOAD_TOKEN = `\n${UPLOAD}\n`;
  await empty(await call(env), 201);
  const source = await readFile(new URL('../src/index.js', import.meta.url), 'utf8');
  assert.match(source, /Promise\.all\(\[sha256\(presented\), sha256\(expected\)\]\)/);
  assert.match(source, /for \(let i = 0; i < a.length; i\+\+\) diff \|= a\[i\] \^ b\[i\]/);
});

test('upload credentials never grant reads and read credentials never grant writes', async () => {
  for (const token of [READ, UPLOAD]) for (const method of ['GET', 'HEAD', 'POST', 'DELETE', 'PATCH', 'OPTIONS']) {
    const { bucket, env } = setup(); await empty(await call(env, { token, method }), 404); assert.deepEqual(bucket.calls, []);
  }
  for (const method of ['GET', 'HEAD']) {
    const { bucket, env } = setup({ [`o/${ID}`]: DATA });
    await empty(await call(env, { path: `/o/${ID}`, method }), 404); assert.deepEqual(bucket.calls, []);
  }
  for (const headers of [{ Authorization: `Basic ${UPLOAD}` }, { Authorization: UPLOAD }, { 'X-Api-Key': UPLOAD }, { Cookie: `token=${UPLOAD}` }]) {
    const { bucket, env } = setup();
    await empty(await call(env, { token: null, path: `/in/${ID}?token=${UPLOAD}`, headers }), 404); assert.deepEqual(bucket.calls, []);
  }
});

test('inbox bodies are bounded even without an honest Content-Length', async () => {
  for (const length of [undefined, '32', String(MAX + 1)]) {
    const { bucket, env } = setup(); let cancelled = false, read = 0;
    const body = new ReadableStream({ pull(c) { read++; c.enqueue(new Uint8Array(65536)); }, cancel() { cancelled = true; } }, { highWaterMark: 0 });
    await empty(await call(env, { body, headers: length === undefined ? {} : { 'Content-Length': length } }), 413);
    if (length !== String(MAX + 1)) { assert.equal(cancelled, true); assert.equal(read, MAX / 65536 + 1); }
    assert.deepEqual(bucket.calls, []);
  }
  for (const length of ['-1', 'abc', '1.2', '32, 32', '9007199254740992']) {
    const { bucket, env } = setup(); await empty(await call(env, { headers: { 'Content-Length': length } }), 400); assert.deepEqual(bucket.calls, []);
  }
  for (const body of [null, new Uint8Array(27)]) { const { env } = setup(); await empty(await call(env, { body }), 400); }
  await empty(await call(setup().env, { headers: { 'Content-Length': '31' } }), 400);
  for (const size of [28, MAX]) {
    const { bucket, env } = setup(); await empty(await call(env, { body: new Uint8Array(size), headers: { 'Content-Length': String(size) } }), 201);
    assert.equal(bucket.objects.get(`in/${ID}`).length, size);
  }
  await empty(await call(setup().env, { body: new ReadableStream({ start(c) { c.error(new Error('synthetic')); } }) }), 400);
});

test('inbox responses expose no content credentials or CORS headers', async () => {
  const logs = [], methods = ['log', 'info', 'warn', 'error', 'debug', 'trace'], originals = methods.map(k => console[k]);
  methods.forEach(k => { console[k] = (...args) => logs.push(args); });
  try {
    for (const headers of [{ 'Content-Type': 'text/plain' }, { 'Content-Type': '' }, { 'Content-Encoding': 'gzip' }, { 'Content-Encoding': '' }]) {
      const { bucket, env } = setup(); await empty(await call(env, { headers }), 415); assert.deepEqual(bucket.calls, []);
    }
    const { env } = setup();
    await empty(await call(env, { headers: { Origin: 'https://other.test', 'Content-Encoding': 'identity' } }), 201);
    await empty(await call(env), 204); await empty(await call(env, { body: new Uint8Array(32) }), 409);
    await empty(await call(env, { token: 'synthetic-wrong' }), 404);
    await empty(await call(env, { body: new Uint8Array(1) }), 400);
    await empty(await call(env, { headers: { 'Content-Length': String(MAX + 1) } }), 413);
    for (const fail of ['get', 'list', 'put']) { const broken = setup(); broken.bucket.fail = fail; await empty(await call(broken.env), 500); }
    await empty(await call(setup(Object.fromEntries(Array.from({ length: 64 }, (_, i) => [`in/${i}`, DATA]))).env), 429);
  } finally { methods.forEach((k, i) => { console[k] = originals[i]; }); }
  assert.deepEqual(logs, []);
});

test('concurrent inbox retries never replace accepted bytes', async () => {
  for (const bodies of [[DATA, DATA], [DATA, new Uint8Array(32).fill(99)]]) {
    const { bucket, env } = setup();
    const get = bucket.get.bind(bucket);
    let arrivals = 0, release;
    const barrier = new Promise(resolve => { release = resolve; });
    bucket.get = async key => {
      const result = await get(key);
      if (++arrivals <= 2) {
        if (arrivals === 2) release();
        await barrier;
      }
      return result;
    };
    const responses = await Promise.all(bodies.map(body => call(env, { body })));
    assert.deepEqual(responses.map(r => r.status).sort(), [201, bodies[0] === bodies[1] ? 204 : 409]);
    assert.equal(bucket.calls.filter(([method]) => method === 'put').length, 2, 'exercise conditional-put lost race');
    assert.deepEqual(bucket.objects.get(`in/${ID}`), DATA);
    const age = bucket.ages.get(`in/${ID}`); await empty(await call(env), 204); assert.equal(bucket.ages.get(`in/${ID}`), age);
  }
  const { bucket, env } = setup(); bucket.failAfterCommit = true;
  await empty(await call(env), 500); await empty(await call(env), 204);
  assert.equal(bucket.calls.filter(([method]) => method === 'put').length, 1); assert.deepEqual(bucket.objects.get(`in/${ID}`), DATA);
});

test('inbox refuses new ids at 64 outstanding objects with Retry-After', async () => {
  // Malformed inbox keys count too; published objects do not. Exercise short pages.
  const entries = Object.fromEntries(Array.from({ length: 64 }, (_, i) => [`in/malformed-${i}`, DATA])); entries[`o/${ID}`] = DATA;
  const { bucket, env } = setup(entries, 7), response = await call(env);
  await empty(response, 429); assert.equal(response.headers.get('Retry-After'), '60');
  assert.ok(!bucket.calls.some(([method]) => method === 'put'));
  bucket.objects.set(`in/${ID}`, DATA); await empty(await call(env), 204); await empty(await call(env, { body: new Uint8Array(32) }), 409);
  bucket.objects.delete(`in/${ID}`); bucket.objects.delete('in/malformed-0'); await empty(await call(env), 201);
  const uncertain = setup(); uncertain.bucket.list = async () => ({ objects: [], truncated: true }); await empty(await call(uncertain.env), 500);
});

test('revoking uploads leaves existing reads unchanged', async () => {
  for (const value of [undefined, '', READ]) {
    const { env } = setup({ [`o/${ID}`]: DATA }); env.UPLOAD_TOKEN = value; await empty(await call(env), 404);
    for (const method of ['GET', 'HEAD']) {
      const response = await call(env, { path: `/o/${ID}`, method, token: READ }); assert.equal(response.status, 200);
      assert.equal(response.headers.get('etag'), '"synthetic-etag"'); assert.equal((await response.arrayBuffer()).byteLength, method === 'GET' ? DATA.length : 0);
    }
  }
  const { env } = setup(); env.UPLOAD_TOKEN = 'synthetic-rotated-token';
  await empty(await call(env), 404); await empty(await call(env, { token: env.UPLOAD_TOKEN }), 201);
});
