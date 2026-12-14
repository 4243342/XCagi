<template>
  <section class="maintenance card" aria-label="自治与维护执行">
    <header><div><h3>自治与维护执行</h3></div><button :disabled="loading" @click="load">刷新状态</button></header>
    <p role="status">{{ loading ? '正在读取维护状态…' : connected === null ? '维护执行服务连接状态尚未核实' : connected ? '执行服务已连接' : '尚未配置维护任务' }} · {{ environment }}</p>
    <p v-if="error" role="alert" class="error">{{ error }}</p>
    <p v-if="message" role="status">{{ message }}</p>
    <div v-for="[key, item] in uncertain" :key="key" role="alert" class="approval error">
      <span>{{ item.label }} · 编号 {{ item.id }} · {{ item.reason }}。请核对原记录，避免重复提交。</span>
      <button :disabled="!item.refreshed" @click="acknowledge(key)">已核对原记录</button>
    </div>
    <div class="actions"><button v-for="task in tasks" :key="task.action" :disabled="busy || !connected || uncertain.has('run:' + task.action)" @click="run(task)">申请{{ task.label }}</button></div>
    <p v-if="!loading && connected === true && !tasks.length">暂无可用维护任务。</p>
    <h4>待审批</h4>
    <p v-if="!pending.length">{{ connected ? '当前没有待审批维护任务。' : '待审批状态尚未核实。' }}</p>
    <div v-for="item in pending" :key="item.action_id" class="approval">
      <span>{{ item.label }} · 等待管理员处理</span>
      <button :disabled="busy || uncertain.has('review:' + item.action_id)" @click="review(item.action_id, 'resume')">批准并执行</button>
      <button :disabled="busy || uncertain.has('review:' + item.action_id)" @click="review(item.action_id, 'reject')">拒绝</button>
    </div>
    <h4>执行记录</h4>
    <table v-if="executions.length"><thead><tr><th>任务</th><th>执行状态</th><th>开始时间</th><th>恢复结果</th><th>操作</th></tr></thead>
      <tbody><tr v-for="row in executions" :key="row.id"><td>{{ row.label }}<small>编号 {{ row.id }}</small></td><td>{{ statusLabel(row.status) }}</td><td>{{ row.started_at || '未提供' }}</td><td>{{ row.recovery === 'verified' ? '已核实恢复' : '尚未核实' }}</td><td><button @click="showEvidence(row.id)">执行日志</button> <button v-if="['running', 'scheduled'].includes(row.status)" :disabled="cancelling || uncertain.has('cancel:' + row.id)" @click="cancel(row.id)">取消任务</button><span v-else>—</span></td></tr></tbody>
    </table>
    <p v-else>{{ connected ? '暂无执行记录。' : '执行记录尚未读取成功。' }}</p>
    <el-drawer v-model="evidenceOpen" title="维护执行日志" size="min(620px, 94vw)" append-to-body destroy-on-close>
      <p v-if="evidenceLoading">正在读取执行日志…</p>
      <p v-else-if="evidenceError" role="alert">{{ evidenceError }}</p>
      <template v-else-if="evidence"><p>编号 {{ evidence.id }} · {{ statusLabel(evidence.status) }} · 恢复结果尚未核实</p>
        <p>最近 200 行</p><pre class="execution-log">{{ evidence.entries.map(row => [row.time, row.node, row.stepctx, row.log].filter(Boolean).join(' ')).join('\n') || '暂无日志' }}</pre>
      </template>
    </el-drawer>
  </section>
</template>
<script setup lang="ts">
import { onMounted, onUnmounted, ref, watch } from 'vue'
import { ElDrawer } from 'element-plus'
import 'element-plus/dist/index.css'
import { useVisiblePolling } from '@host/composables/messenger/useVisiblePolling'
import api from '@/api/core'
import { readWithDeadline } from '@host/utils/readDeadline'
import { getAuthSessionEpoch } from '@host/utils/authSessionCache'
import { productReadAccountEpoch } from '@host/utils/productReadAccountScope'
import { appConfirm } from '@/utils/appDialog'
const prefix = '/api/xcmax/admin/autonomy'
type Task = { action: string; label: string }
type Execution = Task & { id: string; status: string; started_at?: string; recovery: string }
type Pending = { action_id: string; label: string }
type Snapshot = { ok: boolean; connected: boolean; environment: string; tasks: Task[]; executions: Execution[]; pending: Pending[] }
type Evidence = { ok: boolean; id: string; status: string; entries: Record<string, string | null>[] }
const tasks = ref<Task[]>([]), executions = ref<Execution[]>([])
const pending = ref<Pending[]>([])
const connected = ref<boolean | null>(null), loading = ref(false), busy = ref(false), cancelling = ref(false)
const environment = ref('环境尚未核实'), error = ref(''), message = ref('')
const evidenceOpen = ref(false), evidenceLoading = ref(false), evidenceError = ref('')
const evidence = ref<Evidence | null>(null)
type Receipt = { ok: boolean; state?: string; action_id?: string; action?: { action_id?: string; state?: string } }
type Operation = {
  key: string; id: string; label: string; path: string; body: Record<string, unknown>
  confirmation: string; available: () => boolean; validate: (receipt: Receipt) => string
}
const uncertain = ref(new Map<string, { label: string; id: string; reason: string; refreshed: boolean }>())
const writes = new Set<AbortController>()
let generation = 0

