import test from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import http from 'node:http';
const send = (url, options = {}) => new Promise((resolve, reject) => {
  const request = http.request(url, options, response => {
    let body = ''; response.on('data', chunk => body += chunk);
    response.on('end', () => resolve({ status: response.statusCode, json: async () => JSON.parse(body) }));
  });
  request.on('error', reject); request.end(options.body);
});
const require = createRequire(import.meta.url);
const { createDevPreview, allowed, ORIGIN, PORT } = require('../electron/dev-preview.cjs');
test('开发接入严格校验 Host、Origin 和跨站来源', () => {
  const request = headers => ({ headers: { host: `127.0.0.1:${PORT}`, origin: ORIGIN, ...headers } });
  assert.equal(allowed(request({})), true);
  for (const headers of [{ host: 'evil.example' }, { origin: 'https://evil.example' }, { origin: undefined }, { 'sec-fetch-site': 'cross-site' }, { 'sec-fetch-site': 'same-site' }]) assert.equal(allowed(request(headers)), false);
});
test('自定义端口的桥接只接受对应 origin 与 host', () => {
  const custom = { origin: 'http://127.0.0.1:5275', port: 18975 };
  assert.equal(allowed({ headers: { host: '127.0.0.1:18975', origin: 'http://127.0.0.1:5275' } }, custom), true);
  // 默认 5175 来源与默认端口都不再被并行实例接受。
  assert.equal(allowed({ headers: { host: '127.0.0.1:18975', origin: ORIGIN } }, custom), false);
  assert.equal(allowed({ headers: { host: `127.0.0.1:${PORT}`, origin: 'http://127.0.0.1:5275' } }, custom), false);
});
test('开发 RPC 拒绝未授权请求并限制请求类型', async t => {
  const calls = [];
  const server = createDevPreview({ invoke: async (...args) => { calls.push(args); return { status: 'guest' }; }, localKey: () => 'not-exposed' });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => server.close());
  const url = `http://127.0.0.1:${server.address().port}/__mumu/call`;
  const headers = { host: `127.0.0.1:${PORT}`, origin: ORIGIN, 'content-type': 'application/json' };
  assert.equal((await send(url, { method: 'POST', body: '{}', headers: { ...headers, origin: 'https://evil.example' } })).status, 403);
  assert.equal(calls.length, 0);
  assert.equal((await send(url, { headers })).status, 404);
  const response = await send(url, { method: 'POST', headers, body: JSON.stringify({ method: 'auth', args: ['state'] }) });
  assert.equal(response.status, 200);
  assert.deepEqual(await response.json(), { result: { status: 'guest' } });
  assert.deepEqual(calls, [['auth', ['state']]]);
});
test('并行预览实例按自定义端口和上游转发', async t => {
  const seen = [];
  const upstream = http.createServer((req, res) => {
    seen.push({ url: req.url, host: req.headers.host, key: req.headers['x-mumu-local-key'], cookie: req.headers.cookie });
    res.writeHead(200, { 'Content-Type': 'application/json' }); res.end(JSON.stringify({ ok: true }));
  });
  await new Promise(resolve => upstream.listen(0, '127.0.0.1', resolve));
  t.after(() => upstream.close());
  const server = createDevPreview({
    invoke: async () => ({ status: 'guest' }), localKey: () => 'parallel-key',
    origin: 'http://127.0.0.1:5275', port: 18975, backendPort: upstream.address().port
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => server.close());
  const url = `http://127.0.0.1:${server.address().port}/api/health`;
  const headers = { host: '127.0.0.1:18975', origin: 'http://127.0.0.1:5275', cookie: 'sid=leak' };
  const response = await send(url, { headers });
  assert.equal(response.status, 200);
  assert.deepEqual(await response.json(), { ok: true });
  // 上游地址来自配置，本机密钥由主进程注入，浏览器 Cookie 不转发。
  assert.equal(seen.length, 1);
  assert.equal(seen[0].host, `127.0.0.1:${upstream.address().port}`);
  assert.equal(seen[0].key, 'parallel-key');
  assert.equal(seen[0].cookie, undefined);
  // 默认来源访问自定义端口被拒绝。
  assert.equal((await send(url, { headers: { ...headers, origin: ORIGIN } })).status, 403);
});
