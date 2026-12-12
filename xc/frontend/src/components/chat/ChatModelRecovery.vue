<template>
  <div v-if="status" class="chat-model-recovery" role="alert">
    <span>{{ status }}</span>
    <button v-if="needsRecovery || verifying" type="button" class="btn btn-secondary btn-sm" :disabled="loading" @click="verifying ? check() : followPlatform()">
      {{ verifying ? '重新核对模型' : loading ? '正在恢复…' : '恢复平台默认模型' }}
    </button>
  </div>
</template>

<script setup lang="ts">
import { onActivated, onBeforeUnmount, onDeactivated, ref, watch } from 'vue'
import { readWithDeadline } from '@/utils/readDeadline'
import { readChatModelRoute } from '@/utils/chatModelRoute'
import chatApi from '@/api/chat'
import { notifyPlatformModelChanged, PLATFORM_MODEL_CHANGED_EVENT, PLATFORM_MODEL_CHANGED_KEY } from '@/api/platformModel'
import { captureAuthSession, getAuthSessionEpoch } from '@/utils/authSessionCache'
import { productReadAccountEpoch } from '@/utils/productReadAccountScope'

const props = withDefaults(defineProps<{ scopeKey?: string }>(), { scopeKey: '' })
const status = ref(''), needsRecovery = ref(false), loading = ref(false)
let active = true, epoch = 0
const verifying = ref(false)
let lookup: AbortController | undefined
let recovery: AbortController | undefined

async function check() {
  if (!active || loading.value) return
  const request = ++epoch, isCurrentAccount = captureAuthSession()
  const current = () => active && request === epoch && isCurrentAccount()
  lookup?.abort()
  const controller = new AbortController()
  lookup = controller
  const verify = verifying.value
  if (verify) {
    loading.value = true
    status.value = '正在核对模型…'
  } else status.value = ''
  needsRecovery.value = false
  try {
    const result = await readWithDeadline(
      signal => chatApi.getModelStatus(signal), 20_000, '模型核对超时', controller,
    )
    if (!current()) return
    if (result?.ok !== true) throw { status: 400, data: result }
    if (verify) {
      const route = readChatModelRoute(result)
      if (result.degraded || !route || route.route_state === 'failed' ||
          !['platform', 'platform_default', 'platform_configuration'].includes(route.route_source)) {
        throw new Error('route unavailable')
      }
      verifying.value = false
      status.value = ''
      notifyPlatformModelChanged()
    }
  } catch (error) {
    if (!current()) return
    const err = error as { data?: { code?: string; detail?: { code?: string } } }
    needsRecovery.value = ['INVALID_CHAT_PREFERENCE', 'NO_BYOK_CHAT_MODEL'].includes(err?.data?.detail?.code || err?.data?.code || '')
    verifying.value = verify && !needsRecovery.value
    status.value = verify ? '恢复未确认。' : needsRecovery.value ? '个人模型选择暂不可用。' : ''
  } finally {
    if (lookup === controller) lookup = undefined
    if (current()) loading.value = false
  }
}

async function followPlatform() {
  if (!active || loading.value || !needsRecovery.value) return
  const request = ++epoch, isCurrentAccount = captureAuthSession()
  const current = () => active && request === epoch && isCurrentAccount()
  const controller = new AbortController()
  recovery = controller
  loading.value = true
  try {
    const result = await readWithDeadline(
      signal => chatApi.followPlatformModel(signal), 30_000, '恢复未确认', controller,
    )
    if (!current()) return
    if (result?.ok !== true) throw new Error('preference not saved')
    status.value = ''; needsRecovery.value = false
    notifyPlatformModelChanged()
  } catch {
    if (current()) {
      verifying.value = true
      loading.value = false
      await check()
    }
  } finally {
    if (recovery === controller) recovery = undefined
    if (current()) loading.value = false
  }
}

function reset() {
  epoch++
  lookup?.abort()
  lookup = undefined
  verifying.value = false
  recovery?.abort()
  recovery = undefined
  status.value = ''
  needsRecovery.value = loading.value = false
  if (active) void check()
}
function retire() { active = false; reset() }
const onStorage = (event: StorageEvent) => { if (event.key === PLATFORM_MODEL_CHANGED_KEY) void check() }
watch(() => [getAuthSessionEpoch(), productReadAccountEpoch.value, props.scopeKey], reset, { immediate: true, flush: 'sync' })
window.addEventListener(PLATFORM_MODEL_CHANGED_EVENT, check)
window.addEventListener('storage', onStorage)
onDeactivated(retire)
onActivated(() => { if (!active) { active = true; reset() } })
onBeforeUnmount(() => { retire(); window.removeEventListener(PLATFORM_MODEL_CHANGED_EVENT, check); window.removeEventListener('storage', onStorage) })
</script>

<style scoped>
.chat-model-recovery { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; padding: 4px 2px; color: var(--app-text-muted, #667085); font-size: 12px; line-height: 1.5; }
</style>
