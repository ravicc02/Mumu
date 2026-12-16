<script setup>
import { computed, defineAsyncComponent, ref, watch } from "vue";
import { ArrowUpRight, BookOpen, Check, ClipboardList, Ellipsis, Layers3, LogIn, Trash2 } from "@lucide/vue";
import SearchField from "../../../shared/controls/SearchField.vue";
import PlatformLogo from "./PlatformLogo.vue";
import AccountAvatar from "../../accounts/components/AccountAvatar.vue";
import PlatformCapabilities from "./PlatformCapabilities.vue";
import { supportsBusiness } from "../lib/catalog.js";
import Tabs from "../../../shared/controls/Tabs.vue";
import StatusBadge from "../../../shared/controls/StatusBadge.vue";
import StatefulButton from "../../../shared/controls/StatefulButton.vue";

const props = defineProps({
  platforms: { type: Array, default: () => [] }, accounts: { type: Array, default: () => [] },
  modelValue: { type: String, default: "chaoxing" }, selectedAccountId: { type: String, default: "" },
  menuId: { type: String, default: "" }, loginAccountId: { type: String, default: "" },
  isBusy: { type: Function, default: () => false },
});
const emit = defineEmits(["update:modelValue", "add", "authorize", "delete", "menu", "menu-keydown", "assignments", "learning", "confirm-authorization"]);
const query = ref(""), filter = ref("all"), view = ref("accounts");
// 服务端授权面板由私有层提供；公开版没有该文件时不显示相关入口。
const hostedPanelLoader = Object.values(import.meta.glob("../../hosted/HostedAccountPanel.vue"))[0];
const HostedAccountPanel = hostedPanelLoader ? defineAsyncComponent(hostedPanelLoader) : null;
const hostedAvailable = Boolean(window.desktopApi?.hosted && HostedAccountPanel);
const viewTabs = computed(() => hostedAvailable && props.modelValue === "chaoxing"
  ? [{ value: "accounts", label: "授权记录" }, { value: "hosted", label: "授权链接" }]
  : []);
const platform = computed(() => props.platforms.find(item => item.name === props.modelValue));
const records = computed(() => props.accounts.filter(item => item.platform === props.modelValue));
const readyCount = computed(() => records.value.filter(item => item.status === "ready").length);
const pendingCount = computed(() => records.value.length - readyCount.value);
const tabs = computed(() => [
  { value: "all", label: "全部", count: records.value.length },
  { value: "ready", label: "已授权", count: readyCount.value },
  { value: "pending", label: "待授权", count: pendingCount.value },
]);
const filtered = computed(() => records.value.filter(item => item.name.toLocaleLowerCase().includes(query.value.trim().toLocaleLowerCase())
  && (filter.value === "all" || (filter.value === "ready" ? item.status === "ready" : item.status !== "ready"))));
const label = status => ({ ready: "已授权", new: "待授权", authorizing: "授权中", waiting: "等待登录", login_error: "授权失效" })[status] || "待授权";
const authorizing = account => props.loginAccountId === account.id || ["authorizing", "waiting"].includes(account.status);
const badgeStatus = account => authorizing(account) ? "authorizing" : account.status === "ready" ? "ready" : account.status === "login_error" ? "failed" : "waiting";
const date = value => value ? new Date(value).toLocaleString("zh-CN", { year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false }) : "尚未授权";
watch(() => props.modelValue, () => { query.value = ""; filter.value = "all"; view.value = "accounts"; });
</script>

