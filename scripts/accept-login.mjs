// 登录授权验收：真实的官网服务 + 桌面进程的授权模块 + 真实浏览器页面，使用临时数据，不连接线上服务。
import { spawn, spawnSync } from "node:child_process";
import { createRequire } from "node:module";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import assert from "node:assert/strict";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const require = createRequire(import.meta.url);
const { createAuth } = require(path.join(root, "desktop/electron/auth.cjs"));
const python = process.env.MUMU_PYTHON || (process.platform === "win32" ? "python" : "python3");
const port = Number(process.env.MUMU_ACCEPT_PORT || 8891), origin = `http://127.0.0.1:${port}`;
const temp = fs.mkdtempSync(path.join(os.tmpdir(), "mumu-accept-login-"));
const safeStorage = { isEncryptionAvailable: () => true, encryptString: value => Buffer.from("enc:" + value), decryptString: buffer => buffer.toString().replace(/^enc:/, "") };
const site = spawn(python, [path.join(root, "website/run_site.py"), "--port", String(port)], { env: { ...process.env, MUMU_SITE_DB: path.join(temp, "site.sqlite3"), PYTHONUTF8: "1" }, stdio: "ignore" });
const outputs = [];

async function waitFor(check, label, timeout = 30000) {
  const deadline = Date.now() + timeout;
  while (Date.now() < deadline) { if (await check()) return; await new Promise(resolve => setTimeout(resolve, 150)); }
  throw new Error("超时：" + label);
}

function browser(mode, email, password) {
  return url => new Promise(resolve => {
    const child = spawn(python, [path.join(root, "scripts/accept_login_browser.py"), url, mode, email, password], { env: { ...process.env, PYTHONUTF8: "1" } });
    let out = "";
    child.stdout.on("data", chunk => { out += chunk; });
    child.on("close", () => { outputs.push(out.trim()); resolve(); });
  });
}

function make(openExternal, dir) {
  return createAuth({ origin, dataRoot: dir, safeStorage, openExternal, now: Date.now });
}

try {
  await waitFor(async () => (await fetch(origin + "/login").catch(() => null))?.ok, "官网服务启动");
  const dataRoot = path.join(temp, "app-data");

  // 1. 注册并回调
  const first = make(url => browser("register", "student@example.com", "correct horse battery")(url), dataRoot);
  await first.login();
  await waitFor(() => first.state().status !== "waiting", "注册授权");
  assert.equal(first.state().status, "signed-in", JSON.stringify(first.state()) + outputs.join("|"));
  assert.equal(first.state().user.email, "student@example.com");
  assert.match(outputs.at(-1), /callback: 登录成功/);

  // 2. 重启后恢复，并向官网核验
  const restored = make(async () => {}, dataRoot);
  assert.equal(restored.state().status, "signed-in");
  assert.equal((await restored.refresh()).status, "signed-in");

  // 3. 退出登录后令牌在服务端失效
  const saved = JSON.parse(fs.readFileSync(path.join(dataRoot, "auth.json"), "utf8"));
  const token = Buffer.from(saved.token, "base64").toString().replace(/^enc:/, "");
  assert.equal((await fetch(origin + "/api/auth/me", { headers: { Authorization: "Bearer " + token } })).status, 200);
  await restored.logout();
  assert.equal((await fetch(origin + "/api/auth/me", { headers: { Authorization: "Bearer " + token } })).status, 401);
  assert.equal(fs.existsSync(path.join(dataRoot, "auth.json")), false);

  // 4. 已有账号登录；错误密码停留在网页并提示，应用保持等待直到取消
  const wrong = make(url => browser("login", "student@example.com", "wrong password!")(url), path.join(temp, "wrong"));
  await wrong.login();
  await waitFor(() => outputs.length === 2, "错误密码页面结果");
  assert.match(outputs.at(-1), /form-error: 邮箱或密码不正确/);
  assert.equal(wrong.state().status, "waiting");
  assert.equal(wrong.cancel().status, "signed-out");

  const again = make(url => browser("login", "student@example.com", "correct horse battery")(url), path.join(temp, "again"));
  await again.login();
  await waitFor(() => again.state().status !== "waiting", "再次登录");
  assert.equal(again.state().status, "signed-in");
  console.log(JSON.stringify({ passed: true, flows: ["register", "restore+refresh", "logout revokes", "wrong password", "login"] }));
} finally {
  site.kill();
  await new Promise(resolve => setTimeout(resolve, 300));
  fs.rmSync(temp, { recursive: true, force: true });
}