async function acknowledge(key: string) {
  const item = uncertain.value.get(key)
  if (!item?.refreshed) return
  if (await appConfirm(`已核对编号 ${item.id} 的实际结果？确认只解除本页操作限制，不会再次提交。`)
    && uncertain.value.get(key) === item) uncertain.value.delete(key)
}
let evidenceRead: AbortController | undefined
let snapshotRead: AbortController | undefined
// The upstream console may make two sequential ten-second reads.
const readBudget = 25_000
function closeEvidence() {
  evidenceRead?.abort()
  evidenceRead = undefined
  evidenceLoading.value = false
  evidence.value = null
  evidenceError.value = ''
}
watch(evidenceOpen, open => { if (!open) closeEvidence() }, { flush: 'sync' })
async function showEvidence(id: string) {
  evidenceRead?.abort()
  const current = new AbortController()
  evidenceRead = current
  evidenceOpen.value = true; evidenceLoading.value = true; evidenceError.value = ''; evidence.value = null
  try {
    const data = await readWithDeadline(
      signal => api.get<Evidence>(`${prefix}/maintenance/${encodeURIComponent(id)}/evidence`, {}, { signal, retry: false }),
      readBudget, '执行日志读取超时，请重新读取原任务。', current,
    )
    if (current !== evidenceRead) return
    if (data?.ok !== true || data.id !== id || typeof data.status !== 'string'
      || !Array.isArray(data.entries) || data.entries.some(row => !row || typeof row !== 'object' || Array.isArray(row))) {
      throw new Error('执行日志返回不完整或编号不符，请核对原任务。')
    }
    evidence.value = data
  } catch (cause) { if (current === evidenceRead) evidenceError.value = cause instanceof Error ? cause.message : '执行日志读取失败' }
  finally { if (current === evidenceRead) { evidenceRead = undefined; evidenceLoading.value = false } }
}
function statusLabel(status: string) { return ({ succeeded: '执行成功', failed: '执行失败', running: '执行中', scheduled: '等待执行', aborted: '已取消', timedout: '执行超时' } as Record<string, string>)[status] || '结果待核实' }
async function load() {
  if (loading.value) return false
  const current = new AbortController()
  snapshotRead = current
  loading.value = true
  try {
    const data = await readWithDeadline(
      signal => api.get<Snapshot>(`${prefix}/maintenance`, {}, { signal, retry: false }),
      readBudget, '维护状态读取超时，请刷新核对。', current,
    )
    if (current !== snapshotRead) return
    if (data?.ok !== true || typeof data.connected !== 'boolean' || typeof data.environment !== 'string'
      || !Array.isArray(data.tasks) || data.tasks.some(task => !task?.action || !task.label)
      || !Array.isArray(data.executions) || data.executions.some(row => typeof row?.id !== 'string'
        || !/^[1-9][0-9]*$/.test(row.id) || typeof row.status !== 'string')
      || !Array.isArray(data.pending) || data.pending.some(row => !row?.action_id || !row.label)) {
      throw new Error('维护状态返回不完整')
    }
    for (const item of uncertain.value.values()) item.refreshed = true
    connected.value = data.connected; environment.value = data.environment
    tasks.value = data.tasks; executions.value = data.executions; pending.value = data.pending; error.value = ''; return true
  } catch (cause) {
    if (current !== snapshotRead) return
    connected.value = null; environment.value = '环境尚未核实'; tasks.value = []; executions.value = []; pending.value = []
    error.value = cause instanceof Error ? cause.message : '维护状态读取失败，请重新读取。'; return false
  } finally { if (current === snapshotRead) { snapshotRead = undefined; loading.value = false } }
}
// The executor polls for 120 seconds, plus submission, lookup and abort I/O.
// A client deadline ends waiting only. Never resubmit a command from polling.
async function mutate(op: Operation) {
  const isCancel = op.key.startsWith('cancel:')
  const active = isCancel ? cancelling : busy
  const epoch = generation
  const unavailable = () => active.value || uncertain.value.has(op.key) || !op.available()
  if (unavailable() || !await appConfirm(op.confirmation) || epoch !== generation || unavailable()) return
  const controller = new AbortController()
  writes.add(controller)
  active.value = true
  message.value = ''
  try {
    const receipt = await readWithDeadline(
      signal => api.post<Receipt>(`${prefix}/${op.path}`, op.body, { signal, retry: false, authRetried: true }),
      isCancel ? 30_000 : 180_000, '等待超时', controller,
    )
    if (epoch !== generation) return
    const notice = receipt?.ok === true && op.validate(receipt)
    if (!notice) throw new Error('回执未确认')
    message.value = notice
  } catch {
    if (epoch !== generation) return
    uncertain.value.set(op.key, {
      id: op.id, label: op.label, refreshed: false,
      reason: controller.signal.aborted ? '等待超时，回执未确认' : '回执未确认',
    })
  } finally {
    writes.delete(controller)
  }
  // A snapshot started before the response cannot reconcile this request.
  snapshotRead?.abort()
  loading.value = false
  try { await load() }
  finally { if (epoch === generation) active.value = false }
}

