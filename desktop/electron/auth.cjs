const http = require("node:http");
const crypto = require("node:crypto");
const fs = require("node:fs");
const path = require("node:path");

const LOGIN_TIMEOUT_MS = 5 * 60 * 1000;
const REQUEST_TIMEOUT_MS = 15000;
const sessionFile = "auth.json";

// 登录服务地址属于部署配置：product.json 的 website，或开发运行时的 MUMU_AUTH_ORIGIN。
// 两者都没有时返回 null，应用不展示登录入口。
function resolveOrigin(product, env = process.env, packaged = true) {
  const candidate = !packaged && env.MUMU_AUTH_ORIGIN ? env.MUMU_AUTH_ORIGIN : product.website;
  if (!candidate) return null;
  const url = new URL(candidate);
  const loopback = ["127.0.0.1", "localhost"].includes(url.hostname);
  const schemeAllowed = url.protocol === "https:" || (!packaged && loopback && url.protocol === "http:");
  if (!schemeAllowed || (!product.website && !loopback) || url.username || url.password || url.search || url.hash || url.pathname !== "/") throw new Error("官网地址无效");
  return url.origin;
}

function pkcePair() {
  const verifier = crypto.randomBytes(48).toString("base64url");
  return { verifier, challenge: crypto.createHash("sha256").update(verifier).digest("base64url") };
}

function sameSecret(left, right) {
  const a = Buffer.from(String(left)), b = Buffer.from(String(right));
  return a.length === b.length && crypto.timingSafeEqual(a, b);
}

