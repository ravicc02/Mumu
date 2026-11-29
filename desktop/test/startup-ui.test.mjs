import { test } from "node:test";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";

const read = path => readFile(new URL(path, import.meta.url), "utf8");

test("startup uses a Mumu-only loading screen before the workspace", async () => {
  const [app, launch] = await Promise.all([
    read("../src/app/App.vue"),
    read("../src/features/brand/components/LaunchExperience.vue"),
  ]);
  assert.match(app, /<LaunchExperience\s+v-if="!launchComplete"/);
  assert.match(app, /<div v-show="launchComplete" class="app-shell"/);
  assert.match(app, /<h2>总控中心/);
  assert.match(launch, /<WaterMascot mood="working"/);
  assert.match(launch, /role="progressbar"/);
  assert.doesNotMatch(launch, /BrandOrbit/);
});

test("first-run setup is full screen with two steps and a compact model form", async () => {
  const [startup, form, model] = await Promise.all([
    read("../src/features/brand/components/StartupExperience.vue"),
    read("../src/features/brand/components/SetupModelForm.vue"),
    read("../src/features/settings/components/ModelConfiguration.vue"),
  ]);
  // 引导不再包含环境、浏览器与依赖库的检测或等待。
  assert.doesNotMatch(startup, /准备浏览器环境|Playwright|Browser Use|checkDependencies|installDependencies|setupEnvironment|dependency-|startup-wait/);
  assert.match(startup, /const stepLabels = \['模型服务', '平台账号'\]/);
  // 模型步骤使用独立的简化表单，不嵌入设置页的完整配置。
  assert.match(startup, /<SetupModelForm/);
  assert.doesNotMatch(startup, /ModelConfiguration/);
  assert.doesNotMatch(startup, /BrandOrbit/);
  assert.doesNotMatch(startup, /startup-wordmark|startup-mini-mascot/);
  assert.match(startup, /width: 100%; height: 100dvh/);
  assert.match(form, /placeholder="https:\/\/api\.example\.com\/v1"/);
  assert.match(form, /placeholder="your-model-name"/);
  assert.match(form, /保存并继续/);
  // 不回显设置页的高级选项；use_responses_api 是回传已有供应商的数据字段，不算界面项。
  assert.doesNotMatch(form.replace(/use_responses_api/g, ''), /reasoning|fallback|拖拽|供应商名称|Responses/i);
  assert.match(model, /placeholder="例如：My API Provider"/);
  assert.match(model, /placeholder="https:\/\/api\.example\.com\/v1"/);
  assert.match(model, /placeholder="your-model-name"/);
  assert.doesNotMatch(model, /class="reasoning-options"/);
  const slider = await read("../src/features/settings/components/ReasoningSlider.vue");
  assert.match(slider, /type="range"/);
  assert.match(slider, /saveReasoningEffort/);
});

test("missing dependencies are recovered from the launch error screen, not the first-run guide", async () => {
  const [app, launch, startup] = await Promise.all([
    read("../src/app/App.vue"),
    read("../src/features/brand/components/LaunchExperience.vue"),
    read("../src/features/brand/components/StartupExperience.vue"),
  ]);
  // 缺依赖时启动画面保留原有的一键安装与手动命令，复用 installDependencies 的权限边界。
  assert.match(app, /window\.desktopApi\.installDependencies\(\)/);
  assert.match(app, /:recovery="launchRecovery"/);
  assert.match(app, /@install="installLaunchDependencies"/);
  assert.match(launch, /安装缺少的组件/);
  assert.match(launch, /复制 ' \+ item\.label \+ ' 手动命令/);
  assert.match(launch, /v-if="error && recovery"/);
  // 只在启动被阻断时出现，首次引导不再含任何依赖安装入口。
  assert.doesNotMatch(startup, /installDependencies|安装缺少的组件|复制手动命令/);
});

test("model settings expose providers, protocol and fallback ordering", async () => {
  const model = await read("../src/features/settings/components/ModelConfiguration.vue");
  // 多供应商：左侧列表可拖拽排序，首位为默认。
  assert.match(model, /class="provider-list"/);
  assert.match(model, /v-if="index === 0" class="provider-default"/);
  assert.match(model, /dropProvider\(index\)/);
  // 协议与 Responses 开关。
  assert.match(model, /OpenAI 格式/);
  assert.match(model, /Anthropic 格式/);
  assert.match(model, /使用 Responses API/);
  assert.match(model, /use_responses_api/);
  // 供应商内模型优先级与跨供应商回退说明。
  assert.match(model, /<h4>模型优先级（至少添加一个）<\/h4>/);
  assert.match(model, /dropModel\(index\)/);
  assert.match(model, /class="model-priority-box"/);
  assert.match(model, /编辑 \$\{model\}/);
  assert.match(model, /从服务商拉取模型列表/);
  assert.doesNotMatch(model, /class="model-masthead"|class="model-facts"/);
});

test("learning workspace uses a searchable account picker", async () => {
  const source = await read("../src/features/learning/components/LearningWorkspace.vue");
  assert.match(source, /<LearningAccountPicker/);
  assert.doesNotMatch(source, /<select :value="accountId" aria-label="网课账号"/);
});
