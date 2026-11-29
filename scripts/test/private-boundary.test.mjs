import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createHash } from 'node:crypto';
import { partition, scan, scanText } from '../check-private-boundary.mjs';

const internalHost = 'blocked.example.test';
const domains = new Set([createHash('sha256').update(internalHost).digest('hex')]);
const certificate = ['', 'etc', 'letsencrypt', 'live', ''].join('/');

function fixture(files) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'mumu-boundary-'));
  for (const [relative, content] of Object.entries(files)) {
    const target = path.join(root, relative);
    fs.mkdirSync(path.dirname(target), { recursive: true });
    fs.writeFileSync(target, content);
  }
  return root;
}

test('命中真实域名、证书路径与公网地址', () => {
  const hits = scanText([
    `origin = "https://test.${internalHost}"`,
    `ssl_certificate ${certificate}${internalHost}/fullchain.pem`,
    `host ${[203, 0, 113, 24].join('.')}`,
    ['-----BEGIN RSA', 'PRIVATE KEY-----'].join(' '),
  ].join('\n'), domains);
  const rules = [...new Set(hits.map(hit => hit.rule))].sort();
  assert.deepEqual(rules, ['certificate-path', 'private-key', 'public-address', 'real-domain']);
});

test('示例证书路径不算泄漏，真实域名证书路径才算', () => {
  assert.deepEqual(scanText('ssl_certificate /etc/letsencrypt/live/example.com/fullchain.pem'), []);
  const hits = scanText(`ssl_certificate ${certificate}test.${internalHost}/fullchain.pem`);
  assert.ok(hits.some(hit => hit.rule === 'certificate-path'));
});

test('baseline 中的既有命中被列为遗留，不阻塞新提交', () => {
  const findings = [
    { file: 'deploy/old.conf', line: 1, rule: 'real-domain', match: 'x' },
    { file: 'deploy/new.conf', line: 2, rule: 'real-domain', match: 'y' },
  ];
  const { active, legacy } = partition(findings, ['deploy/old.conf:real-domain']);
  assert.equal(legacy.length, 1);
  assert.equal(active.length, 1);
  assert.equal(active[0].file, 'deploy/new.conf');
});

test('不把回环、私有网段和 SVG 坐标误判为泄漏', () => {
  const text = [
    'http://127.0.0.1:8890',
    'http://127.0.0.1:5174',
    '0.0.0.0',
    '192.168.1.2',
    '10.0.0.5',
    '172.16.3.9',
    'path d="M8 0c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38 2.33.66.07-.52 1.23 1.87.87 3.95.29.25"',
  ].join('\n');
  assert.deepEqual(scanText(text), []);
});

test('跳过 private 目录与二进制文件', () => {
  const root = fixture({
    'README.md': 'public\n',
    'private/deploy/nginx.conf': `server_name ${internalHost};\n`,
    'docs/picture.png': internalHost,
    'public.example.conf': 'server_name example.com;\n',
  });
  assert.deepEqual(scan(root, undefined, domains), []);
});

test('报告位置与规则，供提交前定位', () => {
  const root = fixture({ 'deploy/site.conf': `server_name ${internalHost};\n` });
  const findings = scan(root, undefined, domains);
  assert.equal(findings.length, 1);
  assert.equal(findings[0].file, 'deploy/site.conf');
  assert.equal(findings[0].line, 1);
  assert.equal(findings[0].rule, 'real-domain');
});
