const { app, BrowserWindow, clipboard, ipcMain, Menu, nativeImage, nativeTheme, safeStorage, shell, Tray } = require("electron");
const { spawn } = require("node:child_process");
const path = require("node:path");
const http = require("node:http");
const baseProduct = require("../product.json");
let localProduct = {};
try { localProduct = require("../product.local.json"); } catch { /* 公开版没有私有覆盖 */ }
const product = { ...baseProduct, ...localProduct };
const { resolveDataRoot } = require("./data-root.cjs");
const { allowedProjectLink } = require("./external-links.cjs");
const { createAuth, createUnavailableAuth, resolveOrigin } = require("./auth.cjs");
const { openAuthorizePage } = require("./authorize-open.cjs");
const { registerClipboard } = require("./clipboard.cjs");
// 托管能力由私有层提供；公开版没有该文件时保持关闭。
let createHostedRuntime = null;
try { ({ createHostedRuntime } = require("./hosted-runtime.cjs")); } catch { /* 未注入私有层 */ }
const hostedMode = Boolean(createHostedRuntime);
const { createBootstrap, verifyBackendHealth } = require("./bootstrap.cjs");
const { readWindowsLocation } = require("./windows-location.cjs");
const { executableName, createLinuxAutoLaunch } = require("./platform/index.cjs");

let backendProcess = null;
let mainWindow = null;
let bootstrap = null;
let tray = null;
let auth = null;
let lastAuthStatus = "signed-out";
let runtime = null;
let runtimeEnv = null;
let quitting = false;
let previewServer = null;
const isDev = !app.isPackaged;
const { resolveDevPorts } = require("./dev-ports.cjs");
// 打包版恒用默认端口，只有未打包开发模式才读取端口覆盖。
const devPorts = resolveDevPorts({ packaged: app.isPackaged });
const backendBase = `http://127.0.0.1:${devPorts.backend}`;
// 并行开发预览必须显式开启：它同时放开单实例锁并改用独立数据目录。
const parallelDev = isDev && process.env.MUMU_DEV_PARALLEL === "1";
app.setName(product.name);
if (process.platform === "win32") app.setAppUserModelId(product.appId);
if (parallelDev) {
  const parallelRoot = process.env.MUMU_DATA || path.join(app.getPath("temp"), "mumu-dev-parallel");
  process.env.MUMU_DATA = parallelRoot;
  app.setPath("userData", parallelRoot);
}
const singleInstance = parallelDev ? true : app.requestSingleInstanceLock();
if (!singleInstance) app.quit();

function dataRoot() {
  return runtimeEnv?.MUMU_DATA || resolveDataRoot({ home:app.getPath("home"), product });
}

function authDataRoot() {
  return resolveDataRoot({ home:app.getPath("home"), product });
}

function configuredPythonCommand() {
  return process.env.MUMU_PYTHON || process.env.ANSWER_STUDIO_PYTHON || (process.platform === "win32" ? "python" : "python3");
}

function backendDirectory() {
  return isDev
    ? path.resolve(__dirname, "..", "..", "backend")
    : path.join(process.resourcesPath, "backend");
}

function waitForBackend(timeoutMs = 60000) {
  const deadline = Date.now() + timeoutMs;
  return new Promise((resolve, reject) => {
    let done = false;
    const finish = error => { if (done) return; done = true; if (error) reject(error); else resolve(); };
    const poll = () => {
      if (done) return;
      let handled = false;
      const next = () => { if (!handled) { handled = true; retry(); } };
      const request = http.get(`${backendBase}/api/health`, { headers: runtimeEnv ? { "X-Mumu-Local-Key": runtime.localKey } : {} }, (response) => {
        if (response.statusCode !== 200) { response.resume(); next(); return; }
        let body = ''; response.setEncoding('utf8');
        response.on('data', chunk => { body += chunk; if (body.length > 16384) response.destroy(new Error('Invalid health response')); });
        response.on('error', next);
        response.on('end', () => {
          try { verifyBackendHealth(JSON.parse(body), require('../package.json').version); handled = true; finish(); }
          catch (error) { if (error.code === 'VERSION_MISMATCH') finish(error); else next(); }
        });
      });
      request.on("error", next);
      request.setTimeout(1200, () => {
        request.destroy();
        next();
      });
    };
    const retry = () => {
      if (done) return;
      if (Date.now() >= deadline) {
        finish(new Error("本地后端启动超时，请检查日志或使用手动启动命令。"));
        return;
      }
      setTimeout(poll, 500);
    };
    poll();
  });
}

