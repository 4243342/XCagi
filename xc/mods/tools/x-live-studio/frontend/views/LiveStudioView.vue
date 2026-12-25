<script setup lang="ts">
import { onBeforeUnmount, onDeactivated, onMounted, ref, watch } from 'vue'

import { getRuntimeTenantStorageScopeInput } from '@/utils/tenantStorageScopeRuntime'
import LiveWeek from '../LiveWeek.vue'
const manual = ref(0), ready = ref(false)
const direct = (key: string) => output('director',key,true)
async function runSlot(program: string) {
  if (speaking.value) {
    await output('stop')
    for (let i = 0; i < 40 && speaking.value; i++) await new Promise(resolve => setTimeout(resolve, 50))
  }
  return program === 'idle' ? output('program','idle')
    : program === 'opening' ? output('opening','')
    : output('opening', program)
}

type Status = { state: string; account?: string; message: string }
type Action = 'check' | 'open' | 'start'
type LiveBridge = {
  liveStudio?: (action: Action) => Promise<Status>
  liveStage?: (action: string, text?: string) => Promise<string>
}
const liveWindow = window as Window & { xcagiDesktop?: LiveBridge; xcagiAdminLive?: LiveBridge }
const bridge = liveWindow.xcagiDesktop?.liveStudio || liveWindow.xcagiAdminLive?.liveStudio
const stage = liveWindow.xcagiDesktop?.liveStage || liveWindow.xcagiAdminLive?.liveStage
const script = ref('大家好，我是小C。欢迎来到修茈科技的直播间。今天是试运行，想看什么功能，欢迎留言。')
const live = ref(false)
const opening = ref(false), listening = ref(false), connecting = ref(false)
const question = ref('你们这个软件多少钱？'), room = ref(''), feedback = ref(''), channel = ref(''), dialog = ref('')
let generation = 0, polling = false
async function disconnect() {
  generation++
  if (listening.value || connecting.value) await stage?.('disconnect').catch(()=>undefined)
  listening.value = connecting.value = false
  channel.value = ''
}
async function connect() {
  if (!stage || connecting.value) return
  connecting.value = true
  const id=++generation
  try {
    const result=await stage('listen',room.value.trim())
    if(id!==generation)return
    channel.value=result
    listening.value=result==='正在监听新弹幕'||result==='等待直播间聊天区'
  } catch {channel.value='连接直播间失败'}
  finally { if(id===generation)connecting.value=false }
}
async function submit() {
  if (opening.value && question.value.trim() && stage)
    feedback.value=await stage('question',question.value.trim()).catch(()=>'问题提交失败')
}
const timer=window.setInterval(async()=>{
  if (!stage || !opening.value || polling) return
  polling=true
  const id=generation
  try {
    const state=await stage('dialogStatus')
    if(id!==generation||!opening.value)return
    dialog.value=state
    if(listening.value){
      const result=await stage('receive')
      if(id!==generation)return
      if(result==='弹幕已断开') listening.value=false
      if(result==='正在监听新弹幕'||result.includes('等待')||result.includes('断开')||result.includes('不符'))channel.value=result
      else feedback.value=result
    }
  } catch {channel.value='读取失败，请检查舞台和房间'}
  finally {polling=false}
},1000)
const speaking = ref(false)
const notice = ref('采集合成舞台，或分别采集产品主屏和小C副屏。可换本地图片或静音视频。')
const shots = { auto: '自动导播', solo: '主播近景', present: '产品讲解', demo: '主屏特写' }
const sources = { load: '更换素材', reset: '恢复示例', product: '产品主屏', host: '小C副屏' }
const shot = ref('auto')
const moods = { auto: '自动', joy: '开心', ponder: '思考', curious: '疑惑', shy: '害羞', focus: '认真', surprise: '惊喜' }
const mood = ref('auto')
const gestures = { wave: '挥手', wink: '眨单眼', think: '思考', tilt: '歪头', nod: '点头', smile: '笑眯眼', bow: '鞠躬', idle: '回正' }
async function output(action: string, gesture?: string, scheduled=false) {
  const narration = action === 'speak' || action === 'demo' || action === 'opening'
  if (!stage) return ''
  if (!scheduled && action === 'director' && gesture && !['host','product'].includes(gesture)) manual.value++
  if (action === 'program') {
    notice.value = '正在进入排程直播画面…'
    notice.value = await stage(action, gesture)
    return notice.value
  }
  if (narration) {
    opening.value=action==='opening'
    feedback.value=dialog.value=''
    speaking.value = true
    const labels: Record<string,string> = { both: '开场连播平台介绍', platform: 'XCAGI 平台介绍', website: '官网与软件实机', 'website-demo': '产品实机演示', product: '产品介绍与实机演示', demo: '实机演示', workflow: '工作流程展示', promo: '公司宣传与合作咨询', case: '产品案例分享', learning: '工具体验' }
    notice.value = action === 'opening' ? (labels[gesture || ''] || '修茈科技五分钟开场') + (gesture && labels[gesture] ? ' · 真实录屏' : ' · MiMo 冰糖') : '正在用 MiMo 合成并播放…'
  }
  try {
    notice.value = await stage(action, action === 'speak' ? script.value : action === 'opening' && live.value ? (gesture ? gesture+'-live' : 'live') : gesture)
    if (action === 'emotion' && gesture && ['舞台情绪已切换', '已恢复台词和语调驱动'].includes(notice.value)) mood.value = gesture
    if (action === 'director' && gesture && notice.value === '镜头已切换') shot.value = gesture
    if (notice.value.includes('已载入本地素材')) shot.value = 'present'
    if (action === 'show' || action === 'portrait') ready.value = notice.value.includes('请在直播伴侣添加窗口')
    if (action === 'close' || notice.value.includes('请先打开')) {
      ready.value = false
      mood.value = shot.value = 'auto'
    }
    return notice.value
  } catch {
    ready.value = false
    notice.value = '舞台连接失败，请重新打开舞台'
    return notice.value
  } finally {
    if (narration) { speaking.value=opening.value=false; void disconnect() }
  }
}
function leave() {
  void disconnect()
  if (speaking.value) void output('stop')
  live.value=false
  room.value=feedback.value=dialog.value=''
}
watch(getRuntimeTenantStorageScopeInput,(a,b)=>{if(JSON.stringify(a)!==JSON.stringify(b)) leave()})
onDeactivated(leave)
onBeforeUnmount(() => {clearInterval(timer); leave()})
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
      <div v-if="stage" class="formats">
        <button @click="output('show')">打开横屏</button>
        <button @click="output('portrait')">打开竖屏</button>
        <button :disabled="speaking || !ready" @click="output('opening')">播放五分钟开场</button>
        <button :disabled="speaking || !ready" @click="output('opening','platform')">平台介绍</button>
        <button :disabled="speaking || !ready" @click="output('opening','both')">开场连播平台介绍</button>
        <button :disabled="speaking || !ready" @click="output('opening','website')">官网与软件实机</button>
        <button :disabled="speaking" @click="output('demo')">试播全部动作</button>
      </div>
    <div class="live-columns">
    <LiveWeek v-if="stage" :ready="ready" :speaking="speaking" :manual="manual" :shots="shots" :direct="direct" :run="runSlot" @opening="output('opening')" />
    <div class="live-panels">
    <section v-if="stage">
      <h2>讲解互动</h2>
      <label><input type="checkbox" v-model="live" :disabled="speaking"> 小X实时回答 · 公开产品知识库 + MiMo</label>
      <p>{{ live ? '问题和本次最近两轮问答将交给账号模型处理。仅播报带公开资料依据的回答，服务异常时跳过。' : '使用本机预录的常见答复。勾选实时回答后再开始播放，支持连续追问。' }}</p>
      <div class="moods">
        <input v-model="question" maxlength="120" aria-label="模拟弹幕" @keyup.enter="submit">
        <button :disabled="!opening || !question.trim()" @click="submit">模拟提问</button>
        <button v-if="opening" @click="output('stop')">停止讲解</button>
      </div>
      <div>
        <input v-model="room" aria-label="直播间号" placeholder="抖音直播间数字房间号" maxlength="24" :disabled="listening || connecting">
        <button v-if="listening || connecting" @click="disconnect">断开弹幕</button>
        <button v-else :disabled="!opening || !/^\d+$/.test(room)" @click="connect">监听弹幕</button>
      </div>
      <p role="status">{{ channel }}　{{ opening ? feedback : '' }}　{{ opening ? dialog : '' }}</p>
      <h2>小C直播舞台</h2>
      <div aria-label="导播镜头" class="moods">
        <span>镜头</span>
        <button v-for="(label, key) in shots" :key="key" :aria-pressed="shot === key"
          @click="output('director', key)">{{ label }}</button>
      </div>
      <div aria-label="直播素材" class="moods"><span>素材</span>
        <button v-for="(label, key) in sources" :key="key" @click="output('director', key)">{{ label }}</button>
      </div>
      <div aria-label="小C情绪" class="moods">
        <span>情绪</span>
        <button v-for="(label, key) in moods" :key="key" :aria-pressed="mood === key"
          @click="output('emotion', key)">{{ label }}</button>
      </div>
      <div aria-label="小C动作"><span>动作</span>
        <button v-for="(label, key) in gestures" :key="key" @click="output('gesture', key)">{{ label }}</button>
      </div>
      <textarea v-model="script" rows="3" maxlength="240" aria-label="播报稿" :disabled="speaking" />
      <div>
        <button :disabled="speaking || !script.trim()" @click="output('speak')">MiMo 播报并显示字幕</button>
        <button :disabled="!speaking" @click="output('stop')">停止播报</button>
        <button @click="output('close')">关闭舞台</button>
      </div>
      <p role="status">{{ notice }}</p>
    </section>
    <section :aria-busy="busy">
      <h2>{{ status.account || '开播检查' }}</h2>
      <p role="status">{{ busy ? '正在处理，请留意系统确认窗口…' : status.message }}</p>
      <div v-if="bridge">
        <button :disabled="busy" @click="run('open')">打开直播伴侣</button>
        <button :disabled="busy" @click="run('check')">重新检查</button>
        <button class="start" :disabled="busy || status.state !== 'ready'" @click="run('start')">开始直播</button>
      </div>
      <p>请在直播伴侣中设置场景、检查收音并关闭隐私信息。确认开播后，画面和声音可能立即公开。</p>
    </section>
    </div>
    </div>
  </main>
