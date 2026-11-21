<script setup>
import { computed, nextTick, onMounted, ref, watch } from "vue";
import { CircleAlert, LoaderCircle, LogIn, UserRound } from "@lucide/vue";

const props = defineProps({ status: { type: String, default: "signed-out" }, error: { type: String, default: "" }, busy: Boolean });
const emit = defineEmits(["login", "cancel", "guest"]);
const dialog = ref(null), loginButton = ref(null);
const waiting = computed(() => props.status === "waiting");

watch(waiting, async value => { await nextTick(); (value ? dialog.value : loginButton.value)?.focus(); });
onMounted(() => loginButton.value?.focus());

function trap(event) {
  const nodes = [...dialog.value.querySelectorAll("button:not(:disabled)")];
  const first = nodes[0], last = nodes.at(-1);
  if (!nodes.length) { event.preventDefault(); return; }
  if (event.shiftKey && [dialog.value, first].includes(document.activeElement)) { event.preventDefault(); last.focus(); }
  else if (!event.shiftKey && [dialog.value, last].includes(document.activeElement)) { event.preventDefault(); first.focus(); }
}
</script>

<template>
  <Teleport to="body">
    <div class="auth-gate-backdrop">
      <section ref="dialog" class="auth-gate" role="dialog" aria-modal="true" aria-labelledby="auth-gate-title" aria-describedby="auth-gate-description" tabindex="-1" @keydown.tab.stop="trap" @keydown.esc.stop="waiting && emit('cancel')">
        <img class="auth-gate-logo" src="/brand/mumu.png" width="64" height="64" alt="">
        <h1 id="auth-gate-title">欢迎使用 Mumu</h1>
        <p id="auth-gate-description">{{ waiting ? "已在浏览器打开登录页，完成授权后会自动回到这里。" : "登录后在浏览器中完成授权，也可以先以游客身份进入。" }}</p>

        <div class="auth-gate-actions">
          <button ref="loginButton" class="button dark" type="button" :disabled="waiting || busy" @click="emit('login')">
            <LoaderCircle v-if="waiting || busy" class="spinning" :size="15" /><LogIn v-else :size="15" />{{ waiting ? "等待浏览器授权" : "登录" }}
          </button>
          <button v-if="!waiting" class="button light" type="button" :disabled="busy" @click="emit('guest')"><UserRound :size="15" />游客登录</button>
          <button v-else class="button light" type="button" @click="emit('cancel')">取消</button>
        </div>

        <p v-if="error" class="auth-gate-error" role="alert"><CircleAlert :size="16" />{{ error }}</p>
        <p v-else-if="waiting" class="auth-gate-note" role="status">没有自动打开？回到应用点“取消”后重新登录。</p>
        <p v-else class="auth-gate-note">游客身份可随时在设置的账户页登录。</p>
      </section>
    </div>
  </Teleport>
</template>

<style scoped>
.auth-gate-backdrop { position: fixed; inset: 0; z-index: var(--ds-z-dialog-top); display: grid; place-items: center; padding: 32px; background: var(--ds-surface-200); }
.auth-gate { display: flex; flex-direction: column; align-items: flex-start; gap: 12px; width: min(440px, 100%); outline: none; animation: auth-gate-arrive var(--ds-motion-soft) both; }
.auth-gate-logo { width: 64px; height: 64px; margin-bottom: 8px; }
.auth-gate h1 { font-size: var(--ds-text-3xl); font-weight: var(--ds-weight-strong); line-height: 1.3; }
.auth-gate p { max-width: 38ch; color: var(--ds-text-secondary); font-size: var(--ds-text-md); line-height: var(--ds-leading-relaxed); }
.auth-gate-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 12px; margin-top: 12px; }
.auth-gate-actions .button { min-height: 40px; padding-inline: 20px; }
.auth-gate-note { margin-top: 4px; font-size: var(--ds-text-sm) !important; }
.auth-gate-error { display: flex; align-items: flex-start; gap: 8px; margin-top: 4px; color: var(--ds-danger) !important; font-size: var(--ds-text-md); overflow-wrap: anywhere; }
.auth-gate-error svg { flex: none; margin-top: 3px; }
.auth-gate button:focus-visible { outline: 2px solid var(--ds-brand-primary); outline-offset: 3px; }
@keyframes auth-gate-arrive { from { opacity: 0; transform: translateY(6px); } to { opacity: 1; transform: none; } }
@media (prefers-reduced-motion: reduce) { .auth-gate { animation: none; } }
</style>
