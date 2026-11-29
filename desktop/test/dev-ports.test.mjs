import test from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
const require = createRequire(import.meta.url);
const { DEFAULTS, resolveDevPorts, originsFor } = require('../electron/dev-ports.cjs');
test('未设置覆盖时保持原有默认端口', () => {
  assert.deepEqual(resolveDevPorts({ env: {}, packaged: false }), { preview: 5175, bridge: 18974, backend: 8877, devWindow: 5174 });
  assert.deepEqual(DEFAULTS, { preview: 5175, bridge: 18974, backend: 8877, devWindow: 5174 });
});
test('开发模式可覆盖预览、桥接、后端和开发窗口端口', () => {
  const ports = resolveDevPorts({ env: { MUMU_PREVIEW_PORT: '5275', MUMU_BRIDGE_PORT: '18975', MUMU_BACKEND_PORT: '8977', MUMU_DEV_WINDOW_PORT: '5274' }, packaged: false });
  assert.deepEqual(ports, { preview: 5275, bridge: 18975, backend: 8977, devWindow: 5274 });
  assert.deepEqual(originsFor(ports), { previewOrigin: 'http://127.0.0.1:5275', bridgeOrigin: 'http://127.0.0.1:18975', backendOrigin: 'http://127.0.0.1:8977' });
});
test('空值视为未设置', () => {
  assert.deepEqual(resolveDevPorts({ env: { MUMU_PREVIEW_PORT: '', MUMU_BACKEND_PORT: undefined, MUMU_BRIDGE_PORT: null }, packaged: false }), DEFAULTS);
});
test('打包版忽略所有端口覆盖', () => {
  const env = { MUMU_PREVIEW_PORT: '5275', MUMU_BRIDGE_PORT: '18975', MUMU_BACKEND_PORT: '8977', MUMU_DEV_WINDOW_PORT: '5274' };
  assert.deepEqual(resolveDevPorts({ env, packaged: true }), DEFAULTS);
  // 打包版甚至不因为非法值抛错，安装版行为与端口环境变量无关。
  assert.deepEqual(resolveDevPorts({ env: { MUMU_PREVIEW_PORT: 'abc' }, packaged: true }), DEFAULTS);
});
test('非法端口值明确报错', () => {
  for (const value of ['0', '65536', 'abc', '1.5', '-1']) {
    assert.throws(() => resolveDevPorts({ env: { MUMU_BRIDGE_PORT: value }, packaged: false }), /MUMU_BRIDGE_PORT/);
  }
});