<template>
  <main class="platform-management">
    <aside class="platform-catalog" aria-label="选择平台">
      <div class="section-title"><h2>平台</h2><span class="count">{{ platforms.length }}</span></div>
      <button v-for="item in platforms" :key="item.name" class="platform-chip" :class="{ active: modelValue === item.name }" type="button" :aria-pressed="modelValue === item.name" @click="emit('update:modelValue', item.name)">
        <PlatformLogo :platform="item.name" :size="34" /><span><strong>{{ item.label }}</strong><PlatformCapabilities :platform="item" /><small>{{ accounts.filter(account => account.platform === item.name).length }} 个账号</small></span><Check v-if="modelValue === item.name" :size="14" />
      </button>
    </aside>
    <section class="platform-accounts">
      <header class="platform-accounts-heading">
        <div class="platform-heading-identity">
          <PlatformLogo :platform="modelValue" :size="40" />
          <div class="platform-heading-copy">
            <h1>{{ platform?.label || '平台' }}</h1>
            <div class="platform-heading-meta">
              <PlatformCapabilities v-if="platform" :platform="platform" />
              <span class="platform-heading-separator" aria-hidden="true">·</span>
              <span>{{ readyCount }} 个已授权</span>
            </div>
          </div>
        </div>
        <div class="platform-heading-actions">
          <StatefulButton v-if="view !== 'hosted'" label="授权账号" :status="platform ? 'idle' : 'disabled'" @click="emit('add', modelValue)" />
        </div>
      </header>
      <Tabs v-if="viewTabs.length" v-model="view" :items="viewTabs" label="平台视图" class="platform-view-tabs" />
      <template v-if="view === 'accounts'">
      <section class="platform-record-panel" aria-label="授权记录">
      <div class="platform-account-tools">
        <div class="platform-record-title"><h2>授权记录</h2><span class="count">{{ records.length }}</span><span v-if="pendingCount" class="platform-pending-hint">{{ pendingCount }} 个待处理</span></div>
        <div class="platform-record-filters"><Tabs v-model="filter" :items="tabs" label="授权状态" /><SearchField v-model="query" label="搜索平台账号" placeholder="搜索账号" /></div>
      </div>
      <div class="platform-records">
        <table v-if="filtered.length" class="platform-account-table">
          <thead><tr><th scope="col">账号</th><th scope="col">授权状态</th><th scope="col">最近授权</th><th scope="col">操作</th></tr></thead>
          <tbody><tr v-for="account in filtered" :key="account.id" :data-account-id="account.id" :class="{ selected: account.id === selectedAccountId }">
            <td><div class="platform-record-name"><AccountAvatar :account="account" /><strong :title="account.name">{{ account.name }}</strong></div></td>
            <td><StatusBadge :status="badgeStatus(account)" :label="label(account.status)" size="sm" /><p v-if="account.last_login_error" class="platform-auth-error">{{ account.last_login_error }}</p></td>
            <td><time :datetime="account.last_login_at || undefined">{{ date(account.last_login_at) }}</time></td>
            <td><div class="platform-record-actions">
              <StatefulButton v-if="account.status !== 'ready'" label="授权" pending-label="授权中" variant="light" :status="isBusy(account.id) || authorizing(account) ? 'pending' : 'idle'" @click="emit('authorize', account)" />
              <button v-if="authorizing(account) && account.platform !== 'chaoxing'" class="button dark" type="button" @click="emit('confirm-authorization',account)"><Check :size="14" />已完成登录</button>
              <template v-else-if="account.status === 'ready'"><button v-if="supportsBusiness(account, 'assignments')" class="button light" type="button" @click="emit('assignments', account.id)"><ClipboardList :size="14" />作业<ArrowUpRight :size="12" /></button><button v-if="supportsBusiness(account, 'learning')" class="button ghost" type="button" @click="emit('learning', account.id)"><BookOpen :size="14" />网课</button></template>
              <div class="account-menu-wrap"><button class="account-more icon-button" type="button" :aria-label="`${account.name} 账号操作`" title="账号操作" aria-haspopup="menu" :aria-expanded="menuId === account.id" @click.stop="emit('menu', account.id)"><Ellipsis :size="17" /></button>
                <Transition name="menu"><div v-if="menuId === account.id" class="account-menu" role="menu" :aria-label="`${account.name} 账号操作`" @keydown="emit('menu-keydown', $event)">

                  <button role="menuitem" type="button" :disabled="isBusy(account.id) || authorizing(account)" @click.stop="emit('authorize', account)"><LogIn :size="14" />重新授权</button>

                  <button role="menuitem" type="button" class="danger" :disabled="isBusy(account.id) || authorizing(account)" @click.stop="emit('delete', account)"><Trash2 :size="14" />删除</button>
                </div></Transition>
              </div>
            </div></td>
          </tr></tbody>
        </table>
        <div v-else class="empty-state"><Layers3 :size="30" /><h3>{{ query || filter !== 'all' ? '没有匹配的账号' : '暂无授权账号' }}</h3><button v-if="query || filter !== 'all'" class="button light" type="button" @click="query = ''; filter = 'all'">清除筛选</button><button v-else class="button dark" type="button" @click="emit('add', modelValue)"><LogIn :size="14" />授权</button></div>
      </div>
      </section>
      </template>
      <component :is="HostedAccountPanel" v-else-if="HostedAccountPanel" />
    </section>
  </main>
