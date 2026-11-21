// 应用登录状态：由桌面进程持有，渲染进程只读取并发起操作。
export const gateStatuses = ["signed-out", "waiting"];

export function authBridge(source = globalThis.window) {
  const bridge = source?.desktopApi?.auth;
  return bridge && typeof bridge.state === "function" ? bridge : null;
}

// 未登录且没有选择游客时展示登录选择；浏览器预览没有桌面通道、未配置登录服务（unavailable）时不展示。
export function gateRequired(state) {
  return Boolean(state) && gateStatuses.includes(state.status);
}

export function accountSummary(state) {
  if (state?.status === "signed-in" && state.user) return { title: state.user.email, detail: "已登录", signedIn: true };
  if (state?.status === "guest") return { title: "游客", detail: "未登录，数据仅保存在本机", signedIn: false };
  if (state?.status === "waiting") return { title: "等待授权", detail: "请在浏览器中完成登录", signedIn: false };
  return { title: "未登录", detail: "", signedIn: false };
}

const fallbackMessages = {
  login: "无法发起登录，请重试。",
  cancel: "无法取消登录。",
  guest: "无法进入游客模式，请重试。",
  logout: "退出登录失败，请重试。",
};

// 包装桌面通道：成功更新状态，失败返回简短可行动的错误，不抛出到界面层。
export function createAuthSession(bridge, { onState, onError } = {}) {
  let disposed = false, unsubscribe = null;
  const apply = value => { if (!disposed && value) onState?.(value); return value; };

  async function run(action) {
    onError?.("");
    try { return apply(await bridge[action]()); }
    catch (failure) { onError?.(failure?.message && !/^Error invoking/.test(failure.message) ? failure.message : fallbackMessages[action]); return null; }
  }

  return {
    async start() {
      unsubscribe = bridge.onChange?.(apply) || null;
      try { apply(await bridge.state()); }
      catch { /* 桌面进程未就绪时保持未知状态，不展示登录选择 */ }
    },
    login: () => run("login"),
    cancel: () => run("cancel"),
    guest: () => run("guest"),
    logout: () => run("logout"),
    dispose() { disposed = true; unsubscribe?.(); },
  };
}
