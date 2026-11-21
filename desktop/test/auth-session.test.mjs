import { test } from "node:test";
import assert from "node:assert/strict";
import { accountSummary, authBridge, createAuthSession, gateRequired } from "../src/features/auth/lib/session.js";

test("the choice between login and guest is shown only when signed out or waiting for the browser", () => {
  assert.equal(gateRequired(null), false, "状态未知时不展示");
  assert.equal(gateRequired({ status: "signed-out" }), true);
  assert.equal(gateRequired({ status: "waiting" }), true);
  assert.equal(gateRequired({ status: "guest" }), false);
  assert.equal(gateRequired({ status: "unavailable" }), false, "未配置登录服务时不展示");
  assert.equal(gateRequired({ status: "signed-in", user: { email: "a@b.co" } }), false);
});

test("browser preview has no desktop auth bridge and therefore no gate", () => {
  assert.equal(authBridge({}), null);
  assert.equal(authBridge({ desktopApi: {} }), null);
  assert.ok(authBridge({ desktopApi: { auth: { state() {} } } }));
});

test("account summary distinguishes signed in, guest and waiting", () => {
  assert.deepEqual(accountSummary({ status: "signed-in", user: { email: "a@b.co" } }), { title: "a@b.co", detail: "已登录", signedIn: true });
  assert.equal(accountSummary({ status: "guest" }).title, "游客");
  assert.equal(accountSummary({ status: "guest" }).signedIn, false);
  assert.equal(accountSummary({ status: "waiting" }).title, "等待授权");
  assert.equal(accountSummary(null).title, "未登录");
});

test("session loads the current state, follows pushed changes and stops after dispose", async () => {
  let push, unsubscribed = false;
  const bridge = { state: async () => ({ status: "signed-out" }), onChange: listener => { push = listener; return () => { unsubscribed = true; }; } };
  const seen = [];
  const session = createAuthSession(bridge, { onState: value => seen.push(value.status) });
  await session.start();
  push({ status: "waiting" });
  push({ status: "signed-in", user: { email: "a@b.co" } });
  session.dispose();
  push({ status: "signed-out" });
  assert.deepEqual(seen, ["signed-out", "waiting", "signed-in"]);
  assert.equal(unsubscribed, true);
});

test("actions update state, and failures become a short message instead of an exception", async () => {
  const bridge = { state: async () => ({ status: "signed-out" }), login: async () => ({ status: "waiting" }), guest: async () => { throw new Error("Error invoking remote method 'app:auth:guest': Error: 内部细节"); }, cancel: async () => { throw new Error("登录操作来源无效"); } };
  const seen = [], errors = [];
  const session = createAuthSession(bridge, { onState: value => seen.push(value.status), onError: value => errors.push(value) });
  await session.login();
  assert.deepEqual(seen, ["waiting"]);
  assert.equal(await session.guest(), null);
  assert.equal(errors.at(-1), "无法进入游客模式，请重试。", "IPC 内部错误不展示给用户");
  await session.cancel();
  assert.equal(errors.at(-1), "登录操作来源无效");
  await session.login();
  assert.equal(errors.at(-1), "", "新操作开始时清除旧错误");
});

test("a failing state read leaves the status unknown instead of opening the gate", async () => {
  const seen = [];
  const session = createAuthSession({ state: async () => { throw new Error("not ready"); } }, { onState: value => seen.push(value) });
  await session.start();
  assert.deepEqual(seen, []);
});