function startBackend(pythonCommand) {
  if (backendProcess) {
    return;
  }
  const command = isDev
    ? (pythonCommand || configuredPythonCommand())
    : path.join(backendDirectory(), executableName(product));
  const args = isDev
    ? [
        "run_server.py",
        "--host",
        "127.0.0.1",
        "--port",
        String(devPorts.backend)
      ]
    : ["--host", "127.0.0.1", "--port", String(devPorts.backend)];
  backendProcess = spawn(command, args, {
    cwd: backendDirectory(),
    windowsHide: true,
    env: {
      ...process.env,
      ...(runtimeEnv || {}),
      // 仅官方版安装包标记为 official：后端据此忽略开发机环境/.env 的模型地址与密钥，
      // 干净安装返回空模型配置。开源版与开发预览不设置，保留开发者显式配置能力。
      ...(app.isPackaged && hostedMode ? { MUMU_EDITION: "official" } : {}),
      PYTHONUNBUFFERED: "1"
    }
  });
  backendProcess.stdout.on("data", (data) => {
    console.log(`[backend] ${data.toString().trim()}`);
  });
  backendProcess.stderr.on("data", (data) => {
    console.error(`[backend] ${data.toString().trim()}`);
  });
  backendProcess.on("exit", (code) => {
    console.log(`Backend exited with code ${code}`);
    backendProcess = null;
  });
  backendProcess.on("error", error => {
    console.error("Backend failed to start:", error.message);
    backendProcess = null;
  });
}

function showMainWindow() {
  if (!app.isReady()) {
    void app.whenReady().then(showMainWindow);
    return;
  }
  if (!mainWindow || mainWindow.isDestroyed()) {
    void createWindow();
    return;
  }
  if (mainWindow.isMinimized()) mainWindow.restore();
  mainWindow.show();
  mainWindow.focus();
}

function createTray() {
  if (tray) return;
  const icon = nativeImage.createFromPath(path.join(__dirname, "..", "build", "icon.png"));
  try { tray = new Tray(icon.resize({ width: process.platform === "linux" ? 32 : 16, height: process.platform === "linux" ? 32 : 16 })); }
  catch (error) { console.warn("Mumu tray unavailable:", error.message); return; }
  tray.setToolTip(product.name);
  tray.setContextMenu(Menu.buildFromTemplate([
    { label: "打开 Mumu", click: showMainWindow },
    { type: "separator" },
    { label: "退出 Mumu", click: () => { quitting = true; app.quit(); } }
  ]));
  tray.on("click", showMainWindow);
  tray.on("double-click", showMainWindow);
}

