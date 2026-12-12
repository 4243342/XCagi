<template>
  <section class="maintenance card" aria-label="自治与维护执行">
    <header><div><h3>自治与维护执行</h3></div><button :disabled="loading" @click="load">刷新状态</button></header>
    <p role="status">{{ loading ? '正在读取维护状态…' : connected === null ? '维护执行服务连接状态尚未核实' : connected ? '执行服务已连接' : '尚未配置维护任务' }} · {{ environment }}</p>
    <p v-if="error" role="alert" class="error">{{ error }}</p>
    <p v-if="message" role="status">{{ message }}</p>
    <div class="actions"><button v-for="task in tasks" :key="task.action" :disabled="busy || !connected" @click="run(task)">申请{{ task.label }}</button></div>
    <p v-if="!loading && connected === true && !tasks.length">暂无可用维护任务。</p>
    <h4>待审批</h4>
    <p v-if="!pending.length">{{ connected ? '当前没有待审批维护任务。' : '待审批状态尚未核实。' }}</p>
    <div v-for="item in pending" :key="item.action_id" class="approval">
      <span>{{ item.label }} · 等待管理员处理</span>
      <button :disabled="busy" @click="review(item.action_id, 'resume')">批准并执行</button>
      <button :disabled="busy" @click="review(item.action_id, 'reject')">拒绝</button>
    </div>
    <h4>执行记录</h4>
    <table v-if="executions.length"><thead><tr><th>任务</th><th>执行状态</th><th>开始时间</th><th>恢复结果</th><th>操作</th></tr></thead>
      <tbody><tr v-for="row in executions" :key="row.id"><td>{{ row.label }}<small>编号 {{ row.id }}</small></td><td>{{ statusLabel(row.status) }}</td><td>{{ row.started_at || '未提供' }}</td><td>{{ row.recovery === 'verified' ? '已核实恢复' : '尚未核实' }}</td><td><button @click="showEvidence(row.id)">执行日志</button> <button v-if="['running', 'scheduled'].includes(row.status)" :disabled="cancelling" @click="cancel(row.id)">取消任务</button><span v-else>—</span></td></tr></tbody>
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
let generation = 0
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
    connected.value = data.connected; environment.value = data.environment
    tasks.value = data.tasks; executions.value = data.executions; pending.value = data.pending; error.value = ''; return true
  } catch (cause) {
    if (current !== snapshotRead) return
    connected.value = null; environment.value = '环境尚未核实'; tasks.value = []; executions.value = []; pending.value = []
    error.value = cause instanceof Error ? cause.message : '维护状态读取失败，请重新读取。'; return false
  } finally { if (current === snapshotRead) { snapshotRead = undefined; loading.value = false } }
}
async function mutate(path: string, body: Record<string, unknown>, confirmation: string) {
  const isCancel = path.endsWith('/cancel')
  const epoch = generation
  const occupied = () => isCancel ? cancelling.value : busy.value
  if (occupied() || !await appConfirm(confirmation) || epoch !== generation || occupied()) return
  const active = isCancel ? cancelling : busy
  active.value = true
  error.value = message.value = ''
  try {
    const result = await api.post<{ ok: boolean; state?: string }>(`${prefix}/${path}`, body)
    if (epoch !== generation) return
    if (result?.ok !== true) throw new Error('操作未确认成功，请刷新查看真实状态。')
    message.value = result.state === 'pending_approval' ? '已提交审批，尚未执行。' : result.state === 'execution_failed' ? '执行未成功，请查看任务记录。' : result.state === 'cancel_requested' ? '已请求取消，最终状态以任务记录为准。' : '处理已返回，请查看执行记录和恢复结果。'
    await load()
  } catch (cause) { if (epoch === generation) error.value = `${cause instanceof Error ? cause.message : '操作结果未确认'}；请刷新核对，避免重复申请。` }
  finally { if (epoch === generation) active.value = false }
}
function run(task: Task) { return mutate('maintenance/run', { action: task.action, request_id: crypto.randomUUID() }, `申请${task.label}？该动作将经过风险检查，需要审批时会进入待办。`) }
function review(id: string, action: string) { return mutate(`actions/${encodeURIComponent(id)}/${action}`, { reason: '管理端拒绝维护申请' }, action === 'resume' ? '批准并执行此维护任务？' : '拒绝此维护申请？') }
function cancel(id: string) { return mutate(`maintenance/${encodeURIComponent(id)}/cancel`, {}, '请求取消此任务？已经发生的操作不会自动撤销。') }
const polling = useVisiblePolling(async () => Boolean(await load()), 10000, 60000)
onMounted(() => { void load(); polling.start() })
function retire() {
  generation++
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
table { width:100%; border-collapse:collapse; } th,td { text-align:left; padding:12px 8px; border-bottom:1px solid #e2e8f0; } .error { color:#b42318; } .approval { padding:12px 0; }
</style>
