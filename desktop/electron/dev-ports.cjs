// 开发预览端口解析。打包版一律使用固定默认值，只有明确启用覆盖的未打包开发模式才读取环境变量。
const DEFAULTS = Object.freeze({
  preview: 5175,
  bridge: 18974,
  backend: 8877,
  devWindow: 5174
});

const ENV_KEYS = Object.freeze({
  preview: 'MUMU_PREVIEW_PORT',
  bridge: 'MUMU_BRIDGE_PORT',
  backend: 'MUMU_BACKEND_PORT',
  devWindow: 'MUMU_DEV_WINDOW_PORT'
});

function readPort(env, key, fallback) {
  const raw = env?.[key];
  if (raw === undefined || raw === null || raw === '') return fallback;
  const value = Number(raw);
  if (!Number.isInteger(value) || value < 1 || value > 65535) {
    throw new Error(`${key} 必须是 1-65535 之间的整数，当前值无效`);
  }
  return value;
}

// packaged 为真时忽略所有覆盖，保证安装版行为与端口配置无关。
function resolveDevPorts({ env = process.env, packaged = false } = {}) {
  if (packaged) return { ...DEFAULTS };
  const ports = {};
  for (const [name, key] of Object.entries(ENV_KEYS)) ports[name] = readPort(env, key, DEFAULTS[name]);
  return ports;
}

function originsFor(ports) {
  return {
    previewOrigin: `http://127.0.0.1:${ports.preview}`,
    bridgeOrigin: `http://127.0.0.1:${ports.bridge}`,
    backendOrigin: `http://127.0.0.1:${ports.backend}`
  };
}

module.exports = { DEFAULTS, ENV_KEYS, resolveDevPorts, originsFor, readPort };