async function createWindow() {
  if (mainWindow && !mainWindow.isDestroyed()) {
    showMainWindow();
    return;
  }
  mainWindow = new BrowserWindow({
    width: 1480,
    height: 960,
    minWidth: 1180,
    minHeight: 760,
    backgroundColor: nativeTheme.shouldUseDarkColors ? "#151a22" : "#eaf0f8",
    title: product.name,
    icon: path.join(__dirname, "..", "build", "icon.png"),
    webPreferences: {
      preload: path.join(__dirname, "preload.cjs"),
      contextIsolation: true,
      nodeIntegration: false
    }
  });
  mainWindow.on("close", event => {
    if (quitting) return;
    event.preventDefault();
    if (process.platform === "linux" || !tray) mainWindow.minimize();
    else mainWindow.hide();
  });
  mainWindow.on("closed", () => {
    mainWindow = null;
  });
  mainWindow.setMenuBarVisibility(false);
  mainWindow.webContents.session.setPermissionCheckHandler((webContents, permission) => (
    permission === "geolocation" && webContents === mainWindow.webContents
  ));
  mainWindow.webContents.session.setPermissionRequestHandler((webContents, permission, callback) => {
    callback(permission === "geolocation" && webContents === mainWindow.webContents);
  });
  if (hostedMode) {
    mainWindow.webContents.session.webRequest.onBeforeSendHeaders(
      { urls: [`${backendBase}/*`, `ws://127.0.0.1:${devPorts.backend}/*`] },
      (details, callback) => {
        const headers = { ...details.requestHeaders };
        if (runtimeEnv && details.webContentsId === mainWindow?.webContents.id) headers["X-Mumu-Local-Key"] = runtime.localKey;
        callback({ requestHeaders: headers });
      }
    );
  }
  bootstrap = createBootstrap({
    packaged: app.isPackaged, backendDirectory: backendDirectory(),
    dataRoot: dataRoot(),
    python: configuredPythonCommand(),
    onReady: async python => {
      if (!hostedMode) {
        try { await waitForBackend(1500); return; } catch (error) { if (error.code === 'VERSION_MISMATCH') throw error; }
        startBackend(python);
        await waitForBackend();
        return;
      }
      if (!runtimeEnv) throw new Error("请先登录或选择游客登录");
      if (backendProcess) { await waitForBackend(); return; }
      // 不能复用同版本但属于其他身份或实例的后端。
      const net = require("node:net");
      const occupied = await new Promise(resolve => {
        const socket = net.connect({ host: "127.0.0.1", port: devPorts.backend });
        socket.once("connect", () => { socket.destroy(); resolve(true); });
        socket.once("error", () => resolve(false));
      });
      if (occupied) throw new Error(`${devPorts.backend} 端口已有服务，请先关闭对应应用；不会接管或结束该进程。`);
      startBackend(python);
      await waitForBackend();
    }
  });
  if (!hostedMode) void bootstrap.check();

  if (isDev) {
    await mainWindow.loadURL(`http://127.0.0.1:${devPorts.devWindow}`);
  } else {
    await mainWindow.loadFile(path.join(__dirname, "..", "dist", "index.html"));
  }
}

app.on("second-instance", showMainWindow);

app.whenReady().then(async () => {
  if (!singleInstance) return;
  Menu.setApplicationMenu(null);
  createTray();
  await createWindow();
  if (isDev && hostedMode) {
    const { createDevPreview } = require('./dev-preview.cjs');
    const previewOrigin = `http://127.0.0.1:${devPorts.preview}`;
    previewServer = createDevPreview({
      invoke: invokeDevPreview,
      localKey: () => runtimeEnv ? runtime.localKey : '',
      origin: previewOrigin,
      port: devPorts.bridge,
      backendPort: devPorts.backend
    });
    previewServer.on('error', () => console.warn(`浏览器开发接入未启动，请检查开发接入端口 ${devPorts.bridge}。`));
    previewServer.listen(devPorts.bridge, '127.0.0.1');
    console.log(`[preview] 浏览器预览入口 ${previewOrigin}`);
  }
});

app.on("window-all-closed", () => {
  if (!tray && process.platform !== "darwin") {
    app.quit();
  }
});

app.on("activate", () => {
  showMainWindow();
});

app.on("before-quit", () => {
  quitting = true;
  previewServer?.close();
  auth?.dispose();
  if (tray) {
    tray.destroy();
    tray = null;
  }
  if (backendProcess) {
    backendProcess.kill();
    backendProcess = null;
  }
});

registerClipboard(ipcMain, clipboard, () => mainWindow);

ipcMain.handle("app:open-project-link", async (_event,url) => {
  if(!allowedProjectLink(url)) throw new Error("项目链接无效");
  await shell.openExternal(url);
  return true;
});

for (const action of ["get", "check", "install"]) {
  ipcMain.handle("app:bootstrap:" + action, event => {
    if (!mainWindow || event.sender !== mainWindow.webContents || event.senderFrame !== mainWindow.webContents.mainFrame) throw new Error("启动操作来源无效");
    if (!bootstrap) throw new Error("启动环境尚未就绪");
    return bootstrap[action]();
  });
}

function ownWindowRequest(event) {
  return mainWindow && event.sender === mainWindow.webContents && event.senderFrame === mainWindow.webContents.mainFrame;
}

function authService() {
  if (!auth) {
    const origin = resolveOrigin(product, process.env, app.isPackaged);
    auth = !origin ? createUnavailableAuth() : createAuth({
      origin,
      dataRoot: authDataRoot(),
      isolateSession: origin !== resolveOrigin(product),
      safeStorage,
      openExternal: url => shell.openExternal(url),
      notify: value => {
        if (mainWindow && !mainWindow.isDestroyed()) mainWindow.webContents.send("app:auth-changed", value);
        // 浏览器授权完成后把应用带回前台；启动时的会话核验不抢焦点。
        if (value.status === "signed-in" && lastAuthStatus === "waiting") showMainWindow();
        lastAuthStatus = value.status;
      }
    });
    void auth.refresh();
  }
  return auth;
}

