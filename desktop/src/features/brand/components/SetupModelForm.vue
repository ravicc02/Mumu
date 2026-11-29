<script setup>
import { computed, onMounted, ref } from 'vue';
import { Check, CircleAlert, Download, Eye, EyeOff, LoaderCircle, Zap } from '@lucide/vue';
import { api } from '../../../app/api.js';

const emit = defineEmits(['saved']);
const form = ref({ base_url: '', api_key: '', model: '', api_format: 'openai' });
const existing = ref([]);
const catalog = ref([]);
const revealed = ref(false);
const loading = ref(true), loadFailed = ref(false);
const pending = ref(''), message = ref(''), failed = ref(false), tested = ref(false);

const urlValid = computed(() => /^https?:\/\/\S+$/.test(form.value.base_url.trim()));
const connectionReady = computed(() => urlValid.value && Boolean(form.value.api_key.trim()));
const valid = computed(() => connectionReady.value && Boolean(form.value.model.trim()));

function providerName() {
  try { return new URL(form.value.base_url.trim()).hostname.replace(/^(api|www)\./, ''); }
  catch { return '模型服务'; }
}
function request() {
  return {
    provider_id: '',
    base_url: form.value.base_url.trim(),
    api_key: form.value.api_key.trim(),
    api_format: form.value.api_format,
    use_responses_api: false,
    models: [form.value.model.trim()],
  };
}
function touched() { tested.value = false; failed.value = false; message.value = ''; }
function setFormat(value) { form.value.api_format = value; touched(); }

async function load() {
  loading.value = true; loadFailed.value = false; message.value = ''; failed.value = false;
  try {
    const config = await api.modelConfig();
    existing.value = Array.isArray(config.providers) ? config.providers.filter(item => item.base_url) : [];
  } catch (error) { loadFailed.value = true; failed.value = true; message.value = error.message; }
  finally { loading.value = false; }
}

async function perform(kind) {
  if (pending.value) return;
  pending.value = kind; failed.value = false; message.value = '';
  try {
    if (kind === 'fetch') {
      const result = await api.fetchModels({ ...request(), models: [] });
      catalog.value = result.models || [];
      message.value = catalog.value.length ? `已获取 ${catalog.value.length} 个模型，可在模型名称中选择` : '服务商没有返回模型，请直接填写模型名称';
    } else if (kind === 'test') {
      await api.testModel(request());
      tested.value = true;
      message.value = '连接成功';
    } else {
      const kept = existing.value.map(item => ({
        id: item.id || undefined, name: item.name, base_url: item.base_url, api_key: '',
        api_format: item.api_format || 'openai', use_responses_api: Boolean(item.use_responses_api), models: item.models || [],
      }));
      await api.saveModelConfig({ providers: [{ name: providerName(), ...request(), provider_id: undefined }, ...kept] });
      emit('saved');
    }
  } catch (error) { failed.value = true; tested.value = false; message.value = error.message; }
  finally { pending.value = ''; }
}

onMounted(load);
</script>

