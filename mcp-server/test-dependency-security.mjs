import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { PassThrough } from 'node:stream';
import { EventEmitter } from 'node:events';
import { IncomingMessage, ServerResponse } from 'node:http';
import { gzipSync, deflateSync, brotliCompressSync } from 'node:zlib';
import bodyParser from 'body-parser';
import uri from 'fast-uri';
import qs from 'qs';
import { Address6, AddressError } from 'ip-address';
import { z } from 'zod';
import { z as protocolZod } from 'zod/v4';

const failures = [];
async function check(label, run) {
  try {
    await run();
    console.log(`${label}: passed`);
  } catch {
    failures.push(label);
    console.error(`${label}: failed`);
  }
}

// Observe cleanup during successful parsing of ordinary compressed JSON. No
// malformed compressed input or crash-inducing trailing data is needed.
await check('body-parser decoder cleanup and ordinary compressed JSON', async () => {
  for (const [encoding, compress] of [['gzip', gzipSync], ['deflate', deflateSync], ['br', brotliCompressSync]]) {
    const expected = { fixture: 'ordinary JSON' };
    const encoded = compress(Buffer.from(JSON.stringify(expected)));
    const req = new PassThrough();
    req.headers = { 'content-type': 'application/json', 'content-encoding': encoding,
      'content-length': String(encoded.length) };
    let decoder;
    const pipe = req.pipe;
    req.pipe = function (destination, ...args) {
      decoder = destination;
      return pipe.call(this, destination, ...args);
    };
    try {
      await new Promise((resolve, reject) => {
        bodyParser.json()(req, {}, (error) => {
          if (error) return reject(error);
          try {
            assert.deepEqual(req.body, expected);
            assert.ok(decoder, 'compressed input created a decoder');
            assert.equal(decoder.destroyed, true, 'decoder is disposed before downstream handler');
            assert.ok(decoder.listenerCount('error') > 0, 'late decoder errors remain handled');
            resolve();
          } catch (failure) { reject(failure); }
        });
        req.end(encoded);
      });
    } finally {
      req.destroy();
      decoder?.destroy();
    }
  }
});

await check('ip-address linear zone parsing and valid scoped IPv6', () => {
  const require = createRequire(import.meta.url);
  const { RE_ZONE_STRING } = require('ip-address/dist/v6/constants.js');
  const original = RE_ZONE_STRING.exec;
  let legacyScans = 0;
  RE_ZONE_STRING.exec = function (...args) { legacyScans += 1; return original.apply(this, args); };
  try {
    const scoped = new Address6('fe80::1%fixture/64');
    assert.equal(scoped.zone, '%fixture');
    for (const terminator of ['\n', '\r', '\u2028', '\u2029']) {
      const candidate = `fe80::1%fixture${terminator}`;
      assert.equal(Address6.isValid(candidate), false);
      assert.throws(() => new Address6(candidate), AddressError);
    }
    assert.equal(legacyScans, 0, 'deprecated backtracking expression is never invoked');
  } finally {
    delete RE_ZONE_STRING.exec;
  }
});

await check('fast-uri authority rejection and legitimate URI controls', () => {
  for (const scheme of ['http', 'https', 'ws', 'wss']) {
    for (const authority of ['one@two@example.test', 'ex\tample.test', 'ex\nample.test', 'ex%09ample.test']) {
      assert.ok(uri.parse(`${scheme}://${authority}/`).error, 'malformed authority fails closed');
    }
  }
  assert.throws(() => uri.resolve('https://example.test/base', '//ex\tample.test/path'));
  const ordinary = uri.parse('https://fixture@example.test:8443/path');
  assert.equal(ordinary.error, undefined);
  assert.equal(ordinary.host, 'example.test');
  assert.equal(ordinary.port, 8443);
  assert.equal(uri.resolve('https://example.test/base/', '../item'), 'https://example.test/item');
});

await check('qs comma serialization handles non-coercible objects', () => {
  for (const encodeValuesOnly of [false, true]) {
    for (const value of [{ toString: 'fixture' }, Object.create(null), [{ toString: null }]]) {
      assert.doesNotThrow(() => qs.stringify({ fixture: [value] }, { arrayFormat: 'comma', encodeValuesOnly }));
    }
  }
  assert.equal(qs.stringify({ fixture: ['one', 'two'] }, { arrayFormat: 'comma' }), 'fixture=one%2Ctwo');
});

await check('Zod root and SDK schemas reject excess collections before element validation', () => {
  for (const schemaLibrary of [z, protocolZod]) {
    let visits = 0;
    const element = schemaLibrary.number().superRefine(() => { visits += 1; });
    const schema = schemaLibrary.array(element).max(2);
    assert.equal(schema.safeParse([1, 2, 3]).success, false);
    assert.equal(visits, 0, 'size rejection precedes per-element work');
    assert.deepEqual(schema.parse([1, 2]), [1, 2]);
    assert.equal(visits, 2, 'valid elements retain their validation');
  }
});

