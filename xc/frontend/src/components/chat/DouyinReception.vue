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
const guest = ref('')
const guests = ref<string[]>([])
const guestInfo = ref<Record<string,{name:string;key:string}>>({})
const binding = ref('')
async function resumeFriend(slug:string) {
  const event = guestInfo.value[slug]?.key
  if (!event || !active.value || !guests.value.includes(slug)) return
  const id = generation
  const res = await host.reception({action:'guest_latest',scope:binding.value,guest:slug,event})
  if (generation===id) contactStatus.value = res.error || res.status
}
const contactStatus = ref('')
const relation = ref('')
const profileFromUrl = (text: string) => text.trim().match(/^https:\/\/www\.douyin\.com\/user\/([\w-]{16,128})\/?(?:[?#].*)?$/)?.[1]
function readContacts(saved: Data) {
  if (saved.guests) guests.value = JSON.parse(saved.guests)
}
async function changeContact(remove?: string) {
  const profile = remove || profileFromUrl(guest.value)
  if (!profile && !active.value) { contactStatus.value = '按昵称添加需先开启抖音接待'; return }
  const id = generation
  loading.value = true
  try {
    const saved = await request({ action:'contacts', scope:binding.value, ...(profile
      ? {operation:remove ? 'remove' : 'add', profile}
      : {operation:'add_names', names:guest.value.trim()}) })
    if (id !== generation) return
    if (saved.error || saved.scope !== binding.value) throw new Error(saved.error || '接待身份已改变')
    readContacts(saved)
    guest.value = ''
    contactStatus.value = saved.detail || (remove ? '已移除' : '已保存，仅接待新私信')
  } catch (e) {
    if (id === generation) contactStatus.value = e instanceof Error ? e.message : '未能更新好友'
  } finally {
    if (id === generation) loading.value = false
  }
}
const legacy = ref(false)
const loading = ref(false)
const status = ref('接待客来来已绑定的本人和仅聊天好友。启动时可选择是否处理最近未回复的来信。')
const active = ref(false)
const pending = ref(false)
let generation = 0
let toolStream: AbortController | undefined
let timer: ReturnType<typeof setTimeout>
type Data = Record<string, string>
const request = (data: Data) => api.post<Data>('/api/desktop/automation/reception', data, { retry: false })
function stop() {
  generation++
  toolStream?.abort()
  clearTimeout(timer)
  url.value = binding.value = contactStatus.value = guest.value = ''
  guests.value = []
  guestInfo.value = {}
  relation.value = ''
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
    primary.value = saved.authority === 'primary'
    binding.value = saved.scope
    readContacts(saved)
    legacy.value = !saved.profile
    status.value = saved.profile ? '已从客来来读取接待号与本人主页。' : '旧绑定缺少主页地址，核对成功后将自动保存。'
  } catch (e) {
    if (id === generation) status.value = e instanceof Error ? e.message : '读取客来来失败'
  } finally {
    if (id === generation) loading.value = false
  }
}
async function followTools(id: number, binding: Data, identity: string) {
  toolStream?.abort()
  const stream = toolStream = new AbortController()
  const current = () => generation === id && identity === resolveChatIdentity() && !stream.signal.aborted
  while (current()) {
    try {
      const call = await api.post<Data>('/api/desktop/automation/reception', { ...binding, action:'follow_wait' },
        { retry:false, signal:stream.signal, timeoutMs:30000, quiet:true })
      if (!current()) return
      if (call.action === 'idle') {
        if (contactStatus.value === '等待关注工具连接') contactStatus.value = ''
        continue
      }
      if (call.action === 'busy') {
        await new Promise(resolve => setTimeout(resolve, 500))
        continue
      }
      if (call.action !== 'douyin_follow') throw new Error(call.error || '等待关注工具连接')
      const result = await host.reception({ ...call, ...approvalContext() })
      if (result.action !== 'follow_result') throw new Error(result.error || '未取得关注回执')
      if (identity === resolveChatIdentity()) await request({ ...binding, ...result })
      if (contactStatus.value === '等待关注工具连接') contactStatus.value = ''
    } catch (error) {
      if (!current()) return
      contactStatus.value = error instanceof Error ? error.message : '关注工具暂时不可用'
      await new Promise(resolve => setTimeout(resolve, 3000))
    }
  }
}
async function followupTools(id: number, binding: Data, identity: string, followup: string) {
  let failures = 0
  while (generation === id && identity === resolveChatIdentity()) {
    try {
      const call = await api.post<Data>('/api/desktop/automation/reception',
        { ...binding, action:'followup_wait', followup }, { retry:false, timeoutMs:30000, quiet:true })
      if (generation !== id) return
      if (call.error) throw new Error(call.error)
      if (call.action === 'idle') return
      if (call.action !== 'followup') {
        contactStatus.value = call.status || ''
        await new Promise(resolve => setTimeout(resolve, 2500))
        continue
      }
      failures = 0
      const result = await host.reception({ action:'followup', scope: binding.scope, profile: binding.profile, followup, reply: call.reply })
      if (generation !== id) return
      if (result.error || result.action !== 'receipt') {
        await new Promise(resolve => setTimeout(resolve, 3000))
        continue
      }
      const record = await request({ ...binding, ...result, action:'followup_receipt', followup })
      if (generation !== id) return
      if (record.action === 'recorded') return
      throw new Error(record.error || '任务回执尚未写入')
    } catch (error) {
      if (generation !== id) return
      if (++failures > 40) return
      await new Promise(resolve => setTimeout(resolve, 3000))
    }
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
    const config = await request({ action: 'open' })
    const { scope, error, authority, profile: saved } = config
    if (!scope || error) throw new Error(error || '未取得接待授权')
    if (generation !== id) return
    if (identity !== resolveChatIdentity()) throw new Error('登录身份已改变，请重新打开')
    readContacts(config)
    binding.value = scope
    const profile = saved || profileFromUrl(url.value)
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
        const event = await host.reception({ action: 'observe', guests:JSON.stringify(guests.value), ...approvalContext() })
        if (generation !== id) return
        if (event.error) throw new Error(event.error)
        if (event.guestInfo) guestInfo.value = JSON.parse(event.guestInfo)
        status.value = event.status
        if (event.action) {
          const started = performance.now()
          if (identity !== resolveChatIdentity()) throw new Error('登录身份已改变，请重新开启接待')
          const envelope = { ...event, profile, scope, ...(event.channel==='dm' ? approvalContext() : {}) }
          let decision = await request(envelope)
          const watchDeadline = performance.now() + 240000
          while (decision.action === 'watch' && generation === id) {
            if (performance.now() > watchDeadline) {
              decision = { action: 'skip', event: event.event, review: '小X回复超时，请在本机小X查看原任务' }
              break
            }
            status.value = decision.status
            await new Promise(resolve => setTimeout(resolve, 1500))
            if (generation !== id || identity !== resolveChatIdentity()) return
            decision = await request({ ...envelope, action: 'watch' })
          }
          if (generation !== id) return
          if (decision.error) throw new Error(decision.error)
          const followup = decision.followup || ''
          readContacts(decision)
          if (decision.review) { reviews++; reason = decision.review }
          let receipt = await host.reception(decision)
          if (generation !== id) return
          if (decision.action === 'listen' && !receipt.error && primary.value) {
            relation.value = ({already:'已关注本人账号',pending:'本人关注申请待通过',available:'未关注本人账号'} as Data)[receipt.relation] || ''
            void followTools(id, { scope, profile, service:event.service, owner:event.owner }, identity)
          }
          if (decision.action === 'listen' && !receipt.error) {
            try {
              for (const pendingId of JSON.parse(decision.followups || '[]') as string[])
                void followupTools(id, { scope, profile, service:event.service, owner:event.owner }, identity, pendingId)
            } catch { /* 未完成回执列表异常时忽略，不影响正常接待 */ }
          }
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
          if (followup) void followupTools(id, { scope, profile, service: event.service, owner: event.owner }, identity, followup)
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
    <p v-if="primary && active">{{ relation ? relation + '。' : '' }}发送「关注抖音号 账号」或「关注 主页链接」可直接关注。昵称仅查候选，不会发私信。</p>
    <details v-if="primary && !legacy && binding">
      <summary>仅聊天好友 · {{ guests.length }}</summary>
      <p>本人私信可发「添加聊天好友 昵称1、昵称2」。仅接待新私信，不执行任务，不使用你的个人记忆。补回只处理选中好友最后一段未回复来信。</p>
      <div v-for="slug in guests" :key="slug" class="friend">
        <span :title="slug">{{ guestInfo[slug]?.name || slug }} · {{ slug.slice(-6) }}</span>
        <button v-if="active && guestInfo[slug]?.key" type="button" :aria-label="'补回最新来信 '+guestInfo[slug].name" @click="resumeFriend(slug)">补回最新来信</button>
        <button type="button" :disabled="loading" @click="changeContact(slug)">移除</button></div>
      <div class="friend"><input v-model="guest" aria-label="好友昵称或抖音主页" placeholder="关注列表昵称、多个昵称或主页链接" />
        <button type="button" :disabled="loading || !guest.trim()" @click="changeContact()">添加</button></div>
      <span role="status">{{ contactStatus }}</span>
    </details>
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
.friend { display:flex; align-items:center; gap:8px; margin-block:6px }
.friend span { overflow-wrap:anywhere; flex:1 }
summary { cursor:pointer }
footer { display:flex; justify-content:flex-end; gap:8px }
footer button:last-child { background:#225ce1; color:white }
</style>
