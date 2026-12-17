<script setup lang="ts">
import { onBeforeUnmount, onDeactivated, ref } from 'vue'
import { api } from '@/api/core'
import { showAppToast } from '@/composables/useAppToast'
import { useApprovalMode } from '@/composables/useApprovalMode'
import { resolveChatIdentity } from '@/utils/chatStorageKeys'

const primary = ref(false)
const { approvalContext, state } = useApprovalMode()
const host = window.xcagiAdminControl!
const panel = ref<HTMLDialogElement>()
const url = ref('')
const legacy = ref(false)
const loading = ref(false)
const status = ref('只接待客来来已绑定的本人。启动时可选择是否处理最近未回复的来信。')
const active = ref(false)
const pending = ref(false)
let generation = 0
let timer: ReturnType<typeof setTimeout>
type Data = Record<string, string>
const request = (data: Data) => api.post<Data>('/api/desktop/automation/reception', data, { retry: false })
function stop() {
  generation++
  clearTimeout(timer)
  url.value = ''
  legacy.value = loading.value = primary.value = active.value = pending.value = false
  status.value = '已停止接待'
  void host.reception({ action: 'stop' })
}
onBeforeUnmount(stop)
onDeactivated(stop)
async function openPanel() {
  panel.value?.showModal()
  if (active.value || pending.value || loading.value) return
  const id = ++generation
  const identity = resolveChatIdentity()
  legacy.value = false
  url.value = ''
  loading.value = true
  status.value = '正在读取客来来绑定…'
  try {
    const saved = await request({ action: 'open' })
    if (id !== generation) return
    if (identity !== resolveChatIdentity()) throw new Error('登录身份已改变，请重新打开')
    if (saved.error || !saved.scope) throw new Error(saved.error || '未取得接待授权')
    legacy.value = !saved.profile
    status.value = saved.profile ? '已从客来来读取接待号与本人主页。' : '旧绑定缺少主页地址，核对成功后将自动保存。'
  } catch (e) {
    if (id === generation) status.value = e instanceof Error ? e.message : '读取客来来失败'
  } finally {
    if (id === generation) loading.value = false
  }
}
async function start() {
  const identity = resolveChatIdentity()
  const id = ++generation
  pending.value = true
  const fail = (e: unknown) => {
    if (id !== generation) return
    stop()
    status.value = e instanceof Error ? e.message : '接待连接中断，请查看登录状态'
    showAppToast(status.value, 'warning')
  }
  try {
    const { scope, error, authority, profile: saved } = await request({ action: 'open' })
    if (!scope || error) throw new Error(error || '未取得接待授权')
    if (generation !== id) return
    if (identity !== resolveChatIdentity()) throw new Error('登录身份已改变，请重新打开')
    const profile = saved || url.value.trim().match(/^https:\/\/www\.douyin\.com\/user\/([\w-]{16,128})\/?(?:[?#].*)?$/)?.[1]
    if (!profile) {
      pending.value = false
      legacy.value = true
      status.value = '请补充已绑定的本人抖音主页地址'
      return
    }
    const result = await host.reception({ action: 'open', scope, profile })
    if (generation !== id) return
    if (result.error) throw new Error(result.error)
    primary.value = authority === 'primary'
    active.value = true
    pending.value = false
    status.value = '正在核对已保存的抖音登录状态…'
    let count = 0, reviews = 0, reason = '', elapsed = ''
    const tick = async () => {
      if (generation !== id) return
      try {
        const event = await host.reception({ action: 'observe' })
        if (generation !== id) return
        if (event.error) throw new Error(event.error)
        status.value = event.status
        if (event.action) {
          const started = performance.now()
          if (identity !== resolveChatIdentity()) throw new Error('登录身份已改变，请重新开启接待')
          const decision = await request({ ...event, profile, scope, ...approvalContext() })
          if (generation !== id) return
          if (decision.error) throw new Error(decision.error)
          if (decision.review) { reviews++; reason = decision.review }
          let receipt = await host.reception(decision)
          if (generation !== id) return
          if (receipt.action === 'claim') {
            const claim = await request({ ...receipt, scope, profile })
            if (generation !== id) return
            if (claim.action !== 'recorded') throw new Error(claim.error || '发送记录有变化，未提交')
            receipt = await host.reception({ ...decision, action: 'commit' })
          }
          if (generation !== id) return
          if (receipt.error) throw new Error(receipt.error)
          if (receipt.action === 'receipt') {
            const record = await request({ ...receipt, scope, profile })
            if (record.action !== 'recorded') throw new Error(record.error || '回执尚未写入，勿重发')
            count++
            elapsed = ' · 最近一条从识别到记录 ' + ((performance.now() - started) / 1000).toFixed(1) + ' 秒'
          }
          if (generation !== id) return
          status.value = receipt.status
        }
        if (count) status.value += ' · 已确认 ' + count + ' 条' + elapsed
        if (reviews) status.value += ' · 待人工处理 ' + reviews + ' 条（' + reason + '）'
        if (event.watch || event.action) void tick()
        else timer = setTimeout(tick, 3000)
      } catch (e) { fail(e) }
    }
    void tick()
  } catch (e) { fail(e) }
}
</script>

<template>
  <button class="entry" type="button" :aria-pressed="active" :title="status" @click="openPanel">{{ active ? '接待中' : '自动接待' }}</button>
  <dialog ref="panel" aria-label="小X抖音接待">
    <strong>小X · 抖音自动回复</strong>
    <p v-if="active">{{ primary ? '主管理员' : '管理员' }} · {{ state.enabled && state.mode === 'full' ? '全权限自动' : state.enabled && state.mode === 'auto' ? '自动审批' : '手动审批' }}</p>
    <p>L5 起可自动接待。本人私信共用小X和个人记忆，确认发件人后沿用当前审批模式。公开评论不带入私密内容和执行权限。关闭窗口或离开本机对话即停止。</p>
    <label v-if="legacy && !active">本人抖音主页<input v-model="url" :disabled="active || pending" placeholder="https://www.douyin.com/user/…" /></label>
    <p role="status">{{ status }}</p>
    <footer><button type="button" @click="panel?.close()">收起</button>
    <button v-if="active || pending" type="button" @click="stop">停止接待</button>
    <button v-else type="button" :disabled="loading" @click="start">打开抖音接待</button></footer>
  </dialog>
</template>

<style scoped>
button { cursor:pointer; padding:6px 10px; border-radius:12px; background:var(--xc-color-surface,#fff); color:var(--xc-color-text,#243042); border:1px solid #8884; font-size:12px; white-space:nowrap }
.entry[aria-pressed=true] { color:#067557; background:#e3faf1 }
dialog { margin:auto; width:min(420px,90vw); border:0; border-radius:20px; padding:24px; color:var(--xc-color-text,#243042); background:var(--xc-color-surface,#fff); box-shadow:0 12px 64px #0e223632; font-size:14px; text-align:left; white-space:normal }
dialog::backdrop { background:#13203355 }
p { line-height:1.6; margin:16px 0 }
input { box-sizing:border-box; margin-top:6px; padding:10px; width:100%; border:1px solid #8885; border-radius:10px; color:inherit; background:transparent }
footer { display:flex; justify-content:flex-end; gap:8px }
footer button:last-child { background:#225ce1; color:white }
</style>