</template>

<style scoped>
.platform-management { display: grid; grid-column: 2; grid-row: 2; grid-template-columns: 236px minmax(0,1fr); min-width: 0; min-height: 0; background: var(--surface); }
.platform-catalog { border-right: 1px solid var(--line); background: var(--bg); padding: 24px 16px; overflow-y: auto; }
.platform-catalog h2 { font-size: var(--ds-text-base); }
.platform-catalog .platform-chip { margin-top: 10px; width: 100%; min-height: 68px; }
.platform-catalog .platform-chip > span:nth-child(2) { display: grid; gap: 2px; min-width: 0; }
.platform-catalog .platform-chip { position: relative; }
.platform-catalog .platform-chip :deep(.platform-capabilities) { flex-wrap: nowrap; gap: 4px; overflow: hidden; }
.platform-catalog .platform-chip :deep(.platform-capabilities > span) { gap: 0; padding: 0 6px; border-radius: 4px; background: var(--surface-muted); font-size: var(--ds-text-xs); line-height: 18px; }
.platform-catalog .platform-chip.active :deep(.platform-capabilities > span) { background: var(--accent-soft); color: var(--accent); }
.platform-catalog .platform-chip :deep(.platform-capabilities svg) { display: none; }
.platform-catalog .platform-chip > svg { position: absolute; top: 8px; right: 8px; color: var(--accent); }
.platform-catalog .platform-chip small { margin-top: 0; }
.platform-catalog .section-title { margin-bottom: 4px; }
.platform-accounts { display: flex; flex-direction: column; min-height: 0; min-width: 0; padding: 28px 32px; }
.platform-accounts-heading { display: flex; align-items: center; justify-content: space-between; gap: 20px; padding-bottom: 24px; border-bottom: 1px solid var(--line); }
.platform-accounts-heading > div { display: flex; align-items: center; gap: 12px; }
.platform-heading-actions { flex-shrink: 0; }
.platform-view-tabs { margin-top: 16px; align-self: flex-start; }
.platform-heading-identity { min-width: 0; }
.platform-heading-copy { display: grid; gap: 4px; min-width: 0; }
.platform-accounts-heading h1 { font-size: var(--page-title); line-height: 1.25; font-weight: 600; }
.platform-heading-meta { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; color: var(--muted); font-size: var(--text-xs); }
.platform-heading-meta .platform-capabilities { color: inherit; }
.platform-heading-separator { color: var(--line-strong); }
.platform-account-tools { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 16px; padding: 24px 0 18px; }
.platform-record-title { display: flex; align-items: center; gap: 8px; min-width: 0; }
.platform-record-title h2 { font-size: var(--ds-text-md); }
.platform-pending-hint { color: var(--orange); font-size: var(--text-xs); }
.platform-record-filters { display: flex; align-items: center; gap: 16px; }
.platform-account-tools .search-field { width: 200px; }
.platform-records { flex: 1; min-height: 0; overflow: auto; padding-bottom: 24px; }
.platform-account-table { width: 100%; border-collapse: collapse; table-layout: fixed; text-align: left; }
.platform-account-table th { font-size: var(--text-xs); font-weight: 500; color: var(--muted); padding: 12px 14px; background: var(--bg); border-bottom: 1px solid var(--line); }
.platform-account-table td { padding: 20px 14px; border-bottom: 1px solid var(--line); font-size: var(--text-sm); vertical-align: middle; }
.platform-account-table th:first-child { width: 24%; }
.platform-account-table th:nth-child(2) { width: 23%; }
.platform-account-table th:nth-child(3) { width: 19%; }
.platform-account-table th:last-child { width: 34%; }
.platform-account-table tr { transition: background 150ms var(--ease); }
.platform-account-table tbody tr:hover { background: var(--bg); }
.platform-record-name { display: flex; align-items: center; gap: 10px; min-width: 0; }
.platform-record-name strong { overflow-wrap: anywhere; font-size: var(--ds-text-base); font-weight: 500; }
.platform-record-name .account-avatar { flex: none; }
.selected .platform-record-name .account-avatar { background: var(--accent-soft); color: var(--accent); }
.platform-auth-status { display: inline-flex; align-items: center; gap: 6px; color: var(--muted); white-space: nowrap; }
.platform-auth-status.ready { color: var(--green); }
.platform-auth-status.login_error { color: var(--red); }
.platform-auth-status.authorizing,.platform-auth-status.waiting { color: var(--orange); }
.platform-auth-error { max-width: 230px; margin-top: 8px; color: var(--red); font-size: var(--text-xs); line-height: 1.6; overflow-wrap: anywhere; }
.platform-account-table time { color: var(--muted); font-variant-numeric: tabular-nums; }
.platform-record-actions { display: flex; align-items: center; justify-content: flex-end; gap: 8px; }
.platform-record-actions .button { font-size: var(--text-xs); min-height: 32px; padding: 6px 10px; }
.platform-record-actions .account-menu-wrap { position: relative; top: auto; right: auto; }
.platform-record-actions .account-more { position: static; flex: none; }
.platform-account-table th:last-child { text-align: right; }
@media(max-width:1200px) { .platform-management { grid-template-columns: 224px minmax(0,1fr); } .platform-accounts { padding: 24px; } .platform-record-actions { gap: 4px; } .platform-record-actions .button { padding: 4px; } .platform-account-table td { padding: 18px 8px; } }
@media(max-width:1080px) { .platform-account-table th:nth-child(3), .platform-account-table td:nth-child(3) { display: none; } .platform-account-table th:first-child { width: 34%; } .platform-account-table th:nth-child(2) { width: 28%; } .platform-account-table th:last-child { width: 38%; } }
@media(max-width:760px) { .platform-management { display: block; overflow-y: auto; } .platform-catalog { display: flex; gap: 8px; overflow-x: auto; border-right: 0; border-bottom: 1px solid var(--line); padding: 12px 16px; } .platform-catalog .section-title { display: none; } .platform-catalog .platform-chip { flex: 0 0 190px; margin-top: 0; } .platform-accounts { padding: 20px 16px 28px; } .platform-accounts-heading { align-items: flex-start; } .platform-account-tools { align-items: flex-start; } .platform-record-filters { width: 100%; flex-wrap: wrap; gap: 10px; } .platform-account-tools .search-field { flex: 1 1 180px; width: auto; } .platform-account-table, .platform-account-table tbody, .platform-account-table tr, .platform-account-table td { display: block; width: 100%; } .platform-account-table thead { display: none; } .platform-account-table tr { display: grid; grid-template-columns: minmax(0,1fr) auto; gap: 12px; border-bottom: 1px solid var(--line); padding: 16px 0; } .platform-account-table td { display: block !important; border: 0; padding: 0; } .platform-account-table td:nth-child(2) { grid-column: 1; } .platform-account-table td:last-child { grid-column: 1 / -1; } .platform-record-actions { justify-content: flex-start; flex-wrap: wrap; } .platform-auth-error { max-width: none; } }
</style>
