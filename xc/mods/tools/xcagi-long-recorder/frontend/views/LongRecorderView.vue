<script setup>
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'

const props = defineProps({ sdk: { type: Object, default: null } })

const desktop = typeof window !== 'undefined' ? window.xcagiDesktop : undefined
const recorder = typeof desktop?.screenRecorder === 'function' ? desktop.screenRecorder : null
const subscribeStatus = typeof desktop?.onScreenRecorderStatus === 'function' ? desktop.onScreenRecorderStatus : null

const status = ref(null)
const loading = ref(true)
const busy = ref(false)
const error = ref('')
const localNotice = ref('')
const settings = reactive({
  resolution: '1080p',
  fps: 10,
  segmentMinutes: 15,
  captureAudio: true,
  outputDir: '',
})
let pollTimer = null
let unsubscribe = null

const supported = computed(() => Boolean(recorder))
const state = computed(() => status.value?.state || 'idle')
const platformLabel = computed(() => {
  const platform = status.value?.platform || desktop?.platform || ''
  if (platform === 'darwin') return 'macOS'
  if (platform === 'win32') return 'Windows'
  return platform || '未知平台'
})
const platformHint = computed(() => {
  const platform = status.value?.platform || desktop?.platform || ''
  if (platform === 'darwin') return 'macOS 使用系统级屏幕与系统声音采集（ScreenCaptureKit），首次使用需在系统设置中授权录屏与系统录音。'
  if (platform === 'win32') return 'Windows 使用系统回环采集整块屏幕与系统声音，无需额外授权。'
  return '长录屏仅支持 Windows 与 macOS 桌面端。'
})
const stateText = computed(() => ({
  idle: '未开始',
  starting: '正在启动…',
  recording: '录制中',
  paused: '已暂停',
  stopping: '正在保存…',
}[state.value] || state.value))
const stateClass = computed(() => `is-${state.value}`)
const canStart = computed(() => state.value === 'idle' && !busy.value)
const canEditSettings = computed(() => state.value === 'idle' && !busy.value)
const canStop = computed(() => state.value === 'recording' || state.value === 'paused')
const elapsedText = computed(() => formatClock(status.value?.elapsedSeconds || 0))
const currentSegmentText = computed(() => formatClock(status.value?.currentSegmentElapsedSeconds || 0))
const permissionBlocked = computed(() => {
  const value = status.value?.permission?.screen
  return Boolean(value && value !== 'granted' && value !== 'not_required')
})
const noticeText = computed(() => error.value || localNotice.value || status.value?.error || status.value?.message || '')
const noticeKind = computed(() => (error.value || status.value?.error ? 'error' : 'info'))

function formatClock(totalSeconds) {
  const value = Math.max(0, Math.floor(Number(totalSeconds) || 0))
  const hours = Math.floor(value / 3600)
  const minutes = Math.floor((value % 3600) / 60)
  const seconds = value % 60
  return [hours, minutes, seconds].map(part => String(part).padStart(2, '0')).join(':')
}

function formatDuration(totalSeconds) {
  const value = Math.max(0, Math.round(Number(totalSeconds) || 0))
  const minutes = Math.floor(value / 60)
  const seconds = value % 60
  return minutes > 0 ? `${minutes} 分 ${seconds} 秒` : `${seconds} 秒`
}

function formatBytes(bytes) {
  const value = Number(bytes)
  if (!Number.isFinite(value) || value < 0) return '—'
  if (value < 1024) return `${value} B`
  const units = ['KB', 'MB', 'GB', 'TB']
  let size = value / 1024
  let index = 0
  while (size >= 1024 && index < units.length - 1) {
    size /= 1024
    index += 1
  }
  return `${size.toFixed(size >= 100 ? 0 : 1)} ${units[index]}`
}

function fileName(filePath) {
  const text = String(filePath || '')
  const parts = text.split(/[\\/]/)
  return parts[parts.length - 1] || text
}

function syncSettings(next) {
  if (!next?.settings) return
  if (state.value !== 'idle') return
  settings.resolution = next.settings.resolution
  settings.fps = next.settings.fps
  settings.segmentMinutes = next.settings.segmentMinutes
  settings.captureAudio = next.settings.captureAudio
  settings.outputDir = next.settings.outputDir
}

function applyStatus(next) {
  if (!next) return
  status.value = next
  syncSettings(next)
}

