<script setup lang="ts">
import { computed, onActivated, onBeforeUnmount, onDeactivated, ref, watch } from 'vue'
import 'element-plus/theme-chalk/base.css'
import 'element-plus/theme-chalk/el-switch.css'
import { ElSwitch } from 'element-plus'
import { getRuntimeTenantStorageScopeInput } from '@/utils/tenantStorageScopeRuntime'

const props = defineProps<{ ready: boolean; speaking: boolean; manual: number; shots: Record<string,string>;
  direct: (shot: string) => Promise<string>; run: (program: string) => Promise<string> }>()
const emit = defineEmits<{ opening: [] }>()
type Slot = { opening?: boolean; start: string; end: string; name: string; shot: string }
const defaults = () => [
  ['09:00 09:30 上班问候与今日任务 solo','09:30 10:30 产品介绍与推销 present','10:30 11:30 实机演示 demo',
   '11:30 12:00 公司宣传与互动答疑 solo','12:00 14:00 午休与自由活动 solo','14:00 15:00 产品介绍与推销 present',
   '15:00 16:00 工作流程展示 demo','16:00 17:00 产品演示与案例分享 present','17:00 17:30 宣传推广与合作咨询 present',
   '17:30 18:00 工作总结与下班 solo'],
  ['09:00 12:00 刷抖音与兴趣探索 solo','12:00 14:00 午休与闲聊 solo','14:00 16:00 自主学习与工具体验 present',
   '16:00 17:00 分享工作流程 demo','17:00 18:00 自由交流 solo'],
].map(day => day.map(line => {
  const [start, end, name, shot] = line.split(' ')
  return { start, end, name, shot }
}))
const minutes = (t:string) => Number(t.slice(0,2))*60 + Number(t.slice(3))
const time = /^([01]\d|2[0-3]):[0-5]\d$/
function valid(day: Slot[]) {
  return Array.isArray(day) && day.length > 0 && day.every((s,i) => s && typeof s.name === 'string' && s.name.trim()
    && s.name.length <= 36 && time.test(s.start) && time.test(s.end) && s.start < s.end
    && (s.opening === undefined || s.opening === false || (s.opening === true && minutes(s.end)-minutes(s.start)>=5))
    && (!i || day[i-1].end <= s.start) && Object.hasOwn(props.shots,s.shot))
}
// China Standard Time. Resolve from wall time on wake, never replay missed slots.
const now = ref(new Date())
const clock = computed(() => new Date(now.value.getTime() + 8*3600000).toISOString())
const hhmm = computed(() => clock.value.slice(11,16))
const today = computed(() => (new Date(clock.value).getUTCDay()+6)%7)
const group = computed(() => Number(today.value >= 5))
const selected = ref(group.value)
const plan = ref(defaults())
const draft = ref<Slot[]>()
watch(group, (day, previous) => { if (!draft.value && selected.value === previous) selected.value = day })
const rows = computed(() => draft.value ?? plan.value[selected.value])
const current = computed(() => plan.value[group.value].find(s => s.start <= hhmm.value && hhmm.value < s.end))
const next = computed(() => plan.value[group.value].find(s => s.start > hhmm.value))
const auto = ref(false), held = ref(false), active = ref(true), error = ref(''), applied = ref('')
const storage = computed(() => {
  const a = getRuntimeTenantStorageScopeInput()
  const user = a?.marketUserId ?? a?.localUserId ?? a?.marketUsername
  return user == null || user === '' ? '' : 'x-live-studio.week.v1.' + JSON.stringify([a?.tenantId,a?.accountKind,a?.marketUserId,a?.localUserId,user])
})
watch(storage, key => {
  plan.value = defaults()
  draft.value = undefined
  auto.value = held.value = false
  error.value = applied.value = ''
  if (!key) return
  try {
    const raw = localStorage.getItem(key)
    if (!raw) return
    const saved = JSON.parse(raw)
    if (!Array.isArray(saved.days) || saved.days.length !== 2 || !saved.days.every(valid)) throw Error()
    plan.value = saved.days
    auto.value = saved.auto === true
    held.value = saved.held === true
  } catch { error.value = '无法读取排程，已暂停。请检查后重新保存。' }
}, { immediate: true, flush: 'sync' })
function persist() {
  error.value = ''
  if (!storage.value) return
  try { localStorage.setItem(storage.value, JSON.stringify({days:plan.value,auto:auto.value,held:held.value})) }
  catch { error.value = '保存失败，改动只在本次生效。' }
}
function save() {
  if (!draft.value || !valid(draft.value)) return
  plan.value[selected.value] = draft.value
  draft.value = undefined
  persist()
}
function programFor(slot: Slot) {
  const name = slot.name || ''
  if (/午休|下班|自由活动|自由交流|刷抖音/.test(name)) return 'idle'
  if (/上班问候|今日任务/.test(name)) return 'opening'
  if (/实机演示/.test(name)) return 'demo'
  if (/工作流程|流程展示/.test(name)) return 'workflow'
  if (/公司宣传|宣传推广|合作咨询/.test(name)) return 'promo'
  if (/案例分享/.test(name)) return 'case'
  if (/自主学习|工具体验/.test(name)) return 'learning'
  if (/产品介绍|产品演示|推销/.test(name)) return 'product'
  return slot.shot === 'demo' ? 'demo' : slot.shot === 'solo' ? 'idle' : 'product'
}
async function test(slot: Slot) {
  error.value = ''
  if (!props.ready) return
  if (auto.value && !held.value) setMode(true, true)
  const result = await props.run(programFor(slot))
  if (result && result.includes('失败')) error.value = result
}
function setMode(enabled: boolean, manual=false) {
  now.value = new Date()
  held.value = manual
  auto.value = enabled
  applied.value = ''
  persist()
}
watch(() => props.manual, () => { if (auto.value) setMode(true,true) })
const target = computed(() => {
  if (!active.value || !auto.value || held.value || !props.ready || props.speaking) return ''
  const s = current.value
  return s ? [clock.value.slice(0,10),s.start,s.shot].join('/') : ''
})
// Claim the slot before playback. Returning from a stop must not restart the same opening.
function claim(start:string) {
  const key = storage.value + '.opening.' + start
  const date = clock.value.slice(0,10)
  try {
    if (localStorage.getItem(key) === date) return false
    localStorage.setItem(key,date)
    return true
  } catch { error.value = '无法记录开场，已跳过自动播放。'; return false }
}
let busy = false
async function sync() {
  if (busy) return
  busy = true
  try {
    while (target.value && target.value !== applied.value) {
      const key = target.value
      const result = await props.direct(current.value!.shot)
      if (key !== target.value) continue
      if (result !== '镜头已切换') { setMode(true,true); break }
      applied.value = key
      const slot = current.value
      if (slot?.opening && storage.value && slot.start === hhmm.value && claim(slot.start)) emit('opening')
    }
  } finally { busy = false }
}
watch(target, key => { if (!key) applied.value = ''; else void sync() }, { immediate:true })
const timer = window.setInterval(() => { if (active.value) now.value = new Date() }, 1000)
onActivated(() => { now.value = new Date(); active.value = true })
onDeactivated(() => { active.value = false })
onBeforeUnmount(() => { active.value = false; clearInterval(timer) })
const state = computed(() => !auto.value ? '已关闭' : held.value ? '已暂停' : !current.value ? '时段外待机'
  : !props.ready ? '等待打开舞台' : props.speaking ? '播报中' : applied.value === target.value ? '跟随中' : '切换中')
