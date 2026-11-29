import test from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
const require = createRequire(import.meta.url);
const { openAuthorizePage, validateAuthorizeUrl } = require('../electron/authorize-open.cjs');

const ORIGIN = 'https://site.test';
const ENTRANCE = 'a'.repeat(43);

function harness(overrides = {}) {
  const calls = [];
  const opened = [];
  const responses = {
    entrance: { identifier: ENTRANCE, expires: 1, revoked: 0 },
    created: { identifier: ENTRANCE, expires: 1, revoked: 0 },
    handoff: { url: ORIGIN + '/authorize/' + ENTRANCE + '#ticket=one-time' },
    ...overrides.responses,
  };
  const hostedRequest = async (route, method = 'GET', body) => {
    calls.push({ route, method, body });
    if (route === '/api/hosted/entrance' && method === 'GET') return responses.entrance;
    if (route === '/api/hosted/entrance' && method === 'POST') return responses.created;
    if (route === '/api/hosted/handoff') return responses.handoff;
    throw new Error('unexpected route ' + route);
  };
  const openExternal = async url => {
    if (overrides.openFails) throw new Error('no handler');
    opened.push(url);
  };
  return { calls, opened, hostedRequest, openExternal };
}

test('已有有效入口时直接交接并打开，不轮换入口', async () => {
  const h = harness();
  const result = await openAuthorizePage({ hostedRequest: h.hostedRequest, origin: ORIGIN, openExternal: h.openExternal });
  assert.deepEqual(result, { identifier: ENTRANCE, opened: true });
  assert.equal(h.calls.filter(call => call.method === 'POST' && call.route === '/api/hosted/entrance').length, 0);
  assert.deepEqual(h.calls.at(-1), { route: '/api/hosted/handoff', method: 'POST', body: { entrance: ENTRANCE } });
  assert.deepEqual(h.opened, [ORIGIN + '/authorize/' + ENTRANCE + '#ticket=one-time']);
});

test('没有入口时先创建再打开', async () => {
  const h = harness({ responses: { entrance: null } });
  await openAuthorizePage({ hostedRequest: h.hostedRequest, origin: ORIGIN, openExternal: h.openExternal });
  assert.deepEqual(h.calls.slice(0, 2), [
    { route: '/api/hosted/entrance', method: 'GET', body: undefined },
    { route: '/api/hosted/entrance', method: 'POST', body: undefined },
  ]);
  assert.equal(h.opened.length, 1);
});

test('入口已撤销时重新创建', async () => {
  const h = harness({ responses: { entrance: { identifier: ENTRANCE, revoked: 1 } } });
  await openAuthorizePage({ hostedRequest: h.hostedRequest, origin: ORIGIN, openExternal: h.openExternal });
  assert.ok(h.calls.some(call => call.route === '/api/hosted/entrance' && call.method === 'POST'));
});

test('交接失败时报告入口已创建且可重试，不打开浏览器', async () => {
  const h = harness();
  const failing = async route => {
    if (route === '/api/hosted/handoff') throw new Error('签发失败');
    return h.hostedRequest(route);
  };
  await assert.rejects(
    openAuthorizePage({ hostedRequest: failing, origin: ORIGIN, openExternal: h.openExternal }),
    error => {
      assert.equal(error.retryable, true);
      assert.equal(error.entrance, ENTRANCE);
      assert.match(error.message, /入口已创建/);
      assert.match(error.message, /签发失败/);
      return true;
    },
  );
  assert.deepEqual(h.opened, []);
});

test('系统浏览器打开失败时报告入口已创建且可重试', async () => {
  const h = harness({ openFails: true });
  await assert.rejects(
    openAuthorizePage({ hostedRequest: h.hostedRequest, origin: ORIGIN, openExternal: h.openExternal }),
    error => {
      assert.equal(error.retryable, true);
      assert.match(error.message, /系统浏览器未能打开/);
      return true;
    },
  );
  assert.equal(h.calls.filter(call => call.method === 'POST' && call.route === '/api/hosted/entrance').length, 0);
});

test('重试打开沿用同一入口，不轮换', async () => {
  const h = harness({ openFails: true });
  await assert.rejects(openAuthorizePage({ hostedRequest: h.hostedRequest, origin: ORIGIN, openExternal: h.openExternal }));
  const retry = harness();
  await openAuthorizePage({ hostedRequest: retry.hostedRequest, origin: ORIGIN, openExternal: retry.openExternal });
  assert.equal(retry.calls.filter(call => call.method === 'POST' && call.route === '/api/hosted/entrance').length, 0);
  assert.equal(retry.opened.length, 1);
});

test('拒绝异源、错路径和非法地址', () => {
  assert.throws(() => validateAuthorizeUrl('https://evil.test/authorize/' + ENTRANCE, ORIGIN, ENTRANCE), /地址无效/);
  assert.throws(() => validateAuthorizeUrl(ORIGIN + '/authorize/other', ORIGIN, ENTRANCE), /地址无效/);
  assert.throws(() => validateAuthorizeUrl('not a url', ORIGIN, ENTRANCE), /地址无效/);
  assert.equal(validateAuthorizeUrl(ORIGIN + '/authorize/' + ENTRANCE + '#ticket=t', ORIGIN, ENTRANCE).hash, '#ticket=t');
});