<template>
  <div v-if="loading" class="setup-model-state" role="status"><LoaderCircle class="spinning" :size="18" />正在读取模型配置</div>
  <div v-else-if="loadFailed" class="setup-model-state" role="alert">
    <CircleAlert :size="16" />{{ message }}
    <button class="button light" type="button" @click="load">重试</button>
  </div>
  <form v-else class="setup-model-form" :aria-busy="Boolean(pending)" @submit.prevent="perform('save')">
    <label class="field-label">
      <span>API 地址</span>
      <input v-model="form.base_url" type="url" inputmode="url" autocomplete="off" placeholder="https://api.example.com/v1" :disabled="Boolean(pending)" @input="touched">
    </label>

    <label class="field-label">
      <span>API 密钥</span>
      <span class="secret-field">
        <input v-model="form.api_key" aria-label="API 密钥" :type="revealed ? 'text' : 'password'" autocomplete="new-password" placeholder="输入 API 密钥" :disabled="Boolean(pending)" @input="touched">
        <button class="icon-button" type="button" :aria-label="revealed ? '隐藏密钥' : '显示密钥'" :title="revealed ? '隐藏密钥' : '显示密钥'" @click="revealed = !revealed"><component :is="revealed ? EyeOff : Eye" :size="15" /></button>
      </span>
    </label>

    <div class="field-label">
      <span id="setup-format-label">API 格式</span>
      <div class="setup-format" role="group" aria-labelledby="setup-format-label">
        <button type="button" :class="{ active: form.api_format === 'openai' }" :aria-pressed="form.api_format === 'openai'" :disabled="Boolean(pending)" @click="setFormat('openai')">OpenAI 格式</button>
        <button type="button" :class="{ active: form.api_format === 'anthropic' }" :aria-pressed="form.api_format === 'anthropic'" :disabled="Boolean(pending)" @click="setFormat('anthropic')">Anthropic 格式</button>
      </div>
    </div>

    <div class="field-label">
      <label for="setup-model-name">模型名称</label>
      <div class="setup-model-row">
        <input id="setup-model-name" v-model="form.model" list="setup-model-catalog" autocomplete="off" placeholder="your-model-name" :disabled="Boolean(pending)" @input="touched">
        <datalist id="setup-model-catalog"><option v-for="model in catalog" :key="model" :value="model" /></datalist>
        <button class="button light" type="button" :disabled="Boolean(pending) || !connectionReady" :title="connectionReady ? '从该服务商读取可用模型' : '请先填写 API 地址和密钥'" @click="perform('fetch')">
          <LoaderCircle v-if="pending === 'fetch'" class="spinning" :size="15" /><Download v-else :size="15" />获取模型
        </button>
      </div>
    </div>

    <div class="setup-model-actions">
      <button class="button light" type="button" :disabled="Boolean(pending) || !valid" @click="perform('test')">
        <LoaderCircle v-if="pending === 'test'" class="spinning" :size="15" /><Zap v-else :size="15" />测试连接
      </button>
      <button class="button dark" type="submit" :disabled="Boolean(pending) || !valid">
        <LoaderCircle v-if="pending === 'save'" class="spinning" :size="15" />保存并继续
      </button>
      <span class="setup-model-feedback" :class="{ error: failed }" role="status">
        <Check v-if="tested && !failed" :size="14" /><CircleAlert v-else-if="failed" :size="14" />{{ message }}
      </span>
    </div>
  </form>
</template>

<style scoped>
.setup-model-form { display: grid; width: min(560px, 100%); }
.setup-model-form .field-label:first-child { margin-top: 0; }
.setup-model-form .field-label > label, .setup-model-form .field-label > span:first-child { color: var(--ink); font-size: var(--text-sm); }
.setup-format { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 2px; min-height: 40px; border: 1px solid var(--line-strong); border-radius: var(--radius-pill); background: var(--bg); padding: 3px; }
.setup-format button { border: 0; border-radius: var(--radius-pill); background: transparent; color: var(--muted); font-size: var(--text-sm); }
.setup-format button.active { background: var(--accent-soft); color: var(--ink); }
.setup-format button:focus-visible { outline: 2px solid var(--accent); outline-offset: 1px; }
.setup-model-row { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 8px; }
.setup-model-row input { width: 100%; min-width: 0; height: 40px; border: 1px solid var(--line-strong); border-radius: var(--radius-control); background: var(--surface); padding: 0 12px; color: var(--ink); font-size: var(--text-sm); }
.setup-model-row input:focus { outline: 0; border-color: var(--accent); box-shadow: var(--ds-input-shadow-focus); }
.setup-model-actions { display: flex; align-items: center; flex-wrap: wrap; gap: 10px; margin-top: 26px; }
.setup-model-feedback { display: inline-flex; align-items: flex-start; gap: 6px; min-width: 0; color: var(--green); font-size: var(--text-sm); line-height: 1.6; overflow-wrap: anywhere; }
.setup-model-feedback.error { color: var(--red); }
.setup-model-feedback svg { flex: none; margin-top: 4px; }
.setup-model-state { display: flex; align-items: center; flex-wrap: wrap; gap: 10px; min-height: 80px; color: var(--muted); font-size: var(--text-sm); }
@media (max-width: 520px) { .setup-model-row { grid-template-columns: 1fr; } }
</style>