const require = createRequire(import.meta.url);
for (const [format, load] of [
  ['ESM', (name) => import(name)],
  ['CommonJS', async (name) => require(name)],
]) {
  const { Hono } = await load('hono');
  const { csrf } = await load('hono/csrf');
  const { validator } = await load('hono/validator');
  const { RegExpRouter } = await load('hono/router/reg-exp-router');
  const { createCssContext } = await load('hono/css');
  const adapter = await load('@hono/node-server');

  await check(`Hono ${format} CSRF coverage and same-origin controls`, async () => {
    const app = new Hono();
    app.use('*', csrf());
    app.all('*', (c) => c.text('ordinary response'));
    for (const contentType of ['text/ping', 'Text/Ping; charset=UTF-8', 'text/plain']) {
      const request = { method: 'POST', headers: { 'content-type': contentType } };
      assert.equal((await app.request('https://example.test/fixture', request)).status, 403);
      request.headers.origin = 'https://example.test';
      assert.equal((await app.request('https://example.test/fixture', request)).status, 200);
    }
    assert.equal((await app.request('https://example.test/fixture')).status, 200);
  });

  await check(`Hono ${format} mounted parameter paths preserve middleware and URLs`, async () => {
    const app = new Hono();
    let guarded = 0;
    app.use('/tenant/:tenant/*', async (_c, next) => { guarded += 1; await next(); });
    app.mount('/tenant/:tenant', (request) => new Response(new URL(request.url).pathname));
    for (const tenant of ['a', 'long-fixture-tenant']) {
      assert.equal(await (await app.request(`/tenant/${tenant}/item`)).text(), '/item');
    }
    assert.equal(guarded, 2);
  });

  await check(`Hono ${format} wildcard middleware coverage and bounded path characters`, () => {
    const router = new RegExpRouter();
    router.add('ALL', '/fixture/*', 'guard');
    router.add('GET', '/fixture*', 'endpoint');
    for (const item of ['ordinary', 'a\nb', 'a\rb', 'a\u2028b', 'a\u2029b']) {
      const [handlers] = router.match('GET', `/fixture/${item}`);
      assert.deepEqual(handlers.map(([handler]) => handler), ['guard', 'endpoint']);
    }
    assert.deepEqual(router.match('GET', '/fixture-other')[0].map(([handler]) => handler), ['endpoint']);
  });

  await check(`Hono ${format} multipart parameters retain form validation`, async () => {
    const app = new Hono();
    app.post('/fixture', validator('form', (value) => value), (c) => c.json(c.req.valid('form')));
    for (const suffix of ['', '; charset=UTF-8']) {
      const form = new FormData();
      form.set('fixture', 'ordinary value');
      const request = new Request('http://example.test/fixture', { method: 'POST', body: form });
      request.headers.set('content-type', request.headers.get('content-type') + suffix);
      assert.deepEqual(await (await app.request(request)).json(), { fixture: 'ordinary value' });
    }
    const ordinary = await app.request('/fixture', { method: 'POST',
      headers: { 'content-type': 'application/x-www-form-urlencoded; charset=UTF-8' },
      body: new URLSearchParams({ fixture: 'ordinary value' }) });
    assert.deepEqual(await ordinary.json(), { fixture: 'ordinary value' });
  });

  await check(`Hono ${format} CSS template boundaries remain inside one style element`, async () => {
    const { css, Style } = createCssContext({ id: 'fixture-style' });
    // A closing style tag only, with no executable HTML or browser execution.
    for (const [parts, value] of [
      [['content: "<', '";'], '/style>'],
      [['content: "', 'style>";'], '</'],
    ]) {
      const rendered = String(Style({ children: await css(parts, value) }));
      assert.equal((rendered.match(/<\/style>/g) || []).length, 1);
    }
    assert.match(String(Style({ children: await css`color: ${'red'};` })), /color:red/);
  });

  await check(`Node adapter ${format} request path validation and ordinary URL controls`, async () => {
    async function converted(target, host = 'example.test') {
      const socket = new PassThrough();
      const incoming = new IncomingMessage(socket);
      incoming.method = 'GET';
      incoming.url = target;
      incoming.headers = { host };
      incoming.rawHeaders = ['Host', host];
      const outgoing = new ServerResponse(incoming);
      outgoing.assignSocket(socket);
      let url;
      try {
        await adapter.getRequestListener((request) => {
          url = request.url;
          return new Response(null, { status: 204 });
        }, { overrideGlobalObjects: false })(incoming, outgoing);
        return { status: outgoing.statusCode, url };
      } finally { incoming.destroy(); socket.destroy(); }
    }
    for (const host of ['example.test', 'EXAMPLE.test:8080']) {
      for (const target of ['/fixture\\item', 'http://example.test/fixture\\item']) {
        assert.deepEqual(await converted(target, host), { status: 400, url: undefined });
      }
    }
    for (const target of ['/fixture/item', '/fixture%5Citem', '/fixture/item?value=\\']) {
      const result = await converted(target);
      assert.equal(result.status, 204);
      assert.equal(new URL(result.url).pathname, target.split('?')[0]);
    }
  });

  await check(`Node adapter ${format} socket errors are handled before asynchronous upgrade`, async () => {
    const wss = new EventEmitter();
    wss.options = { noServer: true };
    wss.close = () => {};
    let release;
    const gate = new Promise((resolve) => { release = resolve; });
    const server = adapter.createAdaptorServer({
      overrideGlobalObjects: false,
      createServer: () => new EventEmitter(),
      fetch: async () => { await gate; return new Response(null, { status: 204 }); },
      websocket: { server: wss },
    });
    const socket = new PassThrough();
    const request = { url: '/fixture', headers: { host: 'example.test', upgrade: 'websocket' }, socket };
    const pending = server.listeners('upgrade')[0](request, socket, Buffer.alloc(0));
    try {
      // Observe listener installation only: never emit a crash-inducing error.
      assert.ok(socket.listenerCount('error') > 0);
      assert.ok(socket.listenerCount('close') > 0);
    } finally { release(); await pending; socket.destroy(); server.emit('close'); }
  });
}

assert.equal(failures.length, 0, `Dependency security checks failed: ${failures.join(', ')}`);
