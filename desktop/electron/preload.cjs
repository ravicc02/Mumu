const { contextBridge, ipcRenderer } = require("electron");

contextBridge.exposeInMainWorld("desktopApi", {
  platform: process.platform,
  writeClipboardText: value => ipcRenderer.invoke("app:write-clipboard-text", value),
  bootstrapState: () => ipcRenderer.invoke("app:bootstrap:get"),
  checkDependencies: () => ipcRenderer.invoke("app:bootstrap:check"),
  installDependencies: () => ipcRenderer.invoke("app:bootstrap:install"),
  getAutoLaunch: () => ipcRenderer.invoke("app:get-auto-launch"),
  setAutoLaunch: enabled => ipcRenderer.invoke("app:set-auto-launch",Boolean(enabled)),
  openExternal: url => ipcRenderer.invoke("app:open-project-link",url),
  hostedPrepare: () => ipcRenderer.invoke("app:hosted:prepare"),
  hosted: (action, payload) => ipcRenderer.invoke("app:hosted:call", action, payload),
  auth: {
    state: () => ipcRenderer.invoke("app:auth:get"),
    login: () => ipcRenderer.invoke("app:auth:login"),
    cancel: () => ipcRenderer.invoke("app:auth:cancel"),
    guest: () => ipcRenderer.invoke("app:auth:guest"),
    logout: () => ipcRenderer.invoke("app:auth:logout"),
    onChange: listener => {
      const handler = (_event, value) => listener(value);
      ipcRenderer.on("app:auth-changed", handler);
      return () => ipcRenderer.removeListener("app:auth-changed", handler);
    }
  },
  openDataDirectory: () => ipcRenderer.invoke("app:open-data-directory"),
  openLogDirectory: () => ipcRenderer.invoke("app:open-log-directory"),
  ...(process.platform === "win32" ? {
    openLocationSettings: () => ipcRenderer.invoke("app:open-location-settings"),
    getWindowsLocation: () => ipcRenderer.invoke("app:get-windows-location")
  } : {})
});
