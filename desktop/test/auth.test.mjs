import { test } from "node:test";
import assert from "node:assert/strict";
import { createRequire } from "node:module";
import crypto from "node:crypto";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
const require = createRequire(import.meta.url);
const { createAuth, createUnavailableAuth, resolveOrigin } = require("../electron/auth.cjs");

const safeStorage = { isEncryptionAvailable: () => true, encryptString: value => Buffer.from("enc:" + value), decryptString: buffer => buffer.toString().replace(/^enc:/, "") };
const challengeOf = verifier => crypto.createHash("sha256").update(verifier).digest("base64url");

// 模拟官网：一次性授权码绑定 PKCE 质询，会话令牌可撤销。
async function fakeSite() {
  const codes = new Map(), sessions = new Set(), log = [];
  const server = http.createServer((req, res) => {
    let body = "";
    req.on("data", chunk => { body += chunk; });
    req.on("end", () => {
      const json = (status, value) => { res.writeHead(status, { "Content-Type": "application/json" }); res.end(JSON.stringify(value)); };
      log.push(req.method + " " + req.url);
      if (req.url === "/api/auth/token") {
        const { code, verifier } = JSON.parse(body);
        const entry = codes.get(code);
        codes.delete(code);
        if (!entry || challengeOf(verifier) !== entry) return json(400, { error: "授权码无效或已过期，请重新登录" });
        const token = crypto.randomBytes(8).toString("hex");
        sessions.add(token);
        return json(200, { token, expires_at: Date.now() / 1000 + 3600, user: { id: "u1", email: "user@example.com" } });
      }
      if (req.url === "/api/auth/me") return sessions.has((req.headers.authorization || "").slice(7)) ? json(200, { user: { id: "u1", email: "user@example.com" } }) : json(401, { error: "登录已失效" });
      if (req.url === "/api/auth/logout") { sessions.delete((req.headers.authorization || "").slice(7)); return json(200, { ok: true }); }
      json(404, {});
    });
  });
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  return {
    origin: "http://127.0.0.1:" + server.address().port, sessions, log,
    issue: challenge => { const code = crypto.randomBytes(8).toString("hex"); codes.set(code, challenge); return code; },
    close: () => { server.close(); server.closeAllConnections?.(); }
  };
}

async function harness(options = {}) {
  const site = await fakeSite();
  const dataRoot = fs.mkdtempSync(path.join(os.tmpdir(), "mumu-auth-"));
  const opened = [], states = [];
  const make = extra => createAuth({ origin: site.origin, dataRoot, safeStorage, openExternal: async url => { opened.push(new URL(url)); }, notify: value => states.push(value), ...options, ...extra });
  const cleanup = () => { site.close(); fs.rmSync(dataRoot, { recursive: true, force: true }); };
  return { site, dataRoot, opened, states, auth: make(), make, cleanup };
}
const callback = (flow, query, host) => new Promise((resolve, reject) => {
  const req = http.request({ host: "127.0.0.1", port: flow.port, path: "/callback?" + new URLSearchParams(query), headers: host ? { Host: host } : {} }, res => {
    let body = ""; res.on("data", chunk => { body += chunk; }); res.on("end", () => resolve({ status: res.statusCode, body }));
  });
  req.on("error", reject); req.end();
});
const flowOf = url => ({ port: Number(url.searchParams.get("port")), state: url.searchParams.get("state"), challenge: url.searchParams.get("challenge") });

test("login opens the website login page with a loopback port, state and PKCE challenge", async () => {
  const h = await harness();
  try {
    const waiting = await h.auth.login();
    assert.equal(waiting.status, "waiting");
    const url = h.opened[0], flow = flowOf(url);
    assert.equal(url.origin + url.pathname, h.site.origin + "/login");
    assert.ok(flow.port >= 1024 && flow.port <= 65535);
    assert.match(flow.state, /^[A-Za-z0-9_-]{16,128}$/);
    assert.match(flow.challenge, /^[A-Za-z0-9_-]{43}$/);
    assert.equal(url.searchParams.has("verifier"), false, "验证串不能出现在跳转地址里");
  } finally { h.auth.dispose(); h.cleanup(); }
});

test("callback with the right state signs in, persists an encrypted token and closes the listener", async () => {
  const h = await harness();
  try {
    await h.auth.login();
    const flow = flowOf(h.opened[0]);
    const result = await callback(flow, { code: h.site.issue(flow.challenge), state: flow.state });
    assert.equal(result.status, 200);
    assert.match(result.body, /登录成功/);
    const state = h.auth.state();
    assert.equal(state.status, "signed-in");
    assert.equal(state.user.email, "user@example.com");
    const saved = fs.readFileSync(path.join(h.dataRoot, "auth.json"), "utf8");
    assert.doesNotMatch(saved, /Bearer|"token":"[0-9a-f]{16}"/, "令牌不能明文落盘");
    assert.equal(h.states.at(-1).status, "signed-in");
    await assert.rejects(callback(flow, { code: "x", state: flow.state }), /ECONNREFUSED|ECONNRESET/);
    const restored = h.make({ notify: () => {} });
    assert.equal(restored.state().status, "signed-in");
    assert.equal(restored.state().user.email, "user@example.com");
  } finally { h.auth.dispose(); h.cleanup(); }
});

