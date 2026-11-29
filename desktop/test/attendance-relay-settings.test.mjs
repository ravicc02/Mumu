import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';

const source = await readFile(
  new URL('../src/features/settings/components/AttendanceDomainSettings.vue', import.meta.url),
  'utf8',
);
const template = source.slice(source.indexOf('<template>'), source.indexOf('<style'));

test('official mode applies directly and can test without exposing address or secret controls', () => {
  assert.match(source, /const mode = ref\('official'\)/);
  assert.match(source, /官方中继服务/);
  assert.match(source, /自定义中继服务/);
  assert.match(source, /saveAttendanceRelay\(\{ mode: 'official' \}\)/);
  assert.match(source, /official_available !== false/);
  assert.match(source, /official_configured === false/);
  const customBlock = template.match(/<template v-if="customMode">([\s\S]+?)<\/template>/)[1];
  const officialFooter = template.match(/<footer v-else-if="!officialMissing"[\s\S]+?<\/footer>/)[0];
  for (const control of ['中继服务地址', '管理密钥', '保存配置']) {
    assert.ok(customBlock.includes(control), control + ' 应在自定义分支内');
    assert.ok(!officialFooter.includes(control), control + ' 不应在官方分支');
  }
  assert.match(officialFooter, /@click="test"[\s\S]*测试连接/);
  assert.match(source, /testAttendanceRelay\(customMode\.value \? payload\(\) : \{ mode: 'official' \}\)/);
  assert.match(template, /正在切换到官方中继服务/);
  assert.doesNotMatch(source, /xxt\.[a-z]+\.(cc|xyz)/);
});

test('switching to official is confirmed by the backend and rolls back on failure', () => {
  assert.match(source, /if \(appliedMode\.value === 'official'\) return;/);
  assert.match(source, /status\.value = \{ \.\.\.status\.value, \.\.\.saved \}/);
  assert.match(source, /catch \(cause\) \{\s*mode\.value = 'custom';/);
});

test('choosing custom does not change the applied config and starts empty on first use', () => {
  assert.match(source, /baseUrl\.value = savedCustomMode\.value \? \(status\.value\.base_url \|\| ''\) : '';/);
  assert.match(source, /reusesSavedSecret/);
  assert.match(source, /:disabled="Boolean\(busy\) \|\| !dirty \|\| !customReady"/);
  assert.doesNotMatch(source, /secret\.value = status/);
});
