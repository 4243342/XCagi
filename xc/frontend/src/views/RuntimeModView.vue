<script setup lang="ts">
import { onBeforeUnmount, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useAccountProfileStore } from '@/stores/accountProfile'
import { apiFetch } from '@/utils/apiBase'
import { getAuthSessionEpoch } from '@/utils/authSessionCache'
import { createRuntimeModSdk, loadRuntimeMod, type RuntimeModMetadata } from '@/utils/runtimeModSdk'

const props = defineProps<{ modId: string }>()
const element = ref<HTMLElement>()
const error = ref('')
const loading = ref(true)
const receiptStatus = ref('')
const route = useRoute()
const router = useRouter()
const account = useAccountProfileStore()
let generation = 0
let cleanup: (() => void) | undefined
let pending: AbortController | undefined

function safelyUnmount(unmount?: () => void) {
  try { unmount?.() } catch {
    // A failed extension cleanup must not abort the host's account/route transition.
    console.warn('[runtime-mod] extension cleanup failed')
  }
}

function dispose() {
  pending?.abort()
  pending = undefined
  try { safelyUnmount(cleanup) } finally {
    cleanup = undefined
    element.value?.replaceChildren()
  }
}

watch(() => [element.value, props.modId, route.fullPath, getAuthSessionEpoch(), account.tenantId, account.localUserId, account.marketUserId, account.impersonatingMarketUserId, account.tenantIsOwner, account.isAdminAccount, account.permissions.slice().sort().join('\u0000')], async () => {
  const current = ++generation
  dispose()
  const base = `/mod/${props.modId}`
  if (!element.value || (route.path !== base && !route.path.startsWith(base + '/'))) return
  loading.value = true
  error.value = ''
  receiptStatus.value = ''
  const controller = new AbortController()
  pending = controller
  try {
    const response = await apiFetch(`/api/mods/runtime/${encodeURIComponent(props.modId)}`, { signal: controller.signal })
    const body = await response.json()
    if (!response.ok || body.success !== true) throw new Error(typeof body.detail === 'string' ? body.detail : '无法验证当前扩展或账号权限')
    if (current !== generation || controller.signal.aborted) return
    const metadata = body.data as RuntimeModMetadata
    if (metadata.mod_id !== props.modId) throw new Error('扩展身份与当前页面不一致')
    if (metadata.requires_restart) throw new Error('扩展已安装，请重启客户端后使用新版本')
    const module = await loadRuntimeMod(metadata)
    if (current !== generation || controller.signal.aborted || !element.value) return
    const mountPoint = document.createElement('div')
    element.value.replaceChildren(mountPoint)
    const unmount = await module.mount(mountPoint, createRuntimeModSdk(metadata, route, controller.signal, (path) => router.push(path)))
    if (typeof unmount !== 'function') throw new Error('扩展未提供页面清理接口')
    if (current !== generation || controller.signal.aborted) safelyUnmount(unmount)
    else {
      cleanup = unmount
      // The host owns the durable retry and actual business probe. Mount alone
      // never declares a delivery complete and receipt failures leave the UI usable.
      void apiFetch('/api/mod-store/receipts/retry', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}', signal: controller.signal })
        .then(async (reply) => {
          const receipt = await reply.json()
          if (current !== generation || controller.signal.aborted) return
          if (!reply.ok || receipt.success !== true || receipt.data?.pending > 0) receiptStatus.value = '交付验证待确认，可在交付页重试'
        })
        .catch(() => {
          if (current === generation && !controller.signal.aborted) receiptStatus.value = '交付回执暂未确认，可在交付页重试'
        })
    }
  } catch (cause) {
    if (current === generation && !controller.signal.aborted) {
      error.value = cause instanceof Error ? cause.message : '扩展加载失败'
      dispose()
    }
  } finally {
    if (current === generation) loading.value = false
  }
}, { flush: 'post', immediate: true })

onBeforeUnmount(() => { generation++; dispose() })
</script>

<template>
  <section class="runtime-mod-page">
    <p v-if="loading" role="status">正在验证并加载扩展…</p>
    <p v-if="error" role="alert">{{ error }}</p>
    <p v-if="receiptStatus" role="status">{{ receiptStatus }}</p>
    <div ref="element" class="runtime-mod-content" :class="{ 'enterprise-module': /^xcagi-(mes|scm|wms|qms|tms|fms)$/.test(modId) }" />
  </section>
</template>

<style scoped>
.runtime-mod-page { min-height: 0; overflow: auto; flex: 1; padding: 24px; }
.runtime-mod-content { min-height: 0; }
</style>

