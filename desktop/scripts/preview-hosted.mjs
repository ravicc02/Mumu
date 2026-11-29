import { spawn } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { createRequire } from 'node:module';
import path from 'node:path';
const require = createRequire(import.meta.url);
const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
// 与主进程共用端口解析；设置 MUMU_PREVIEW_PORT / MUMU_BRIDGE_PORT 即可并行预览。
const { resolveDevPorts } = require('../electron/dev-ports.cjs');
let ports;
try { ports = resolveDevPorts({ packaged: false }); }
catch (error) { console.error(error.message); process.exit(1); }
console.log(`浏览器预览入口 http://127.0.0.1:${ports.preview} ，开发接入端口 ${ports.bridge}`);
const child = spawn(process.execPath, [path.join(root, 'node_modules/vite/bin/vite.js')], {
  cwd: root, stdio: 'inherit', env: { ...process.env, MUMU_BROWSER_PREVIEW: '1' }
});
child.on('exit', code => process.exit(code ?? 1));
for (const signal of ['SIGINT', 'SIGTERM']) process.on(signal, () => child.kill(signal));
