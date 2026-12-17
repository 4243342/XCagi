<script setup lang="ts">
import { onBeforeUnmount, ref, watch } from 'vue'

const props = defineProps<{ login: boolean; signedIn: boolean }>()
const emit = defineEmits<{ active: [value: boolean] }>()
const shell = window.xcagiDesktop!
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
const unsubscribe = shell.onAdminCenterFailed?.(unavailable)
async function switchTo(open: boolean) {
  const id = ++generation
  failed.value = false
  setActive(open)
  try {
    const result = await shell.adminCenter!(open ? 'open' : props.signedIn && !props.login ? 'close' : 'reset')
    if (id !== generation) return
    loading.value = false
    if (!result.ok) unavailable()
  } catch {
    if (id === generation) unavailable()
  }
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
  void shell.adminCenter!('reset')
}
watch(() => props.login, reset)
onBeforeUnmount(() => { unsubscribe?.(); reset() })
</script>

<template>
  <div class="xc-switch" :class="{ login, active }">
    <div v-if="active" class="xc-center">
      <span v-if="loading" role="status">正在打开管理中心…</span>
      <footer>
        <span>管理中心</span>
        <button type="button" @click="switchTo(false)">{{ login ? '返回登录页' : '返回工作台' }}</button>
      </footer>
    </div>
    <button v-if="failed" class="retry" type="button" @click="switchTo(true)">管理中心未能打开，点击重试</button>
    <button class="xc-toggle" type="button" aria-label="连续点击五次切换管理中心和工作台"
      :aria-pressed="active" @click="tap" @blur="taps = 0" @keydown="$event.repeat && $event.preventDefault()">
      <img :src="logo" class="login-panel-logo" alt="" draggable="false">
    </button>
  </div>
</template>

<style scoped>
.xc-switch { position: fixed; z-index: 2000; bottom: 8px; right: 8px; }
button { display: block; background: none; border: 0; padding: 0; cursor: pointer; -webkit-app-region: no-drag; }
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
