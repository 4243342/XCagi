<script setup lang="ts">
import { onBeforeUnmount, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { api } from '@/api/core'
import { showAppToast } from '@/composables/useAppToast'

const props = defineProps<{ login: boolean; signedIn: boolean }>()
const emit = defineEmits<{ active: [value: boolean] }>()
const localAdmin = window.xcagiAdminControl
const shell = window.xcagiDesktop
const confirmControl = localAdmin?.confirm ?? shell?.confirmLocalControl
const local = ref(false)
const logo = import.meta.env.BASE_URL + 'startup/xc-logo-text.jpg'
const active = ref(false)
const failed = ref(false)
const loading = ref(false)
let generation = 0
let previous = 0
const taps = ref(0)

function setActive(value: boolean) {
  active.value = value
  loading.value = value
  emit('active', value)
  taps.value = 0
}
function unavailable() {
  setActive(false)
  failed.value = true
}
const unsubscribe = shell?.onAdminCenterFailed?.(unavailable)
async function switchTo(open: boolean, onMac = false) {
  local.value = onMac
  const id = ++generation
  failed.value = false
  setActive(open)
  try {
    const result = await shell!.adminCenter!(open ? (onMac ? 'local' : 'open') : props.signedIn && !props.login ? 'close' : 'reset')
    if (id !== generation) return
    loading.value = false
    if (!result.ok) unavailable()
  } catch {
    if (id === generation) unavailable()
  }
}
const router = useRouter()
const controlling = ref(false)
const available = ref(false)
const busy = ref(false)
const control = (action: 'prepare' | 'allow' | 'stop' | 'state', signature = '') =>
  api.post<{ active: boolean; challenge: string; level: number }>('/api/desktop/automation/control',
    { action, signature }, { retry: false })
let controlRevision = 0
async function refreshControl() {
  const id = ++controlRevision
  available.value = controlling.value = false
  if (!props.signedIn || props.login || !confirmControl) return
  try {
    const state = await control('state')
    if (id !== controlRevision) return
    available.value = state.level >= 4
    controlling.value = state.active
  } catch {
    if (id === controlRevision) showAppToast('未能读取本机控制状态，请检查工作台连接', 'warning')
  }
}
watch(() => props.signedIn && !props.login, refreshControl, { immediate: true })
if (shell && !localAdmin) window.addEventListener('xcagi:workspace-level-changed', refreshControl)

async function localControl() {
  if (busy.value || !available.value || !confirmControl) return
  busy.value = true
  try {
    if (props.login || !props.signedIn) return
    const id = generation
    if (controlling.value) {
      controlling.value = (await control('stop')).active
      if (!controlling.value) showAppToast('本机控制已关闭', 'info')
      return
    }
    const { challenge } = await control('prepare')
    if (id !== generation || !challenge) return
    const signature = await confirmControl(challenge)
    if (id !== generation || !signature) return
    controlling.value = (await control('allow', signature)).active
    if (!controlling.value || id !== generation) return
    if (!localAdmin) await router.push({ name: 'chat' })
    const status = await api.post<{ success: boolean; enabled: boolean; desktop_mode: boolean;
      dependencies?: Record<string, boolean> }>('/api/tools/execute',
      { tool_id: 'desktop_automation', action: 'computer_status', params: {} }, { retry: false })
    if (!status.success || !status.enabled || !status.desktop_mode ||
      !status.dependencies?.pyautogui || !status.dependencies?.pyperclip) {
      throw new Error('本机控制工具尚未就绪，请检查桌面组件和工作台账号')
    }
    showAppToast(localAdmin ? '已连接管理端小X，选择「全权限自动」可自动操作键鼠。' : '已连接企业助手小C，键鼠操作需审批。', 'info')
    document.getElementById('messageInput')?.focus()
  } catch (e) {
    showAppToast(e instanceof Error ? e.message : '本机控制请求未完成，请检查工作台连接')
  } finally { busy.value = false }
}

function tap(event: MouseEvent) {
  if (event.timeStamp - previous > 800) taps.value = 0
  previous = event.timeStamp
  if (++taps.value === 5) void switchTo(!active.value)
}
function reset() {
  ++generation
  setActive(false)
  failed.value = false
  void shell?.adminCenter?.('reset')
}
watch(() => props.login, reset)
onBeforeUnmount(() => {
  controlRevision++
  window.removeEventListener('xcagi:workspace-level-changed', refreshControl)
  unsubscribe?.()
  reset()
})
</script>

<template>
  <div class="xc-switch" :class="{ login, active, admin: localAdmin }">
    <div v-if="active" class="xc-center">
      <span v-if="loading" role="status">正在打开管理中心…</span>
      <footer>
        <span>{{ local ? '本机小X' : '管理中心' }}</span>
        <button v-if="shell?.platform === 'darwin' && confirmControl" type="button" :disabled="loading"
          @click="switchTo(true, !local)">{{ local ? '返回管理中心' : '本机小X' }}</button>
        <button type="button" @click="switchTo(false)">{{ login ? '返回登录页' : '返回工作台' }}</button>
      </footer>
    </div>
    <button v-if="!active && !login && signedIn && !failed && confirmControl && available"
      class="local-control" type="button" :disabled="busy" :aria-pressed="controlling"
      @click="localControl">{{ controlling ? '停止控制' : '本机控制' }}</button>
    <button v-if="failed" class="retry" type="button" @click="switchTo(true)">管理中心未能打开，点击重试</button>
    <button v-if="shell" class="xc-toggle" type="button" aria-label="连续点击五次切换管理中心和工作台"
      :aria-pressed="active" @click="tap" @blur="taps = 0" @keydown="$event.repeat && $event.preventDefault()">
      <img :src="logo" class="login-panel-logo" alt="" draggable="false">
    </button>
  </div>
</template>

<style scoped>
.xc-switch { position: fixed; z-index: 2000; bottom: 8px; right: 8px; }
button { display: block; background: none; border: 0; padding: 0; cursor: pointer; -webkit-app-region: no-drag; }
.local-control { position: absolute; inset: 0 36px 0 auto; padding: 0 10px; border-radius: 14px; white-space: nowrap; font-size: 12px; color: var(--xc-color-text); background: var(--xc-color-surface, white); border: 1px solid #8883; }
.xc-switch.admin, .admin .local-control { position: static; height: 32px; }
.local-control[aria-pressed=true] { color: #fff; background: #b42318; }
.xc-toggle { position: relative; width: 28px; height: 28px; border-radius: 8px; overflow: hidden; opacity: .66; touch-action: manipulation; user-select: none; }
.login:not(.active) { bottom: 24px; right: 28px; }
.login:not(.active) .xc-toggle { width: 64px; height: 64px; opacity: 1; }
.active .xc-toggle, .xc-toggle:hover, .xc-toggle:focus-visible { opacity: 1; }
.xc-toggle:active { transform: scale(.93); }
.xc-toggle img { display: block; width: 100%; height: 100%; object-fit: contain; pointer-events: none; }
.active { z-index: 2147483647; }
.xc-center, .retry { background: var(--xc-color-surface, white); color: var(--xc-color-text, #253858); font-size: 13px; }
.xc-center { position: fixed; inset: 0; display: grid; place-items: center; -webkit-app-region: drag; }
footer { position: absolute; inset: auto 0 0; height: 44px; display: flex; align-items: center; justify-content: space-between; padding: 0 48px 0 16px; border-top: 1px solid #8883; }
footer button { color: var(--xc-color-primary, #385ccc); font: inherit; padding: 8px; }
.retry { position: absolute; bottom: 0; right: calc(100% + 8px); white-space: nowrap; padding: 10px 14px; border-radius: 12px; box-shadow: 0 4px 20px #11223324; }
</style>
