// 仅开发环境使用；凭据留在主进程，浏览器只访问同源代理。
const http = require('node:http');
const { resolveDevPorts, originsFor } = require('./dev-ports.cjs');
const defaults = resolveDevPorts({ packaged: false });
const PORT = defaults.bridge;
const ORIGIN = originsFor(defaults).previewOrigin;
function allowed(req, { origin = ORIGIN, port = PORT } = {}) {
  return req.headers.host === `127.0.0.1:${port}` &&
    req.headers.origin === origin &&
    !['cross-site', 'same-site'].includes(req.headers['sec-fetch-site']);
}
function createDevPreview({ invoke, localKey, origin = ORIGIN, port = PORT, backendPort = defaults.backend }) {
  const backend = { hostname: '127.0.0.1', port: backendPort };
  const server = http.createServer(async (req, res) => {
    res.setHeader('Cache-Control', 'no-store');
    if (!allowed(req, { origin, port })) { res.writeHead(403); res.end(); return; }
    if (req.url.startsWith('/api/')) {
      const headers = { ...req.headers, host: `127.0.0.1:${backendPort}`, 'x-mumu-local-key': localKey() };
      delete headers.cookie;
      delete headers.authorization;
      const upstream = http.request({ ...backend, path: req.url, method: req.method, headers }, response => {
        const outgoing = { ...response.headers };
        delete outgoing['set-cookie'];
        res.writeHead(response.statusCode, outgoing); response.pipe(res);
      });
      upstream.on('error', () => { if (!res.headersSent) res.writeHead(503); res.end(); });
      req.on('aborted', () => upstream.destroy());
      req.pipe(upstream); return;
    }
    if (req.url !== '/__mumu/call' || req.method !== 'POST' || !req.headers['content-type']?.startsWith('application/json')) {
      res.writeHead(404); res.end(); return;
    }
    let body = '';
    try {
      for await (const chunk of req) { body += chunk; if (body.length > 65536) { res.writeHead(413); res.end(); return; } }
      const { method, args = [] } = JSON.parse(body);
      const result = await invoke(method, args);
      res.setHeader('Content-Type', 'application/json');
      res.end(JSON.stringify({ result }));
    } catch {
      res.writeHead(400, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ error: '开发连接操作失败，请检查桌面登录状态及本地服务。' }));
    }
  });
  server.on('upgrade', (req, socket, head) => {
    if (!allowed(req, { origin, port }) || !req.url.startsWith('/api/')) { socket.destroy(); return; }
    const headers = { ...req.headers, host: `127.0.0.1:${backendPort}`, 'x-mumu-local-key': localKey() };
    delete headers.cookie; delete headers.authorization;
    const upstream = http.request({ ...backend, path: req.url, headers });
    upstream.on('upgrade', (response, remote, data) => {
      socket.write('HTTP/1.1 101 Switching Protocols\r\n' + Object.entries(response.headers).map(([key, value]) => `${key}: ${value}\r\n`).join('') + '\r\n');
      if (head.length) remote.write(head);
      if (data.length) socket.write(data);
      remote.pipe(socket); socket.pipe(remote);
      socket.on('error', () => remote.destroy()); remote.on('error', () => socket.destroy());
      socket.on('close', () => remote.destroy());
    });
    upstream.on('response', response => { response.resume(); socket.destroy(); });
    upstream.on('error', () => socket.destroy());
    socket.on('close', () => upstream.destroy()); upstream.end();
  });
  return server;
}
module.exports = { createDevPreview, allowed, PORT, ORIGIN };