test("a wrong state, a foreign Host header or a path other than /callback never completes the login", async () => {
  const h = await harness();
  try {
    await h.auth.login();
    const flow = flowOf(h.opened[0]);
    const code = h.site.issue(flow.challenge);
    assert.equal((await callback(flow, { code, state: "x".repeat(flow.state.length) })).status, 400);
    assert.equal((await callback(flow, { code, state: flow.state }, "evil.test")).status, 404);
    await new Promise(resolve => http.get({ host: "127.0.0.1", port: flow.port, path: "/other" }, res => { assert.equal(res.statusCode, 404); res.resume(); res.on("end", resolve); }));
    assert.equal(h.auth.state().status, "waiting");
    assert.equal((await callback(flow, { code, state: flow.state })).status, 200);
    assert.equal(h.auth.state().status, "signed-in");
  } finally { h.auth.dispose(); h.cleanup(); }
});

test("a code that the website rejects leaves the user signed out with the website's message", async () => {
  const h = await harness();
  try {
    await h.auth.login();
    const flow = flowOf(h.opened[0]);
    const result = await callback(flow, { code: "not-issued", state: flow.state });
    assert.equal(result.status, 400);
    const state = h.auth.state();
    assert.equal(state.status, "signed-out");
    assert.match(state.error, /授权码无效/);
    assert.equal(fs.existsSync(path.join(h.dataRoot, "auth.json")), false);
  } finally { h.auth.dispose(); h.cleanup(); }
});

test("cancel, timeout and a browser that cannot be opened all return to signed out", async () => {
  const h = await harness();
  try {
    await h.auth.login();
    assert.equal(h.auth.cancel().status, "signed-out");
    const timed = h.make({ loginTimeoutMs: 30, notify: () => {} });
    await timed.login();
    await new Promise(resolve => setTimeout(resolve, 120));
    assert.equal(timed.state().status, "signed-out");
    assert.match(timed.state().error, /超时/);
    const broken = h.make({ openExternal: async () => { throw new Error("no browser"); }, notify: () => {} });
    const state = await broken.login();
    assert.equal(state.status, "signed-out");
    assert.match(state.error, /浏览器/);
  } finally { h.auth.dispose(); h.cleanup(); }
});

test("guest mode is never persisted, and logout revokes the session and clears the file", async () => {
  const h = await harness();
  try {
    assert.equal(h.auth.guest().status, "guest");
    assert.equal(fs.existsSync(path.join(h.dataRoot, "auth.json")), false);
    assert.equal(h.make({ notify: () => {} }).state().status, "signed-out");
    await h.auth.login();
    const flow = flowOf(h.opened[0]);
    await callback(flow, { code: h.site.issue(flow.challenge), state: flow.state });
    assert.equal(h.site.sessions.size, 1);
    assert.equal((await h.auth.logout()).status, "signed-out");
    assert.equal(h.site.sessions.size, 0);
    assert.equal(fs.existsSync(path.join(h.dataRoot, "auth.json")), false);
  } finally { h.auth.dispose(); h.cleanup(); }
});

test("refresh drops an expired session, keeps the session offline, and nothing is written without OS encryption", async () => {
  const h = await harness();
  try {
    await h.auth.login();
    const flow = flowOf(h.opened[0]);
    await callback(flow, { code: h.site.issue(flow.challenge), state: flow.state });
    h.site.sessions.clear();
    assert.equal((await h.auth.refresh()).status, "signed-out");
    assert.match(h.auth.state().error, /过期/);

    const offline = h.make({ origin: "http://127.0.0.1:9", notify: () => {} });
    assert.equal(offline.state().status, "signed-out", "已清除的会话不应被恢复");

    const plain = h.make({ safeStorage: { isEncryptionAvailable: () => false }, notify: () => {} });
    await plain.login();
    const second = flowOf(h.opened.at(-1));
    await callback(second, { code: h.site.issue(second.challenge), state: second.state });
    assert.equal(plain.state().status, "signed-in");
    assert.equal(plain.state().persistent, false);
    assert.equal(fs.existsSync(path.join(h.dataRoot, "auth.json")), false);
  } finally { h.auth.dispose(); h.cleanup(); }
});

test("a saved session survives going offline", async () => {
  const h = await harness();
  try {
    await h.auth.login();
    const flow = flowOf(h.opened[0]);
    await callback(flow, { code: h.site.issue(flow.challenge), state: flow.state });
    const offline = h.make({ origin: "http://127.0.0.1:9", notify: () => {} });
    assert.equal(offline.state().status, "signed-in");
    assert.equal((await offline.refresh()).status, "signed-in");
  } finally { h.auth.dispose(); h.cleanup(); }
});

test("the service origin is configuration: product.json, or loopback in development only", () => {
  const product = { website: "https://site.example" };
  assert.equal(resolveOrigin(product, {}, true), "https://site.example");
  assert.equal(resolveOrigin(product, { MUMU_AUTH_ORIGIN: "https://evil.test" }, true), "https://site.example", "安装版忽略环境变量");
  assert.equal(resolveOrigin(product, { MUMU_AUTH_ORIGIN: "http://127.0.0.1:8890" }, false), "http://127.0.0.1:8890");
  for (const bad of ["http://site.example", "http://evil.test:80", "https://user@site.example", "https://site.example/path", "https://site.example/?q=1"]) {
    assert.throws(() => resolveOrigin({ website: bad }, {}, true), /官网地址无效/, bad);
  }
});

test("without a configured service the app reports unavailable and refuses every action", async () => {
  assert.equal(resolveOrigin({}, {}, true), null, "源码不带服务地址");
  assert.equal(resolveOrigin({}, { MUMU_AUTH_ORIGIN: "http://127.0.0.1:8890" }, true), null, "安装版不接受环境变量");
  const auth = createUnavailableAuth();
  assert.equal(auth.state().status, "unavailable");
  assert.equal((await auth.refresh()).status, "unavailable");
  for (const action of ["login", "cancel", "guest", "logout"]) await assert.rejects(auth[action](), /未配置登录服务/);
});