function run(task: Task) {
  const id = crypto.randomUUID()
  return mutate({
    key: 'run:' + task.action, id, label: task.label, path: 'maintenance/run',
    body: { action: task.action, request_id: id },
    confirmation: `申请${task.label}？该动作将经过风险检查，需要审批时会进入待办。`,
    available: () => connected.value === true && tasks.value.some(row => row.action === task.action),
    validate: receipt => {
      if (receipt.action_id !== 'maintenance:' + id) return ''
      switch (receipt.state) {
        case 'pending_approval':
        case 'approval_requested': return '已提交审批，尚未执行。'
        case 'executed': return '已执行，请查看执行记录和恢复结果。'
        // execution_failed also covers lost acknowledgements and pending aborts.
        case 'execution_failed': return ''
        default: return ''
      }
    },
  })
}
function review(id: string, action: 'resume' | 'reject') {
  const approve = action === 'resume'
  return mutate({
    key: 'review:' + id, id, label: approve ? '批准并执行' : '拒绝申请',
    path: `actions/${encodeURIComponent(id)}/${action}`,
    body: approve ? {} : { reason: '管理端拒绝维护申请' },
    confirmation: approve ? '批准并执行此维护任务？' : '拒绝此维护申请？',
    available: () => pending.value.some(item => item.action_id === id),
    validate: receipt => {
      if (receipt.action?.action_id !== id || receipt.action.state !== (approve ? 'executed' : 'rejected')) return ''
      return approve ? '已执行，请查看执行记录和恢复结果。' : '已拒绝维护申请。'
    },
  })
}
function cancel(id: string) {
  return mutate({
    key: 'cancel:' + id, id, label: '取消任务', path: `maintenance/${encodeURIComponent(id)}/cancel`, body: {},
    confirmation: '请求取消此任务？已经发生的操作不会自动撤销。',
    available: () => executions.value.some(row => row.id === id && ['running', 'scheduled'].includes(row.status)),
    validate: receipt => receipt.state === 'cancel_requested' ? '已请求取消，最终状态以任务记录为准。' : '',
  })
}
const polling = useVisiblePolling(async () => Boolean(await load()), 10000, 60000)
onMounted(() => { void load(); polling.start() })
function retire() {
  generation++
  for (const controller of writes) controller.abort()
  writes.clear()
  uncertain.value.clear()
  snapshotRead?.abort()
  snapshotRead = undefined
  closeEvidence()
  evidenceOpen.value = false
  loading.value = busy.value = cancelling.value = false
  tasks.value = []; executions.value = []; pending.value = []
  connected.value = null; environment.value = '环境尚未核实'
  error.value = message.value = ''
}
watch([getAuthSessionEpoch, productReadAccountEpoch], retire, { flush: 'sync' })
onUnmounted(() => { retire(); polling.stop() })
</script>
<style scoped>
.execution-log { white-space:pre-wrap; overflow-wrap:anywhere; font-size:12px; }
.maintenance { padding: 20px; border: 1px solid var(--admin-border, #dce3ed); border-radius: 12px; }
header,.actions,.approval { display:flex; align-items:center; justify-content:space-between; gap:12px; flex-wrap:wrap; }
h3 { margin:0; font-size:18px; } p,small { color:var(--admin-muted,#64748b); } small { display:block; }
.actions { justify-content:flex-start; } button { padding:8px 14px; border:1px solid #cbd5e1; border-radius:7px; background:var(--admin-card-bg,#fff); color:inherit; cursor:pointer; } button:disabled { opacity:.5; cursor:not-allowed; }
table { width:100%; border-collapse:collapse; } th,td { text-align:left; padding:12px 8px; border-bottom:1px solid #e2e8f0; } .error { color:#b42318; overflow-wrap:anywhere; } .approval { padding:12px 0; }
</style>
