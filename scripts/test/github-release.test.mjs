import {test} from 'node:test';
import assert from 'node:assert/strict';
import {assertEditableRelease, publicAssetNames} from '../github-release.mjs';

test('公开附件仅含安装包和两份校验和，不含内部验收记录',()=>{
  assert.deepEqual(publicAssetNames('0.10.0'), ['Mumu-0.10.0-windows-x64-setup.exe','Mumu-0.10.0-linux-x64.AppImage','Mumu-0.10.0-linux-amd64.deb','SHA256SUMS.txt','SHA256SUMS-linux-x64.txt']);
  assert.equal(publicAssetNames('0.10.0').some(name => /\.(json|md)$/.test(name)),false);
});

test('release reruns may update drafts but cannot overwrite published releases',()=>{
  assert.doesNotThrow(()=>assertEditableRelease(null));
  assert.doesNotThrow(()=>assertEditableRelease({isDraft:true}));
  assert.throws(()=>assertEditableRelease({isDraft:false}),/immutable/);
  assert.throws(()=>assertEditableRelease({}),/immutable/);
});
