import { createApp } from "vue";
import { installDevPreview } from "./lib/dev-preview.js";
import "../styles/tokens.css";
import "../styles/workbench.css";
import "../styles/mascot.css";
import "../styles/settings.css";
import "../styles/design-system.css";
import "../styles/polish.css";
import { applyAppearance, loadAppearance, watchSystemTheme } from "./lib/appearance.js";

applyAppearance(loadAppearance());
watchSystemTheme(loadAppearance);

// 鼠标操作不显示焦点框，键盘操作恢复。
const root = document.documentElement;
root.setAttribute("data-pointer-focus", "");
addEventListener("pointerdown", () => root.setAttribute("data-pointer-focus", ""), true);
addEventListener("keydown", event => {
  if (!event.ctrlKey && !event.metaKey && !event.altKey && event.key !== "Shift") root.removeAttribute("data-pointer-focus");
}, true);

// 托管根界面由私有层提供；公开版没有该文件时仍挂载普通应用。
installDevPreview().then(() => {
  const hostedRootLoader = import.meta.glob("../features/hosted/HostedRoot.vue")["../features/hosted/HostedRoot.vue"];
  if (window.desktopApi?.hostedPrepare && hostedRootLoader) {
    hostedRootLoader().then(module => createApp(module.default).mount("#app"));
  } else {
    import("./App.vue").then(module => createApp(module.default).mount("#app"));
  }
});