</template>

<style scoped>
main { max-width: 1260px; margin: 0 auto; padding: 24px; height: 100%; overflow-y: auto; box-sizing: border-box; }
small { color: #088879; font-weight: 600; }
.formats { margin: 16px 0; }
.moods { margin-bottom: 12px; }
div span { align-self: center; font-size: 13px; opacity: .76; }
.moods [aria-pressed=true] { background: #5741a0; border-color: #5741a0; color: white; }
.formats button { color: #55409a; background: #f1edff; }
input:not([type=checkbox]) { flex:1; min-width:140px; color:inherit; background:transparent; border:1px solid #8494aa66; border-radius:8px; padding:9px; font:inherit }
textarea { width: 100%; box-sizing: border-box; padding: 12px; border-radius: 10px; margin: 14px 0; font: inherit; color: inherit; background: transparent; }
section { margin-bottom: 16px; padding: 24px; border: 1px solid #8494aa55; border-radius: 16px; }
h2 { margin: 0; font-size: 20px; }
p { line-height: 1.7; opacity: .82; }
div { display: flex; flex-wrap: wrap; gap: 10px; }
button { border: 1px solid #8494aa66; color: inherit; background: transparent; padding: 10px 16px; border-radius: 9px; cursor: pointer; }
.start { background: #087568; color: white; margin-left: auto; }
button:disabled { opacity: .45; cursor: default; }
.live-columns { display:flex; flex-wrap:nowrap; gap:20px; align-items:flex-start; margin:16px 0; }
.live-columns > * { flex:1 1 0; min-width:0; }
.live-panels { display:flex; flex-direction:column; flex-wrap:nowrap; gap:16px; }
.live-panels > section { margin-bottom:0; }
@media (max-width: 1159px) {
  .live-columns { flex-direction:column; }
  .live-columns > * { width:100%; }
}
</style>
