import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { apply, clean, plan, status } from '../sync-private.mjs';

function fixture({ withPrivate = true } = {}) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'mumu-sync-'));
  if (withPrivate) {
    const write = (relative, content) => {
      const target = path.join(root, 'private', relative);
      fs.mkdirSync(path.dirname(target), { recursive: true });
      fs.writeFileSync(target, content);
    };
    write('backend/hosted/app.py', 'hosted\n');
    write('backend/hosted/web/page.html', 'page\n');
    write('backend/app/hosted_bridge.py', 'bridge\n');
    write('backend/app/hosted_guard.py', 'guard\n');
    write('backend/test/test_hosted_api.py', 'http\n');
    write('backend/test/test_unrelated.py', 'keep\n');
    write('desktop/src/features/hosted/Root.vue', 'root\n');
    write('desktop/electron/hosted-runtime.cjs', 'runtime\n');
    write('desktop/product.local.json', '{"website":"https://internal.example"}\n');
  }
  fs.mkdirSync(path.join(root, 'backend', 'app'), { recursive: true });
  fs.writeFileSync(path.join(root, 'backend', 'app', 'public.py'), 'public\n');
  return root;
}

test('apply 把私有层复制到构建位置并保持目录结构', () => {
  const root = fixture();
  const count = apply(root);
  assert.equal(count, 8);
  assert.equal(fs.readFileSync(path.join(root, 'backend/hosted/web/page.html'), 'utf8'), 'page\n');
  assert.equal(fs.readFileSync(path.join(root, 'desktop/src/features/hosted/Root.vue'), 'utf8'), 'root\n');
  assert.equal(fs.readFileSync(path.join(root, 'desktop/product.local.json'), 'utf8').includes('internal.example'), true);
  // 未登记的私有测试文件不应被注入。
  assert.equal(fs.existsSync(path.join(root, 'backend/test/test_unrelated.py')), false);
});

test('status 在一致时通过，篡改或缺失时报告', () => {
  const root = fixture();
  apply(root);
  assert.deepEqual(status(root), { privateLayer: true, layout: 'hosted', missing: [], stale: [], ok: true });

  fs.writeFileSync(path.join(root, 'backend/app/hosted_bridge.py'), 'edited\n');
  const edited = status(root);
  assert.equal(edited.ok, false);
  assert.equal(edited.stale.length, 1);

  fs.rmSync(path.join(root, 'desktop/electron/hosted-runtime.cjs'));
  const missing = status(root);
  assert.equal(missing.layout, 'partial');
  assert.equal(missing.missing.length, 1);
});

test('清理后 status 报告开源版布局', () => {
  const root = fixture();
  apply(root);
  clean(root);
  assert.deepEqual(status(root), { privateLayer: true, layout: 'public', missing: [], stale: [], ok: true });
});

test('clean 只移除私有文件，保留公开内容', () => {
  const root = fixture();
  apply(root);
  clean(root);
  assert.equal(fs.existsSync(path.join(root, 'backend/hosted')), false);
  assert.equal(fs.existsSync(path.join(root, 'backend/app/hosted_bridge.py')), false);
  assert.equal(fs.existsSync(path.join(root, 'backend/test/test_hosted_api.py')), false);
  assert.equal(fs.existsSync(path.join(root, 'desktop/product.local.json')), false);
  assert.equal(fs.readFileSync(path.join(root, 'backend/app/public.py'), 'utf8'), 'public\n');
});

test('缺少私有层时 status 标记为开源版，clean 仍可执行，apply 明确失败', () => {
  const root = fixture({ withPrivate: false });
  const result = status(root);
  assert.equal(result.privateLayer, false);
  assert.equal(result.ok, true);
  assert.equal(plan(root).length, 0);
  assert.doesNotThrow(() => clean(root));
  assert.throws(() => apply(root), /未找到 private/);
});

test('缺少私有层时 clean 仍能清理上次注入的残留', () => {
  const root = fixture();
  apply(root);
  fs.rmSync(path.join(root, 'private'), { recursive: true, force: true });
  clean(root);
  assert.equal(fs.existsSync(path.join(root, 'backend/hosted')), false);
  assert.equal(fs.existsSync(path.join(root, 'desktop/electron/hosted-runtime.cjs')), false);
});
