#!/usr/bin/env node
// 私有层同步工具：把 private/ 中的闭源模块注入构建位置，或从构建位置移除。
// 公开仓库不包含 private/，因此 status/clean 在缺少私有层时必须仍可运行。
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const defaultRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');

// from 相对 private/，to 相对仓库根。
const ENTRIES = [
  { from: 'backend/hosted', to: 'backend/hosted', kind: 'tree' },
  { from: 'backend/app/hosted_bridge.py', to: 'backend/app/hosted_bridge.py' },
  { from: 'backend/app/hosted_guard.py', to: 'backend/app/hosted_guard.py' },
  { from: 'backend/test', to: 'backend/test', kind: 'tree', match: /^test_hosted_.*\.py$/ },
  { from: 'desktop/src/features/hosted', to: 'desktop/src/features/hosted', kind: 'tree' },
  { from: 'desktop/electron/hosted-runtime.cjs', to: 'desktop/electron/hosted-runtime.cjs' },
  { from: 'desktop/test/hosted-runtime.test.mjs', to: 'desktop/test/hosted-runtime.test.mjs' },
  { from: 'desktop/product.local.json', to: 'desktop/product.local.json' },
];

function root() {
  return process.env.MUMU_SYNC_ROOT ? path.resolve(process.env.MUMU_SYNC_ROOT) : defaultRoot;
}

function privateDir(base) {
  return path.join(base, 'private');
}

function walk(source, match) {
  const found = [];
  const visit = current => {
    for (const entry of fs.readdirSync(current, { withFileTypes: true })) {
      if (entry.name === '__pycache__' || entry.name === '.git') continue;
      const full = path.join(current, entry.name);
      if (entry.isDirectory()) visit(full);
      else if (!match || match.test(entry.name)) found.push(full);
    }
  };
  visit(source);
  return found;
}

export function plan(base = root()) {
  const source = privateDir(base);
  const pairs = [];
  for (const entry of ENTRIES) {
    const from = path.join(source, entry.from);
    const to = path.join(base, entry.to);
    if (entry.kind === 'tree') {
      if (!fs.existsSync(from)) continue;
      for (const file of walk(from, entry.match)) {
        pairs.push({ from: file, to: path.join(to, path.relative(from, file)) });
      }
    } else if (fs.existsSync(from)) {
      pairs.push({ from, to });
    }
  }
  return pairs;
}

function sameFile(left, right) {
  if (!fs.existsSync(left) || !fs.existsSync(right)) return false;
  return fs.readFileSync(left).equals(fs.readFileSync(right));
}

export function status(base = root()) {
  const pairs = plan(base);
  if (!pairs.length) return { privateLayer: false, layout: 'public', missing: [], stale: [], ok: true };
  const present = pairs.filter(pair => fs.existsSync(pair.to));
  // 全部未注入是正常的公开布局；只有部分注入才说明构建位置处于混合状态。
  if (!present.length) return { privateLayer: true, layout: 'public', missing: [], stale: [], ok: true };
  const missing = pairs.filter(pair => !fs.existsSync(pair.to)).map(pair => pair.to);
  const stale = present.filter(pair => !sameFile(pair.from, pair.to)).map(pair => pair.to);
  return {
    privateLayer: true,
    layout: missing.length ? 'partial' : 'hosted',
    missing,
    stale,
    ok: !missing.length && !stale.length,
  };
}

export function apply(base = root()) {
  const pairs = plan(base);
  if (!pairs.length) throw new Error('未找到 private/ 私有层，无法注入');
  for (const pair of pairs) {
    fs.mkdirSync(path.dirname(pair.to), { recursive: true });
    fs.copyFileSync(pair.from, pair.to);
  }
  return pairs.length;
}

export function clean(base = root()) {
  const pairs = plan(base);
  // 私有层缺失时仍按固定清单清理，避免公开构建残留上次注入的文件。
  let removed = 0;
  for (const entry of ENTRIES) {
    const target = path.join(base, entry.to);
    if (entry.kind === 'tree') {
      const files = fs.existsSync(target) ? walk(target, entry.match) : [];
      for (const file of files) { fs.rmSync(file); removed += 1; }
      removeEmptyDirs(target);
    } else if (fs.existsSync(target)) {
      fs.rmSync(target);
      removed += 1;
    }
  }
  return removed;
}

function removeEmptyDirs(directory) {
  if (!fs.existsSync(directory)) return;
  if (!fs.statSync(directory).isDirectory()) return;
  for (const entry of fs.readdirSync(directory, { withFileTypes: true })) {
    if (entry.isDirectory()) removeEmptyDirs(path.join(directory, entry.name));
  }
  if (!fs.readdirSync(directory).length) fs.rmdirSync(directory);
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const command = process.argv[2] || 'status';
  const base = root();
  if (command === 'apply') {
    const count = apply(base);
    console.log(`已注入 ${count} 个私有文件到构建位置`);
  } else if (command === 'clean') {
    const count = clean(base);
    console.log(`已从构建位置移除私有文件（处理 ${count} 项）`);
  } else if (command === 'status') {
    const result = status(base);
    if (!result.privateLayer) console.log('未检测到私有层，当前为开源版布局');
    else if (result.layout === 'public') console.log('私有层尚未注入，当前为开源版布局');
    else if (result.ok) console.log('私有层与构建位置一致，当前为官方版开发布局');
    else {
      for (const item of result.missing) console.log(`缺失: ${path.relative(base, item)}`);
      for (const item of result.stale) console.log(`不一致: ${path.relative(base, item)}`);
      process.exitCode = 1;
    }
  } else {
    console.error('用法: node scripts/sync-private.mjs [apply|clean|status]');
    process.exitCode = 2;
  }
}