async function ensureRuntimeIdle() {
  if (!hostedMode || !backendProcess || !runtime) return;
  const response = await fetch(`${backendBase}/api/hosted/idle`, {
    headers: { "X-Mumu-Local-Key": runtime.localKey }, signal: AbortSignal.timeout(15000)
  });
  if (!response.ok) throw new Error("请先停止任务并关闭账号浏览器，再切换登录身份。");
}

async function stopOwnedBackend() {
  const process = backendProcess;
  if (!process) return;
  await new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error("本机服务尚未退出，请稍后重试。")), 15000);
    process.once("exit", () => { clearTimeout(timer); resolve(); });
    process.kill();
  });
  runtimeEnv = null;
}

for (const [channel, action] of [["get", "state"], ["login", "login"], ["cancel", "cancel"], ["guest", "guest"], ["logout", "logout"]]) {
  ipcMain.handle("app:auth:" + channel, async event => {
    if (!ownWindowRequest(event)) throw new Error("登录操作来源无效");
    return performAuth(action);
  });
}

async function performAuth(action) {
    if (hostedMode && ["login", "guest", "logout"].includes(action)) await ensureRuntimeIdle();
    if (hostedMode && action === "login" && authService().state().status === "signed-in") throw new Error("请先退出当前账号。");
    if (hostedMode && action === "login") await stopOwnedBackend();
    const result = await authService()[action]();
    if (hostedMode && action === "logout" && result.status === "signed-out") await stopOwnedBackend();
    return result;
}

ipcMain.handle("app:hosted:prepare", async event => {
  if (!ownWindowRequest(event)) throw new Error("启动操作来源无效");
  return prepareHosted();
});
async function prepareHosted() {
  if (!hostedMode) throw new Error("当前版本不支持托管功能");
  const service = authService();
  const state = await service.refresh();
  if (!runtime) runtime = createHostedRuntime({
    root: authDataRoot(),
    origin: resolveOrigin(product, process.env, app.isPackaged),
    officialOrigin: resolveOrigin(product),
  });
  const next = service.runtimeEnvironment(runtime);
  const runtimeIdentityKeys = ["MUMU_DATA", "MUMU_HOSTED_MODE", "MUMU_HOSTED_USER", "MUMU_HOSTED_TOKEN", "MUMU_HOSTED_URL"];
  if (runtimeEnv && runtimeIdentityKeys.some(key => runtimeEnv[key] !== next[key])) {
    await ensureRuntimeIdle();
    await stopOwnedBackend();
  }
  runtimeEnv = next;
  return { mode: state.status };
}

ipcMain.handle("app:hosted:call", async (event, action, payload = {}) => {
  if (!ownWindowRequest(event)) throw new Error("托管操作来源无效");
  return performHosted(action, payload);
});
async function performHosted(action, payload = {}) {
  if (!hostedMode) throw new Error("当前版本不支持托管功能");
  if (action === "stopActive") {
    if (!backendProcess) return { ok: true };
    const response = await fetch(`${backendBase}/api/hosted/stop-active`, {
      method: "POST", headers: { "X-Mumu-Local-Key": runtime.localKey }, signal: AbortSignal.timeout(30000)
    });
    if (!response.ok) throw new Error("停止尚未完成，请稍后重试。");
    await ensureRuntimeIdle();
    await stopOwnedBackend();
    return { ok: true };
  }
  const service = authService();
  const routes = { entrance: ["entrance"], rotate: ["entrance", "POST"], revoke: ["entrance", "DELETE"], groups: ["groups"], accounts: ["accounts"] };
  if (action === "openEntrance") {
    // 一键创建：没有可用入口时先建立，再打开授权网页；交接或打开失败保留入口并可重试。
    return openAuthorizePage({
      hostedRequest: (route, method = "GET", body) => service.hostedRequest(route, method, body),
      origin: resolveOrigin(product, process.env, app.isPackaged),
      openExternal: url => shell.openExternal(url),
    });
  }
  if (action === "saveGroup") return service.hostedRequest("/api/hosted/groups" + (payload.id ? "/" + encodeURIComponent(payload.id) : ""), payload.id ? "PUT" : "POST", payload.data);
  if (action === "deleteGroup") return service.hostedRequest("/api/hosted/groups/" + encodeURIComponent(payload.id) + "?revision=" + encodeURIComponent(payload.revision), "DELETE");
  if (!routes[action]) throw new Error("托管操作无效");
  const [route, method = "GET"] = routes[action];
  return service.hostedRequest("/api/hosted/" + route, method);
}

