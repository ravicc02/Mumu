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
      <section ref="dialog" class="auth-gate" role="dialog" aria-modal="true" aria-labelledby="auth-gate-title" tabindex="-1" @keydown.tab.stop="trap" @keydown.esc.stop="waiting && emit('cancel')">
        <img class="auth-gate-logo" src="/brand/mumu.png" width="64" height="64" alt="">
        <h1 id="auth-gate-title">Mumu</h1>

        <div class="auth-gate-actions">
          <button ref="loginButton" class="button dark" type="button" :disabled="waiting || busy" @click="emit('login')">
            <LoaderCircle v-if="waiting || busy" class="spinning" :size="15" /><LogIn v-else :size="15" />{{ waiting ? "等待浏览器授权" : "登录" }}
          </button>
          <button v-if="!waiting" class="button light" type="button" :disabled="busy" @click="emit('guest')"><UserRound :size="15" />游客登录</button>
          <template v-else>
            <button class="button light" type="button" @click="emit('cancel')">取消</button>
            <button class="text-button" type="button" :disabled="busy" @click="emit('login')">重新打开</button>
          </template>
        </div>

        <p v-if="error" class="auth-gate-error" role="alert"><CircleAlert :size="16" />{{ error }}</p>
      </section>
    </div>
  </Teleport>
</template>

<style scoped>
.auth-gate-backdrop { position: fixed; inset: 0; z-index: var(--ds-z-dialog-top); display: grid; place-items: center; padding: 32px; background: var(--ds-surface-200); }
.auth-gate { display: flex; flex-direction: column; align-items: flex-start; gap: 12px; width: min(440px, 100%); outline: none; animation: auth-gate-arrive var(--ds-motion-soft) both; }
.auth-gate-logo { width: 64px; height: 64px; margin-bottom: 8px; }
.auth-gate h1 { font-size: var(--ds-text-4xl); font-weight: var(--ds-weight-strong); line-height: 1.2; letter-spacing: -.02em; }
.auth-gate-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 12px; margin-top: 8px; }
.auth-gate-actions .button { min-height: 40px; padding-inline: 20px; }
.auth-gate-error { display: flex; align-items: flex-start; gap: 8px; max-width: 38ch; margin: 4px 0 0; color: var(--ds-danger); font-size: var(--ds-text-md); line-height: var(--ds-leading-relaxed); overflow-wrap: anywhere; }
.auth-gate-error svg { flex: none; margin-top: 3px; }
.auth-gate button:focus-visible { outline: 2px solid var(--ds-brand-primary); outline-offset: 3px; }
@keyframes auth-gate-arrive { from { opacity: 0; transform: translateY(6px); } to { opacity: 1; transform: none; } }
@media (prefers-reduced-motion: reduce) { .auth-gate { animation: none; } }
</style>
