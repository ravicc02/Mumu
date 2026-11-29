import { defineConfig } from "vite";
import vue from "@vitejs/plugin-vue";
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
const { resolveDevPorts } = require("./electron/dev-ports.cjs");

const browserPreview = process.env.MUMU_BROWSER_PREVIEW === '1';
// 只在浏览器预览模式解析端口覆盖；普通开发与构建仍走原有默认值。
const ports = browserPreview ? resolveDevPorts({ packaged: false }) : null;
const previewOrigin = ports ? `http://127.0.0.1:${ports.preview}` : null;
const previewProxy = ports && {
  target: `http://127.0.0.1:${ports.bridge}`, changeOrigin: true, ws: true,
  configure(proxy) {
    const stamp = (proxyReq, req) => {
      // 同源页面请求没有 Origin 时才补齐；跨站来源绝不覆盖。
      if (!req.headers.origin && req.headers['sec-fetch-site'] === 'same-origin') proxyReq.setHeader('Origin', previewOrigin);
    };
    proxy.on('proxyReq', stamp); proxy.on('proxyReqWs', stamp);
  }
};
export default defineConfig({
  define: { 'import.meta.env.MUMU_BROWSER_PREVIEW': JSON.stringify(browserPreview) },
  base: "./",
  plugins: [vue()],
  server: {
    host: "127.0.0.1",
    port: browserPreview ? ports.preview : Number(process.env.VITE_PORT || 5174),
    ...(browserPreview ? { proxy: { '/api': previewProxy, '/__mumu': previewProxy } } : {}),
    strictPort: true,
    fs: { allow: [".."] }
  },
  build: {
    outDir: "dist"
  }
});