function resultPage(title, message) {
  const escape = value => value.replace(/[&<>"]/g, char => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[char]);
  return `<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>${escape(title)}</title>`
    + "<style>:root{color-scheme:light dark}body{display:grid;place-items:center;min-height:100vh;margin:0;font:16px/1.7 system-ui,'Microsoft YaHei',sans-serif;background:#eaf0f8;color:#172b46}"
    + "main{max-width:26em;padding:32px}h1{margin:0 0 8px;font-size:1.5rem}p{margin:0;opacity:.78}@media(prefers-color-scheme:dark){body{background:#151a22;color:#f2f5fa}}</style>"
    + `<main><h1>${escape(title)}</h1><p>${escape(message)}</p></main></html>`;
}

function createAuth({ origin, dataRoot, isolateSession = false, safeStorage, fetch: request = fetch, openExternal, notify = () => {}, now = Date.now, loginTimeoutMs = LOGIN_TIMEOUT_MS }) {
  const filename = isolateSession ? `auth-dev-${crypto.createHash('sha256').update(origin).digest('hex')}.json` : sessionFile;
  const file = path.join(dataRoot, filename);
  let token = null, expiresAt = 0, user = null, mode = "signed-out", error = "";
  let pending = null;

  const canPersist = () => Boolean(safeStorage?.isEncryptionAvailable?.()) && safeStorage?.getSelectedStorageBackend?.() !== "basic_text";
  const state = () => ({ status: mode, user, error, persistent: canPersist() });
  const emit = () => { notify(state()); return state(); };

  function load() {
    try {
      const saved = JSON.parse(fs.readFileSync(file, "utf8"));
      if (!canPersist() || !saved.token || !saved.user?.email || !(saved.expires_at > now() / 1000)) return;
      token = safeStorage.decryptString(Buffer.from(saved.token, "base64"));
      user = { id: String(saved.user.id), email: String(saved.user.email) };
      expiresAt = saved.expires_at;
      mode = "signed-in";
    } catch { token = null; user = null; }
  }

  function persist() {
    // 不可用系统密钥保护时只保留在内存，不把令牌明文落盘。
    if (!canPersist()) return;
    fs.mkdirSync(dataRoot, { recursive: true });
    const temp = file + ".tmp";
    fs.writeFileSync(temp, JSON.stringify({ version: 1, user, expires_at: expiresAt, token: safeStorage.encryptString(token).toString("base64") }), { mode: 0o600 });
    fs.renameSync(temp, file);
  }

  function forget() {
    token = null; user = null; expiresAt = 0;
    try { fs.rmSync(file, { force: true }); } catch { /* 文件被占用时下次启动会因令牌失效而丢弃 */ }
  }

  async function call(route, options = {}) {
    return request(origin + route, { ...options, signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS), headers: { "Content-Type": "application/json", ...(options.headers || {}) } });
  }

  function stopPending() {
    if (!pending) return;
    clearTimeout(pending.timer);
    const { server } = pending;
    pending = null;
    server.close();
    server.closeIdleConnections?.();
    // 给仍在写出的结果页留出时间，再强制断开。
    setTimeout(() => server.closeAllConnections?.(), 2000).unref();
  }

  function fail(message) {
    stopPending();
    mode = token ? "signed-in" : "signed-out";
    error = message;
    return emit();
  }

  async function complete(code, verifier, session) {
    const response = await call("/api/auth/token", { method: "POST", body: JSON.stringify({ code, verifier }) });
    const body = await response.json().catch(() => ({}));
    if (!response.ok || !body.token || !body.user?.email) throw new Error(body.error || "登录服务没有返回有效的凭据");
    if (pending !== session) {
      await call("/api/auth/logout", { method: "POST", headers: { Authorization: "Bearer " + body.token } }).catch(() => {});
      return false;
    }
    token = body.token; expiresAt = Number(body.expires_at) || now() / 1000 + 86400;
    user = { id: String(body.user.id), email: String(body.user.email) };
    persist();
    mode = "signed-in"; error = "";
    return true;
  }

  function handler(session, port) {
    return async (req, res) => {
      const send = (status, title, message) => {
        res.writeHead(status, { "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'" });
        res.end(resultPage(title, message));
      };
      // 只接受发往回环地址的请求，避免被网页通过 DNS 重绑定调用。
      const url = new URL(req.url || "/", `http://127.0.0.1:${port}`);
      if (req.method !== "GET" || req.headers.host !== `127.0.0.1:${port}` || url.pathname !== "/callback") { send(404, "页面不存在", "这个地址不用于登录。"); return; }
      if (!sameSecret(url.searchParams.get("state") || "", session.state) || !url.searchParams.get("code")) { send(400, "登录请求无效", "请回到 Mumu 重新发起登录。"); return; }
      if (pending !== session || session.used) { send(410, "登录已结束", "请回到 Mumu 重新发起登录。"); return; }
      session.used = true;
      try {
        if (!await complete(url.searchParams.get("code"), session.verifier, session)) {
          send(410, "登录已结束", "请回到 Mumu 重新发起登录。");
          return;
        }
        send(200, "登录成功", "可以关闭此页面，回到 Mumu 继续使用。");
        stopPending();
        emit();
      } catch (failure) {
        send(400, "登录没有完成", "请回到 Mumu 重新发起登录。");
        if (pending === session) fail(failure.name === "TimeoutError" ? "连接登录服务超时，请重试。" : failure.message);
      }
    };
  }

  async function login() {
    stopPending();
    error = "";
    const { verifier, challenge } = pkcePair();
    const session = { state: crypto.randomBytes(24).toString("base64url"), verifier, server: null, timer: null };
    const server = http.createServer();
    session.server = server;
    try {
      await new Promise((resolve, reject) => { server.once("error", reject); server.listen(0, "127.0.0.1", resolve); });
    } catch { return fail("无法启动本机登录回调，请重试。"); }
    const port = server.address().port;
    server.on("request", handler(session, port));
    session.timer = setTimeout(() => { if (pending === session) fail("登录超时，请重新发起。"); }, loginTimeoutMs);
    pending = session;
    mode = "waiting";
    emit();
    const target = new URL("/login", origin);
    Object.entries({ port, state: session.state, challenge }).forEach(([key, value]) => target.searchParams.set(key, String(value)));
    try { await openExternal(target.href); }
    catch { if (pending === session) return fail("无法打开浏览器，请检查系统默认浏览器设置。"); }
    return state();
  }

  function cancel() {
    if (!pending) return state();
    stopPending();
    mode = token ? "signed-in" : "signed-out";
    error = "";
    return emit();
  }

  function guest() {
    stopPending();
    if (mode === "signed-in") return state();
    mode = "guest"; error = "";
    return emit();
  }

  async function logout() {
    stopPending();
    if (token) {
      try {
        const response = await call("/api/auth/logout", { method: "POST", headers: { Authorization: "Bearer " + token } });
        if (!response.ok && response.status !== 401) throw new Error("revoke");
      } catch {
        // 服务端撤销未确认时保留凭据，允许用户重试，不谎报退出成功。
        mode = "signed-in";
        error = "退出登录未完成，请检查网络后重试。";
        return emit();
      }
    }
    forget();
    mode = "signed-out"; error = "";
    return emit();
  }

  // 启动后向服务端确认令牌仍有效；离线时保留本地登录状态。
  async function refresh() {
    if (!token) return state();
    try {
      const response = await call("/api/auth/me", { headers: { Authorization: "Bearer " + token } });
      if (response.status === 401) { forget(); mode = "signed-out"; error = "登录已过期，请重新登录。"; return emit(); }
      if (response.ok) {
        const body = await response.json();
        if (body.user?.email) { user = { id: String(body.user.id), email: String(body.user.email) }; return emit(); }
      }
    } catch { /* 网络不可用时沿用本地状态 */ }
    return state();
  }

  load();
  // 仅供主进程的闭源运行桥接使用，绝不把令牌作为 IPC 返回值。
  async function hostedRequest(route, method = "GET", body) {
    if (mode !== "signed-in" || !token) throw new Error("请先登录 Mumu");
    if (!route.startsWith("/api/hosted/")) throw new Error("托管请求地址无效");
    const response = await call(route, { method, headers: { Authorization: "Bearer " + token },
      ...(body === undefined ? {} : { body: JSON.stringify(body) }) });
    const result = await response.json().catch(() => ({}));
    if (response.status === 401) { forget(); mode = "signed-out"; error = "登录已失效，请重新登录。"; emit(); }
    if (!response.ok) throw new Error(result.detail || result.error || "托管请求失败，请重试");
    return result;
  }
  return { state, login, cancel, guest, logout, refresh, hostedRequest,
    runtimeEnvironment: runtime => runtime.environment(state(), token), dispose: stopPending };
}

// 没有配置登录服务：状态固定为 unavailable，渲染进程据此隐藏登录门与账户入口。
function createUnavailableAuth() {
  const state = () => ({ status: "unavailable", user: null, error: "", persistent: false });
  const refuse = async () => { throw new Error("未配置登录服务"); };
  return { state, login: refuse, cancel: refuse, guest: refuse, logout: refuse, refresh: async () => state(), dispose() {} };
}

module.exports = { createAuth, createUnavailableAuth, resolveOrigin };
