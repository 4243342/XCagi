<script setup lang="ts">
import { onMounted, ref } from 'vue'

type Status = { state: string; account?: string; message: string }
type Action = 'check' | 'open' | 'start'
const bridge = (window as Window & { xcagiDesktop?: { liveStudio?: (action: Action) => Promise<Status> } }).xcagiDesktop?.liveStudio
const busy = ref(false)
const status = ref<Status>({ state: 'blocked', message: '请在 macOS 版小X桌面主窗口使用直播控制台' })

async function run(action: Action) {
  if (!bridge || busy.value) return
  busy.value = true
  try {
    status.value = await bridge(action)
  } catch {
    status.value = { state: 'unknown', message: '连接中断，请到直播伴侣核对当前状态' }
  } finally {
    busy.value = false
  }
}
onMounted(() => run('check'))
</script>

<template>
  <main aria-label="小X直播">
    <small>抖音直播伴侣 · macOS</small>
    <h1>小X直播</h1>
    <section :aria-busy="busy">
      <h2>{{ status.account || '开播检查' }}</h2>
      <p role="status">{{ busy ? '正在处理，请留意系统确认窗口…' : status.message }}</p>
      <div v-if="bridge">
        <button :disabled="busy" @click="run('open')">打开直播伴侣</button>
        <button :disabled="busy" @click="run('check')">重新检查</button>
        <button class="start" :disabled="busy || status.state !== 'ready'" @click="run('start')">开始直播</button>
      </div>
    </section>
    <p>请在直播伴侣中设置场景、检查收音并关闭隐私信息。确认开播后，画面和声音可能立即公开。</p>
  </main>
</template>

<style scoped>
main { max-width: 680px; margin: 6vh auto; padding: 24px; }
small { color: #088879; font-weight: 600; }
section { padding: 24px; border: 1px solid #8494aa55; border-radius: 16px; }
h2 { margin: 0; font-size: 20px; }
p { line-height: 1.7; opacity: .82; }
div { display: flex; flex-wrap: wrap; gap: 10px; }
button { border: 1px solid #8494aa66; color: inherit; background: transparent; padding: 10px 16px; border-radius: 9px; cursor: pointer; }
.start { background: #087568; color: white; margin-left: auto; }
button:disabled { opacity: .45; cursor: default; }
</style>
