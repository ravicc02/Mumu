<script setup>
import { ref } from "vue";
import { Search, X } from "@lucide/vue";

defineProps({ label: { type: String, required: true }, placeholder: String, clearLabel: String });
const query = defineModel({ type: String, required: true });
const input = ref(null);
function clear(event) {
  if (event.isComposing || !query.value) return;
  event.stopPropagation();
  query.value = "";
  input.value?.focus();
}
</script>

<template>
  <div class="search-field">
    <Search :size="15" aria-hidden="true" />
    <input ref="input" v-model="query" :aria-label="label" :placeholder="placeholder || label" @keydown.esc="clear">
    <button v-if="query" class="icon-button" type="button" :aria-label="clearLabel || '清除搜索'" title="清除搜索 (Esc)" @click="clear"><X :size="14" /></button>
  </div>
</template>