<style>
/* Signed modules mount outside Vue's scoped DOM. Keep host styling inside these workspaces. */
.runtime-mod-page .enterprise-module {
  container-type: inline-size;
  color: var(--xc-color-text);
  font-size: 14px; line-height: 1.55;
  & > div > :is(.fms-workspace, .xc-wms, .qms-workspace, .tms-workspace, .scm-plan),
  & > div:has(> .mes-controls) {
    display: block; padding: clamp(16px, 2cqi, 26px); margin: 0; max-width: none;
    color: inherit; font: inherit; background: var(--xc-color-surface);
    border: 1px solid var(--xc-color-border); border-radius: 16px; box-shadow: var(--xc-shadow-xs);
  }
  & :is(header, nav, .fms-period, .qms-tools, .tms-search, .tms-tools, .wms-tools, .mes-controls) {
    display: flex; align-items: center; gap: 10px; flex-wrap: wrap;
  }
  & header { justify-content: space-between; padding: 0; margin: 0; }
  & h1 { display: flex; align-items: center; gap: 10px; font-size: 20px; line-height: 32px; margin: 0; }
  & h1::before { content: ''; width: 4px; height: 19px; background: var(--xc-color-primary); border-radius: 4px; }
  & h2 { font-size: 16px; line-height: 26px; margin: 0; }
  & :is(h1,h2) { color: var(--xc-color-text); font-weight: 600; }
  & :is(section, p):empty { margin: 0; padding: 0; border: none; }
  & :is(.fms-period, .qms-tools, .tms-search, div.wms-tools, .mes-controls, nav) { margin: 18px 0 0; }
  & nav[aria-label] { gap: 4px; border-bottom: 1px solid var(--xc-color-border); padding-bottom: 10px; }
  & :is(.tms-search, .mes-controls, .wms-tools, .fms-period) > label { display: inline-flex; flex-direction: row; flex-wrap: nowrap; white-space: nowrap; width: auto; gap: 8px; align-items: center; margin: 0; font-size: 13px; color: var(--xc-color-text-secondary); }
  & :is(label,input,select,button) { min-width: 0; max-width: 100%; box-sizing: border-box; }
  & :is(input,select,button) {
    background: var(--xc-color-surface); color: var(--xc-color-text); border: 1px solid var(--xc-color-border-strong);
    border-radius: var(--xc-radius-md); padding: 6px 12px; min-height: 36px; margin: 0;
    font: inherit; font-size: 14px; line-height: 20px;
  }
  & .qms-tools > select, & :is(.mes-controls,.wms-tools,.tms-search) > label > select { width: 150px; }
  & button { cursor: pointer; font-weight: 500; white-space: normal; }
  & :is(header > button, .primary, form > button:first-of-type, div.wms-tools > button:first-of-type, .mes-controls > button:first-of-type) {
    background: var(--xc-color-primary); border-color: var(--xc-color-primary); color: white;
  }
  & nav button[aria-pressed] { border-color: transparent; background: transparent; color: var(--xc-color-text-secondary); }
  & nav button[aria-pressed=true], & button:enabled:hover { background: var(--xc-color-primary-soft); color: var(--xc-color-primary); }
  & [hidden] { display: none; }
  & button:disabled { opacity: .5; cursor: not-allowed; }
  & :is(input,button,select):focus-visible { outline: 2px solid var(--xc-color-primary); outline-offset: 2px; }
  & table { width: 100%; border-collapse: collapse; }
  & :is(th,td) { padding: 12px; border-bottom: 1px solid var(--xc-color-border); text-align: start; font-variant-numeric: tabular-nums; }
  & th { background: var(--xc-color-surface-2); font-size: 13px; color: var(--xc-color-text-secondary); }
  & .fms-scroll { margin: 12px 0 24px; overflow-x: auto; }
  & :is(.tms-panel, .qms-workspace > section, .mes-controls > section, .fms-workspace > section, .xc-wms > div > section):not(:empty) {
    flex-basis: 100%; min-width: 0; overflow-x: auto; padding: 18px 0 0; margin: 18px 0 0;
    border: 0; border-top: 1px solid var(--xc-color-border); border-radius: 0; background: transparent;
  }
  & :is(.scm-bar p, .tms-panel header span, .wms-pager) { font-size: 13px; color: var(--xc-color-text-secondary); }
  & :is(.scm-plan > p, .wms-tools ~ section > p, h2 + p, .tms-panel > p):not(:empty):not([role=alert]) {
    margin: 16px 0 0; text-align: center; padding: clamp(24px, 5cqi, 60px) 12px;
    color: var(--xc-color-text-secondary); border-radius: 12px; background: var(--xc-color-surface-2);
  }
  & .wms-pager { justify-content: flex-end; }
  @container (max-width: 620px) {
    & :is(.tms-search, .mes-controls, .wms-tools, .fms-period) > label { flex: 1 1 100%; justify-content: space-between; }
    & label > :is(input,select) { flex: 1; width: 0; }
    & nav button { flex: 1 1 40%; }
  }
}
</style>
