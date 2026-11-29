// 由 Vite 显式启用，生产构建始终移除。
export async function installDevPreview() {
  if (!import.meta.env.DEV || !import.meta.env.MUMU_BROWSER_PREVIEW || window.desktopApi) return;
  const call = async (method, ...args) => {
    const response = await fetch('/__mumu/call', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ method, args }) });
    const payload = await response.json();
    if (!response.ok) throw new Error(payload.error || '开发连接不可用，请启动桌面开发进程。');
    return payload.result;
  };
  window.desktopApi = {
    platform: 'browser',
    bootstrapState: () => call('bootstrap', 'get'),
    checkDependencies: () => call('bootstrap', 'check'),
    hostedPrepare: () => call('prepare'),
    hosted: (action, payload) => call('hosted', action, payload),
    auth: {
      state: () => call('auth', 'state'), login: () => call('auth', 'login'),
      cancel: () => call('auth', 'cancel'), guest: () => call('auth', 'guest'), logout: () => call('auth', 'logout'),
      onChange(listener) {
        let active = true, pending = false, previous = '';
        const timer = setInterval(async () => {
          if (pending) return;
          pending = true;
          try { const state = await call('auth', 'state'); const value = JSON.stringify(state); if (active && value !== previous) { previous = value; listener(state); } }
          catch { /* 断连由业务请求显示，不伪造登录状态。 */ }
          finally { pending = false; }
        }, 1500);
        return () => { active = false; clearInterval(timer); };
      }
    },
    getAutoLaunch: async () => ({ supported: false, enabled: false }),
    openExternal: url => call('openExternal', url),
    writeClipboardText: value => navigator.clipboard.writeText(value)
  };
}