</script>

<template>
  <section aria-label="小C周计划">
    <header><strong>每周排程</strong><label>自动切镜 · {{ state }}
      <ElSwitch aria-label="自动切镜" :model-value="auto" @change="setMode(Boolean($event))" /></label></header>
    <article>
      <div>周{{ '一二三四五六日'[today] }} · 北京时间 {{ hhmm }}<b>{{ current?.name || '休息中' }}</b>
        {{ next ? '接下来　'+next.start+' '+next.name : '明天　'+plan[Number((today+1)%7 >= 5)][0].start+' 开始' }}</div>
      <button v-if="auto" @click="setMode(true,!held)">{{ held ? '恢复排程' : '临时接管' }}</button>
    </article>
    <nav><button v-for="(name,i) in ['周一至周五','周六、周日']" :key="i" :disabled="!!draft"
      :aria-pressed="selected===i" @click="selected=i">{{ name }}</button>
      <button v-if="!draft" class="right" @click="draft=rows.map(s=>({...s}))">编辑排程</button>
      <template v-else><button class="right" @click="draft=undefined">取消</button>
        <button :disabled="!valid(draft)" @click="save">保存</button></template>
    </nav>
    <div v-for="(s,i) in rows" :key="i" class="slot" :aria-current="s===current ? 'time' : undefined">
      <template v-if="draft">
        <span class="times"><input v-model="s.start" type="time" aria-label="开始时间"> – <input v-model="s.end" type="time" aria-label="结束时间"></span>
        <input v-model.trim="s.name" aria-label="内容" maxlength="36">
        <select v-model="s.shot" aria-label="计划镜头"><option v-for="(title,k) in shots" :key="k" :value="k">{{ title }}</option></select>
        <label><input type="checkbox" v-model="s.opening">开场</label>
        <button :disabled="rows.length===1" @click="draft.splice(i,1)">删除</button>
      </template>
      <template v-else><time>{{ s.start }} – {{ s.end }}</time><span>{{ s.name }}{{ s.opening ? ' · 含五分钟开场' : '' }}</span><small>{{ shots[s.shot] }}</small><button class="run" :disabled="!ready" @click="test(s)">开始</button></template>
    </div>
    <footer v-if="draft"><button @click="draft.push({start:rows[rows.length-1].end,end:'',name:'',shot:'solo'})">＋ 添加时段</button>
      <button @click="draft=defaults()[selected]">恢复默认</button>
      <span v-if="!valid(draft)" role="alert">请填写内容，时段不能重叠，含开场须满五分钟。</span></footer>
    <p v-if="error" role="alert">{{ error }}</p>
    <p>{{ storage ? '按账号保存在本机' : '未识别账号，仅本次有效' }}。打开本页和舞台后按时切镜，空档保留原画面。勾选「开场」后，自动切镜会在时段首分钟播放一次介绍。未识别账号时仅支持手动试播，不会自动开播。</p>
  </section>
