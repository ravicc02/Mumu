#!/usr/bin/env node
// 检查公开仓库中不应出现的部署信息：真实域名、证书路径、公网地址、私钥。
// 私有层 private/ 与构建产物不在检查范围内。
import fs from 'node:fs';
import path from 'node:path';
import { createHash } from 'node:crypto';
import { execFileSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

const defaultRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const OCTET = '(?:25[0-5]|2[0-4]\\d|1\\d\\d|[1-9]?\\d)';
const IPV4 = new RegExp(`(?<![\\d.])${OCTET}\\.${OCTET}\\.${OCTET}\\.${OCTET}(?![\\d.])`, 'g');

const DOMAIN = /\b(?:[a-z\d](?:[a-z\d-]*[a-z\d])?\.)+[a-z]{2,}\b/gi;
// Match project domains without publishing the configured hostnames in the scanner.
const blockedDomains = new Set([
  '5fa2187eee020375460762694e641ad4ceeb759f5823118c039f0e85d3715b9e',
  'c7c2eb3ae2ebe6190a09ff3b9938af66b57c9680827d33da088e2fdff4c15383',
]);
const SKIP_DIRS = new Set(['.git', 'private', 'node_modules', 'dist', 'build', 'release', '.venv', '__pycache__', '.newmax']);
const SKIP_FILES = /(\.log|\.sqlite3?(-shm|-wal)?|\.png|\.jpg|\.ico|\.exe|\.AppImage|\.deb|\.zip)$/i;

function isPrivateAddress(value) {
  const parts = value.split('.').map(Number);
  return parts[0] === 127 || parts[0] === 10 || parts[0] === 0
    || (parts[0] === 192 && parts[1] === 168)
    || (parts[0] === 172 && parts[1] >= 16 && parts[1] <= 31)
    || (parts[0] === 169 && parts[1] === 254)
    || value === '255.255.255.255';
}

// 图标 SVG 的路径数据也会出现形如 3.95.29.25 的坐标，因此公网地址必须出现在网络配置上下文里。
const ADDRESS_CONTEXT = /(?:\bhost(?:name)?\b|\baddress\b|\bip\b|\bserver_name\b|\bremote_addr\b|\bproxy_pass\b|https?:\/\/|wss?:\/\/)/i;

// 返回 [{ file, line, rule, match }]
export function scanText(text, domains = blockedDomains) {
  const hits = [];
  const lines = text.split(/\r?\n/);
  lines.forEach((line, index) => {
    for (const [domain] of line.matchAll(DOMAIN)) {
      const labels = domain.toLowerCase().split('.');
      if (labels.slice(0, -1).some((_, offset) => domains.has(
        createHash('sha256').update(labels.slice(offset).join('.')).digest('hex'),
      ))) hits.push({ line: index + 1, rule: 'real-domain', match: domain });
    }
    // 模板允许 example.com 占位证书路径；真实域名证书路径才算泄漏。
    if (/\/etc\/letsencrypt\/live\/(?!example\.com\/)[^/\s]+/.test(line)) hits.push({ line: index + 1, rule: 'certificate-path', match: '/etc/letsencrypt/' });
    if (/BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY/.test(line)) hits.push({ line: index + 1, rule: 'private-key', match: 'PRIVATE KEY' });
    if (ADDRESS_CONTEXT.test(line)) {
      for (const match of line.matchAll(IPV4)) {
        if (!isPrivateAddress(match[0])) hits.push({ line: index + 1, rule: 'public-address', match: match[0] });
      }
    }
  });
  return hits;
}

function listFiles(base) {
  try {
    const output = execFileSync('git', ['-C', base, 'ls-files'], { encoding: 'utf8' });
    return output.split(/\r?\n/).filter(Boolean);
  } catch {
    const found = [];
    const visit = current => {
      for (const entry of fs.readdirSync(current, { withFileTypes: true })) {
        if (entry.isDirectory()) {
          if (!SKIP_DIRS.has(entry.name)) visit(path.join(current, entry.name));
        } else if (!SKIP_FILES.test(entry.name)) {
          found.push(path.relative(base, path.join(current, entry.name)).split(path.sep).join('/'));
        }
      }
    };
    visit(base);
    return found;
  }
}

export function scan(base = defaultRoot, files = listFiles(base), domains = blockedDomains) {
  const findings = [];
  for (const relative of files) {
    const full = path.join(base, relative);
    if (!fs.existsSync(full) || fs.statSync(full).isDirectory()) continue;
    if (relative.split('/').some(part => SKIP_DIRS.has(part))) continue;
    if (SKIP_FILES.test(relative)) continue;
    let text;
    try { text = fs.readFileSync(full, 'utf8'); } catch { continue; }
    for (const hit of scanText(text, domains)) findings.push({ file: relative, ...hit });
  }
  return findings;
}

// 已存在且暂不处理的命中登记在 baseline 中；它们仍会被列出，但不阻塞提交。
export function partition(findings, baseline = []) {
  const known = new Set(baseline);
  return {
    active: findings.filter(item => !known.has(`${item.file}:${item.rule}`)),
    legacy: findings.filter(item => known.has(`${item.file}:${item.rule}`)),
  };
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const base = process.env.MUMU_BOUNDARY_ROOT ? path.resolve(process.env.MUMU_BOUNDARY_ROOT) : defaultRoot;
  const baselinePath = path.join(base, 'scripts', 'private-boundary-baseline.json');
  let baseline = [];
  try { baseline = JSON.parse(fs.readFileSync(baselinePath, 'utf8')); } catch { /* 无基线文件 */ }
  const { active, legacy } = partition(scan(base), baseline);
  for (const item of legacy) console.warn(`[遗留] ${item.file}:${item.line} ${item.rule} ${item.match}`);
  if (!active.length) {
    console.log(legacy.length ? `无新增泄漏；遗留 ${legacy.length} 处待清理` : '未发现公开仓库中的部署敏感信息');
  } else {
    for (const item of active) console.error(`${item.file}:${item.line} [${item.rule}] ${item.match}`);
    console.error(`共 ${active.length} 处新增，请移到 private/ 后再提交`);
    process.exitCode = 1;
  }
}
