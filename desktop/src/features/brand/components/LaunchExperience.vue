<script setup>
import { computed, ref } from "vue";
import { Check, CircleAlert, Copy, Download, LoaderCircle, RefreshCw } from "@lucide/vue";
import WaterMascot from "./WaterMascot.vue";
import { copyText } from "../../../app/lib/clipboard.js";

const props = defineProps({
  progress: { type: Number, default: 0 },
  message: { type: String, default: "正在启动本地服务" },
  detail: { type: String, default: "" },
  error: { type: String, default: "" },
  recovery: { type: Object, default: null },
});
const emit = defineEmits(["retry", "install"]);
const copied = ref(""), copyError = ref("");
const installing = computed(() => Boolean(props.recovery?.installing));
async function copy(command, id) {
  copied.value = ""; copyError.value = "";
  try { await copyText(command); copied.value = id; }
  catch { copyError.value = "无法复制，请选中命令后手动复制。"; }
}
const percent = computed(() => Math.max(0, Math.min(100, Math.round(props.progress))));
</script>

<template>
  <main class="launch-experience" :class="{ failed: Boolean(error) }" aria-busy="!error">
    <section class="launch-panel" aria-live="polite">
      <div class="launch-mascot">
        <WaterMascot mood="working" :water=".62" :paused="Boolean(error)" />
      </div>
      <div class="launch-copy">
        <span class="launch-product">Mumu</span>
        <h1>{{ error ? "启动未完成" : message }}</h1>
        <p v-if="error" class="launch-error"><CircleAlert :size="16" />{{ error }}</p>
      </div>
      <div
        class="launch-progress"
        :class="{ complete: percent === 100 && !error, failed: Boolean(error) }"
        role="progressbar"
        aria-label="Mumu 启动进度"
        aria-valuemin="0"
        aria-valuemax="100"
        :aria-valuenow="percent"
      >
        <span :style="{ transform: `scaleX(${percent / 100})` }"></span>
      </div>
      <div class="launch-meta">
        <span>{{ error ? "服务尚未就绪" : detail || "首次启动可能需要数秒" }}</span>
        <strong>{{ percent }}%</strong>
      </div>
      <section v-if="error && recovery" class="launch-recovery" aria-label="手动恢复">
        <div v-for="item in recovery.items" :key="item.id" class="launch-recovery-item">
          <strong>{{ item.label }}</strong>
          <p>{{ item.detail }}</p>
          <div v-if="item.command" class="launch-command">
            <code>{{ item.command }}</code>
            <button class="icon-button" type="button" :title="copied === item.id ? '已复制' : '复制手动命令'" :aria-label="'复制 ' + item.label + ' 手动命令'" @click="copy(item.command, item.id)"><Check v-if="copied === item.id" :size="15" /><Copy v-else :size="15" /></button>
          </div>
        </div>
        <div v-if="recovery.recoveryCommand" class="launch-command">
          <code>{{ recovery.recoveryCommand }}</code>
          <button class="icon-button" type="button" title="复制手动启动命令" aria-label="复制手动启动命令" @click="copy(recovery.recoveryCommand, 'startup')"><Check v-if="copied === 'startup'" :size="15" /><Copy v-else :size="15" /></button>
        </div>
        <details v-if="recovery.output"><summary>安装输出</summary><pre class="launch-output">{{ recovery.output }}</pre></details>
        <p v-if="copyError" class="launch-error" role="alert"><CircleAlert :size="16" />{{ copyError }}</p>
      </section>
      <div v-if="error" class="launch-actions">
        <button v-if="recovery?.installable" class="button light" type="button" :disabled="installing" @click="emit('install')">
          <LoaderCircle v-if="installing" class="spinning" :size="15" /><Download v-else :size="15" />{{ installing ? "正在安装" : "安装缺少的组件" }}
        </button>
        <button class="button dark" type="button" :disabled="installing" @click="emit('retry')">
          <RefreshCw :size="15" />{{ recovery ? "重新检测" : "重新启动" }}
        </button>
      </div>
    </section>
  </main>
</template>

<style scoped>
.launch-experience {
  display: grid;
  place-items: center;
  width: 100%;
  height: 100dvh;
  min-height: 560px;
  background: var(--bg);
  padding: 40px;
}

.launch-panel {
  display: grid;
  justify-items: center;
  width: min(420px, 100%);
  text-align: center;
}

.launch-mascot {
  width: 184px;
  height: 184px;
  margin-bottom: 18px;
}

.launch-copy {
  display: grid;
  justify-items: center;
  min-height: 72px;
}

.launch-product {
  color: var(--ink);
  font-size: var(--text-sm);
  font-weight: 500;
  letter-spacing: 0;
}

.launch-copy h1 {
  margin-top: 8px;
  color: var(--ink);
  font-size: var(--ds-text-3xl);
  font-weight: 500;
  line-height: 1.4;
}

.launch-copy > p {
  max-width: 360px;
  margin-top: 8px;
  color: var(--muted);
  font-size: var(--text-sm);
  line-height: 1.7;
}

.launch-error {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  color: var(--red) !important;
  text-align: left;
}

.launch-error svg {
  flex: none;
  margin-top: 2px;
}

.launch-progress {
  position: relative;
  width: min(340px, 100%);
  height: 6px;
  margin-top: 10px;
  overflow: hidden;
  border-radius: 4px;
  background: var(--surface-muted);
}

.launch-progress > span {
  display: block;
  width: 100%;
  height: 100%;
  border-radius: inherit;
  background: var(--accent);
  transform-origin: left;
  transition: transform 380ms var(--ease);
}

.launch-progress.failed > span {
  background: var(--red);
}

.launch-meta {
  display: flex;
  justify-content: space-between;
  gap: 16px;
  width: min(340px, 100%);
  margin-top: 8px;
  color: var(--muted);
  font-size: var(--text-xs);
}

.launch-meta strong {
  color: var(--ink);
  font-variant-numeric: tabular-nums;
  font-weight: 500;
}

.launch-actions { display: flex; flex-wrap: wrap; justify-content: center; gap: 10px; margin-top: 18px; }

.launch-recovery { width: min(420px, 100%); margin-top: 18px; text-align: left; }
.launch-recovery-item { border-top: 1px solid var(--line); padding: 12px 0; }
.launch-recovery-item strong { font-size: var(--text-sm); font-weight: 500; }
.launch-recovery-item p { margin-top: 4px; color: var(--muted); font-size: var(--text-xs); line-height: 1.7; overflow-wrap: anywhere; }
.launch-command { display: flex; align-items: flex-start; gap: 8px; margin-top: 8px; border: 1px solid var(--line); border-radius: var(--radius-control); background: var(--surface); padding: 8px 10px; }
.launch-command code { min-width: 0; flex: 1; overflow-wrap: anywhere; color: var(--muted); font: var(--text-xs)/1.7 "Segoe UI", sans-serif; user-select: text; }
.launch-recovery details { margin-top: 10px; font-size: var(--text-xs); color: var(--muted); }
.launch-output { max-height: 120px; overflow: auto; margin-top: 8px; background: var(--surface); padding: 10px; white-space: pre-wrap; font-size: var(--text-xs); }
.launch-recovery button:focus-visible, .launch-actions button:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
.launch-actions button:disabled { opacity: .45; cursor: not-allowed; }

@media (max-width: 640px) {
  .launch-experience { padding: 24px; }
  .launch-mascot { width: 150px; height: 150px; }
}

@media (prefers-reduced-motion: reduce) {
  .launch-progress > span { transition: none; }
}
</style>