</template>

<style scoped>
.el-switch { --el-switch-on-color:#6245b0 }
header,article,label,nav,footer,.slot { display:flex; align-items:center; gap:8px; flex-wrap:wrap }
header,article { justify-content:space-between }
strong { font-size:20px }
article { background:linear-gradient(115deg,#302456,#6346a5); color:#f1eaff; padding:18px 20px; border-radius:14px; margin:14px 0; font-size:13px }
b { display:block; font-size:21px; color:white; margin:6px 0; overflow-wrap:anywhere }
button,input,select { font:inherit; font-size:13px; padding:7px 10px; color:inherit; border:1px solid #8894ae55; border-radius:8px; background:transparent }
button { cursor:pointer }
button:disabled { opacity:.48; cursor:default }
article button { border-color:#ffffff80 }
.right { margin-left:auto }
[aria-pressed=true], [aria-current=time] { color:#513397; background:#f1ecff; font-weight:600 }
nav, footer { margin:14px 0 }
.slot { padding:9px; border-bottom:1px solid #8494aa25; font-size:14px }
.slot .run { padding:4px 10px; font-size:12px; white-space:nowrap }
time { font-variant-numeric:tabular-nums; width:119px; opacity:.85 }
.slot>span { flex:1; overflow-wrap:anywhere }
.slot>input { flex:1; min-width:100px }
.slot>.times { flex:none; white-space:nowrap }
input[type=time] { padding:5px 2px }
small,p,label { font-size:13px; opacity:.82 }
p { margin:14px 0 0; line-height:1.6 }
[role=alert] { color:#c14436 }
</style>