async function call(action, payload) {
  if (!recorder) return { ok: false, error: '请在 XCMAX 桌面端使用长录屏' }
  try {
    const reply = await recorder(action, payload)
    if (reply?.status) applyStatus(reply.status)
    return reply || { ok: false, error: '桌面端未返回结果' }
  } catch (cause) {
    return { ok: false, error: cause instanceof Error ? cause.message : String(cause) }
  }
}

async function refresh() {
  if (!recorder) {
    loading.value = false
    return
  }
  const reply = await call('status')
  if (!reply.ok && reply.error) error.value = reply.error
  loading.value = false
}

async function run(action, payload, fallbackError) {
  if (busy.value) return
  busy.value = true
  error.value = ''
  localNotice.value = ''
  try {
    const reply = await call(action, payload)
    if (!reply.ok) error.value = reply.error || fallbackError
    else if (reply.message) localNotice.value = reply.message
  } finally {
    busy.value = false
  }
}

function start() {
  return run('start', {
    resolution: settings.resolution,
    fps: settings.fps,
    segmentMinutes: settings.segmentMinutes,
    captureAudio: settings.captureAudio,
    outputDir: settings.outputDir,
  }, '开始长录屏失败')
}

function pause() {
  return run('pause', undefined, '暂停失败')
}

function resume() {
  return run('resume', undefined, '继续录制失败')
}

function stop() {
  return run('stop', undefined, '停止并保存失败')
}

async function applySettings() {
  if (!recorder || state.value !== 'idle') return
  const reply = await call('update-settings', {
    resolution: settings.resolution,
    fps: settings.fps,
    segmentMinutes: settings.segmentMinutes,
    captureAudio: settings.captureAudio,
  })
  if (!reply.ok && reply.error) error.value = reply.error
}

async function chooseDir() {
  if (state.value !== 'idle' || busy.value) return
  error.value = ''
  const reply = await call('choose-output-dir')
  if (!reply.ok) error.value = reply.error || '选择保存目录失败'
  else syncSettings(reply.status)
}

async function openDir() {
  const reply = await call('open-output-dir')
  if (!reply.ok) error.value = reply.error || '打开保存目录失败'
}

async function openPermission() {
  const reply = await call('open-permission-settings')
  if (!reply.ok) error.value = reply.error || '打开系统设置失败'
}

onMounted(async () => {
  if (subscribeStatus) {
    unsubscribe = subscribeStatus(next => applyStatus(next))
  }
  await refresh()
  if (recorder) {
    pollTimer = window.setInterval(() => {
      if (!busy.value) void call('status')
    }, 1000)
  }
})

onBeforeUnmount(() => {
  if (pollTimer) {
    window.clearInterval(pollTimer)
    pollTimer = null
  }
  if (typeof unsubscribe === 'function') {
    try {
      unsubscribe()
    } catch {
      /* 忽略清理异常 */
    }
    unsubscribe = null
  }
})
</script>