async function invokeDevPreview(method, args) {
  if (!isDev || !hostedMode || !Array.isArray(args) || args.length > 2) throw new Error('开发操作无效');
  if (method === 'auth' && ['state', 'login', 'cancel', 'guest', 'logout'].includes(args[0])) return performAuth(args[0]);
  if (method === 'prepare' && !args.length) return prepareHosted();
  if (method === 'bootstrap' && ['get', 'check'].includes(args[0])) return bootstrap[args[0]]();
  if (method === 'hosted' && ['entrance', 'rotate', 'revoke', 'groups', 'accounts', 'openEntrance', 'saveGroup', 'deleteGroup', 'stopActive'].includes(args[0])) return performHosted(...args);
  if (method === 'openExternal' && typeof args[0] === 'string' && allowedProjectLink(args[0])) { await shell.openExternal(args[0]); return true; }
  throw new Error('开发操作无效');
}

function loginItemOptions() {
  return { path:process.execPath,args:[] };
}

function autoLaunchSupported() {
  return ["win32", "linux"].includes(process.platform) && app.isPackaged;
}

ipcMain.handle("app:get-auto-launch", event => {
  if (!mainWindow || event.sender !== mainWindow.webContents || event.senderFrame !== mainWindow.webContents.mainFrame) {
    throw new Error("开机自启设置来源无效");
  }
  if (!autoLaunchSupported()) return { supported:false,enabled:false };
  if (process.platform === "linux") return createLinuxAutoLaunch().get();
  const settings = app.getLoginItemSettings(loginItemOptions());
  return { supported:true,enabled:Boolean(settings.openAtLogin) };
});

ipcMain.handle("app:set-auto-launch", (event,enabled) => {
  if (!mainWindow || event.sender !== mainWindow.webContents || event.senderFrame !== mainWindow.webContents.mainFrame) {
    throw new Error("开机自启设置来源无效");
  }
  if (typeof enabled !== "boolean") throw new Error("开机自启设置值无效");
  if (!autoLaunchSupported()) throw new Error("开机自启仅支持安装后的桌面版本");
  if (process.platform === "linux") return createLinuxAutoLaunch().set(enabled);
  app.setLoginItemSettings({ ...loginItemOptions(),openAtLogin:enabled });
  const settings = app.getLoginItemSettings(loginItemOptions());
  return { supported:true,enabled:Boolean(settings.openAtLogin) };
});

ipcMain.handle("app:open-data-directory", async () => {
  const target = dataRoot();
  const error = await shell.openPath(target);
  if(error) throw new Error(error);
  return target;
});

ipcMain.handle("app:open-log-directory", async () => {
  const logsRoot = path.join(dataRoot(), "logs");
  const error = await shell.openPath(logsRoot);
  if(error) throw new Error(error);
  return logsRoot;
});

ipcMain.handle("app:open-location-settings", async (event) => {
  if (!mainWindow || event.sender !== mainWindow.webContents || event.senderFrame !== mainWindow.webContents.mainFrame) {
    throw new Error("定位设置来源无效");
  }
  if (process.platform !== "win32") throw new Error("当前系统不支持 Windows 定位设置");
  await shell.openExternal("ms-settings:privacy-location");
  return true;
});

ipcMain.handle("app:get-windows-location", async (event) => {
  if (!mainWindow || event.sender !== mainWindow.webContents || event.senderFrame !== mainWindow.webContents.mainFrame) {
    throw new Error("定位请求来源无效");
  }
  if (process.platform !== "win32") throw new Error("当前系统不支持 Windows 定位");
  try {
    return await readWindowsLocation();
  } catch {
    throw new Error("无法读取 Windows 当前位置，请检查系统定位和隐私权限");
  }
});