<template>
  <section class="lr-page">
    <header class="lr-header">
      <div>
        <h1>长录屏</h1>
        <p class="lr-sub">录制整块屏幕和系统声音，按设定时长自动分段保存，适合一整天连续录制。</p>
      </div>
      <span class="lr-platform">{{ platformLabel }}</span>
    </header>

    <div v-if="!supported" class="lr-card lr-unsupported" role="alert">
      <h2>请使用 XCMAX 桌面端</h2>
      <p>长录屏依赖本机桌面端能力，请在 Windows 或 macOS 的 XCMAX 桌面客户端中打开本模块。</p>
    </div>

    <template v-else>
      <p v-if="loading" class="lr-card" role="status">正在读取长录屏状态…</p>

      <div v-if="noticeText" class="lr-alert" :class="noticeKind" role="status">{{ noticeText }}</div>

      <section class="lr-card lr-main">
        <div class="lr-status-row">
          <span class="lr-dot" :class="stateClass"></span>
          <span class="lr-state">{{ stateText }}</span>
          <span class="lr-timer" aria-label="已录制时长">{{ elapsedText }}</span>
        </div>
        <p v-if="state === 'recording' || state === 'paused'" class="lr-seg-info">
          每 {{ status.settings.segmentMinutes }} 分钟自动分段 · 当前第 {{ (status.segments.length || 0) + 1 }} 段 · 本段 {{ currentSegmentText }}
        </p>
        <p class="lr-source">{{ platformHint }}</p>

        <div class="lr-actions">
          <button v-if="state === 'idle'" type="button" class="lr-primary" :disabled="!canStart" @click="start">
            {{ busy ? '正在启动…' : '开始录制' }}
          </button>
          <button v-if="state === 'recording'" type="button" :disabled="busy" @click="pause">暂停</button>
          <button v-if="state === 'paused'" type="button" class="lr-primary" :disabled="busy" @click="resume">继续录制</button>
          <button v-if="canStop" type="button" class="lr-danger" :disabled="busy || state === 'stopping'" @click="stop">
            {{ state === 'stopping' ? '正在保存…' : '停止并保存' }}
          </button>
        </div>

        <div v-if="permissionBlocked" class="lr-permission" role="alert">
          <p>系统尚未授权「录屏与系统录音」。请在 系统设置 → 隐私与安全性 → 录屏与系统录音 中勾选 XCAGI，然后重新开始录制。</p>
          <div class="lr-actions">
            <button type="button" @click="openPermission">打开系统设置</button>
            <button type="button" @click="refresh">重新检测</button>
          </div>
        </div>

        <p class="lr-disk" :class="{ 'is-warn': status.disk.low }">
          保存位置：<span class="lr-path">{{ status.settings.outputDir }}</span>
          · 磁盘可用 {{ formatBytes(status.disk.freeBytes) }}
        </p>
      </section>

      <section class="lr-card">
        <div class="lr-sec-head">
          <h2>录制设置</h2>
          <button type="button" :disabled="!canEditSettings" @click="chooseDir">更换保存目录</button>
        </div>
        <div class="lr-settings">
          <label>
            <span>清晰度</span>
            <select v-model="settings.resolution" :disabled="!canEditSettings" @change="applySettings">
              <option value="1080p">1080p</option>
              <option value="720p">720p</option>
              <option value="original">原始分辨率</option>
            </select>
          </label>
          <label>
            <span>帧率</span>
            <select v-model.number="settings.fps" :disabled="!canEditSettings" @change="applySettings">
              <option :value="10">10 帧/秒（推荐，省空间）</option>
              <option :value="15">15 帧/秒</option>
              <option :value="24">24 帧/秒</option>
              <option :value="30">30 帧/秒</option>
            </select>
          </label>
          <label>
            <span>分段时长</span>
            <select v-model.number="settings.segmentMinutes" :disabled="!canEditSettings" @change="applySettings">
              <option :value="15">15 分钟</option>
              <option :value="30">30 分钟</option>
              <option :value="60">60 分钟</option>
            </select>
          </label>
          <label class="lr-check">
            <input v-model="settings.captureAudio" type="checkbox" :disabled="!canEditSettings" @change="applySettings" />
            <span>录制系统声音（不采集麦克风）</span>
          </label>
        </div>
        <p v-if="state !== 'idle'" class="lr-hint">录制进行中，设置已锁定；停止后可修改。</p>
      </section>

      <section class="lr-card">
        <div class="lr-sec-head">
          <h2>已保存分段</h2>
          <button type="button" @click="openDir">打开保存文件夹</button>
        </div>
        <p v-if="!status || !status.segments || !status.segments.length" class="lr-empty">
          暂无分段文件。开始录制后，每 {{ status?.settings?.segmentMinutes || 15 }} 分钟会自动保存一段。
        </p>
        <div v-else class="lr-table-wrap">
          <table class="lr-table">
            <thead>
              <tr>
                <th>序号</th>
                <th>文件</th>
                <th>时长</th>
                <th>大小</th>
                <th>状态</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="segment in status.segments" :key="segment.index">
                <td>{{ segment.index }}</td>
                <td class="lr-path" :title="segment.path">{{ fileName(segment.path) }}</td>
                <td>{{ formatDuration(segment.durationSeconds) }}</td>
                <td>{{ formatBytes(segment.bytes) }}</td>
                <td>{{ segment.status === 'ok' ? '已保存' : '异常' }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>

      <p class="lr-tip">录制期间请保持电脑通电，系统休眠会被临时阻止。分段文件保存在上述目录，停止录制时当前分段会自动落盘。</p>
    </template>
  </section>
</template>
