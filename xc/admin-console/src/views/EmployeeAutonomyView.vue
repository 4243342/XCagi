<template>
  <div class="employee-autonomy-view page-content" id="view-employee-autonomy">
    <div class="page-header">
      <div>
        <h2>员工自治</h2>
      </div>
      <div class="header-actions">
        <button class="btn btn-secondary" type="button" :disabled="loading || acting" @click="refresh">
          {{ loading ? '刷新中…' : '刷新' }}
        </button>
        <button class="btn btn-primary" type="button" :disabled="!selectedIds.length || writeLocked" @click="batchApprove">
          批量通过 ({{ selectedIds.length }})
        </button>
      </div>
    </div>
    <p v-if="error" role="alert" class="banner-error">{{ error }}</p>

    <nav class="tabs">
      <button type="button" :class="{ active: tab === 'consistency' }" @click="tab = 'consistency'">自洽总览</button>
      <button type="button" :class="{ active: tab === 'suggestions' }" @click="tab = 'suggestions'">建议看板</button>
      <button type="button" :class="{ active: tab === 'questions' }" @click="tab = 'questions'">问答</button>
      <button type="button" :class="{ active: tab === 'scorecard' }" @click="tab = 'scorecard'">成绩单</button>
    </nav>

    <section v-show="tab === 'consistency'" class="consistency-panel">
      <div class="summary-grid">
        <article class="metric-card" :class="runtimeClass">
          <span>系统运行态</span>
          <strong>{{ runtimeClass === 'unknown' ? metricPlaceholder('运行态') : runtimeClass === 'healthy' ? '健康' : '降级' }}</strong>
          <small v-if="countsKnown">
            失败 {{ numberValue(runtimeSummary.actionable_failing) }} · 停摆 {{ numberValue(runtimeSummary.actionable_stale) }}
          </small>
          <small v-else-if="runtimeKnown">调度账本未读取，失败及停摆数量待核实</small>
        </article>
        <article class="metric-card" :class="cronKnown ? runtimeSummary.actionable_never_run ? 'degraded' : 'healthy' : 'unknown'">
          <span>定时岗位回执</span>
          <strong>{{ cronKnown ? `${numberValue(employeeDuty.observed_cron_count)} / ${numberValue(employeeDuty.registered_cron_count)}` : metricPlaceholder('运行态') }}</strong>
          <small v-if="cronKnown">仅统计已注册定时岗位 · 未运行 {{ numberValue(runtimeSummary.actionable_never_run) }} · 审批保留 {{ numberValue(employeeDuty.approval_required_count) }}</small>
        </article>
        <article class="metric-card" :class="{ unknown: !coverageKnown }">
          <span>能力证明</span>
          <strong>{{ coverageKnown ? `${numberValue(coverage.proven_count)} / ${numberValue(coverage.planned_count)}` : metricPlaceholder('履职覆盖') }}</strong>
          <small v-if="coverageKnown">近 {{ coverage.window_hours ?? 24 }} 小时 · {{ formatPercent(coverage.proof_ratio) }}</small>
        </article>
        <article class="metric-card" :class="{ unknown: !productionKnown }">
          <span>生产履职</span>
          <strong>{{ productionKnown ? `${numberValue(coverage.production_proven_count)} / ${numberValue(coverage.planned_count)}` : metricPlaceholder('履职覆盖') }}</strong>
          <small v-if="productionKnown">近 {{ coverage.production_window_hours ?? 720 }} 小时 · {{ formatPercent(coverage.production_proof_ratio) }} · {{ platformLlmLabel }}</small>
        </article>
      </div>


      <article class="card consistency-card local-proof" aria-label="本机派工回执">
        <header>
          <div>
            <h3>本机派工回执</h3>
            <small>当前管理会话 · 过去 24 小时。只读核对本机账本，不计入市场能力证明、生产履职或 L4 认证。</small>
          </div>
          <button type="button" class="btn btn-secondary" :disabled="checkingLocal" @click="checkLocal">
            {{ checkingLocal ? '核验中…' : '核验本机派工' }}
          </button>
        </header>
        <div role="status" aria-live="polite">
          <template v-if="localProof">
            <strong v-if="localProof.partial">部分派工记录待核实，以下仅列出本次核验结果。</strong>
            <strong v-else>已核验 {{ localProof.verified.length }} / {{ ALL_PLANNED_YUANGON_PKG_IDS.size }} 岗</strong>
            <div v-if="localProof.verified.length" class="employee-tags verified">
              已核验
              <span v-for="id in localProof.verified" :key="id" :title="id">{{ employeeLabel(id) }}</span>
            </div>
            <div v-if="localProof.unverified.length" class="employee-tags policy">
              待核实
              <button v-for="id in localProof.unverified" :key="id" class="btn btn-secondary" type="button"
                :disabled="!!rehearsing" @click="rehearse(id)">{{ employeeLabel(id) }} · {{ rehearsing === id ? '提交中' : '只读演练' }}</button>
              <small v-if="notice">{{ notice }}</small>
            </div>
          </template>
          <span v-else-if="checkingLocal">正在读取本机派工回执…</span>
          <span v-else-if="localReadFailed">未取得完整有效的本机回执，岗位状态待核实。可重新核验。</span>
        </div>
      </article>

      <div class="consistency-grid">
        <article class="card consistency-card">
          <h3>需处理运行项</h3>
          <div v-if="issueJobs.length" class="issue-list">
            <div v-for="job in issueJobs" :key="String(job.job_id)" class="issue-row">
              <span class="state-tag" :class="String(job.state || '')">{{ job.state || 'unknown' }}</span>
              <span>{{ job.job_id || '—' }}</span>
              <code>{{ job.diagnostic_reason || job.diagnostic_error_code || job.last_error_code || '无安全错误码' }}</code>
            </div>
          </div>
          <div v-else class="empty compact">{{ countsKnown && !runtimeSummary.actionable_failing && !runtimeSummary.actionable_stale ? '没有失败或停摆任务' : '运行明细尚待核实' }}</div>
        </article>

        <article class="card consistency-card">
          <h3>未履职定时岗位</h3>
          <div v-if="neverRunEmployeeIds.length" class="employee-tags">
            <span v-for="employeeId in neverRunEmployeeIds" :key="employeeId" :title="employeeId">{{ employeeLabel(employeeId) }}</span>
          </div>
          <div v-else class="empty compact">{{ !Array.isArray(employeeDutyDetails.never_run_employee_ids) ? '定时岗位回执尚待核实' : employeeDuty.registered_cron_count === 0 ? '暂无已注册定时岗位' : employeeDuty.registered_cron_count > 0 && employeeDuty.observed_cron_count === employeeDuty.registered_cron_count ? '所有已注册定时岗位均有运行回执' : '定时岗位回执尚待核实' }}</div>
          <small>定时调度回执不等于任务成功或全量员工能力证明{{ coverageKnown ? `（全部 ${coverage.planned_count} 岗）` : '' }}。</small>
        </article>

        <article class="card consistency-card">
          <h3>未完成能力证明</h3>
          <div v-if="unprovenEmployeeIds.length" class="employee-tags">
            <button v-for="id in unprovenEmployeeIds" :key="id" :title="id" :aria-pressed="selectedDuty === id"
              @click="selectedDuty = selectedDuty === id ? '' : id">{{ employeeLabel(id) }}</button>
          </div>
          <div v-else class="empty compact">{{ coverageKnown && coverage.planned_count > 0 ? '全部员工均有有效能力回执' : '能力回执尚待核实' }}</div>
          <template v-if="selectedDuty && unprovenEmployeeIds.includes(selectedDuty)">
            <small>{{ employeeLabel(selectedDuty) }} · 先核对原任务。接单后仍需取得实际执行回执。</small>
            <DutyCronHandoffs :key="selectedDuty" :employee-id="selectedDuty" />
          </template>
        </article>

        <article class="card consistency-card">
          <h3>需人工审批岗位</h3>
          <div v-if="approvalRequiredEmployeeIds.length" class="employee-tags policy">
            <span v-for="employeeId in approvalRequiredEmployeeIds" :key="employeeId" :title="employeeId">{{ employeeLabel(employeeId) }}</span>
          </div>
          <div v-else class="empty compact">{{ Array.isArray(employeeDutyDetails.approval_required_employee_ids) ? '没有待审批的高风险岗位' : '岗位审批状态尚待核实' }}</div>
        </article>
      </div>
    </section>

    <section v-show="tab === 'suggestions'" class="card table-card">
      <table v-if="suggestions.length" class="data-table suggestion-table">
        <thead>
          <tr>
            <th></th>
            <th>提出方 / 关联员工</th>
            <th>建议</th>
            <th>状态</th>
            <th>操作</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="row in suggestions" :key="String(row.id)">
            <td>
              <input v-model="selectedIds" :disabled="writeLocked" type="checkbox" :value="row.id" />
            </td>
            <td><span>{{ employeeLabel(row.source_employee_id || row.employee_id || row.employee) }}</span><small v-if="Array.isArray(row.target_employee_ids)" class="suggestion-targets">{{ row.target_employee_ids.map(employeeLabel).join('、') }}</small></td>
            <td>{{ row.title || row.summary || row.suggestion || '—' }}</td>
            <td>{{ suggestionStates[String(row.status)] || row.status || '未记录' }}</td>
            <td><div class="ops"><button type="button" class="link" :disabled="writeLocked" @click="approveOne(row.id)">通过</button><button type="button" class="link danger" :disabled="writeLocked" @click="rejectOne(row.id)">拒绝</button></div></td>
          </tr>
        </tbody>
      </table>
      <div v-else class="empty">{{ sectionState['建议'] || '暂无建议' }}</div>
    </section>

    <section v-show="tab === 'questions'" class="card">
      <div v-if="retortStats.open" class="retort-banner" :class="retortStats.critical ? 'critical' : ''">
        Retort 待澄清 {{ retortStats.open }} 条
        <template v-if="retortStats.critical"> · 其中 {{ retortStats.critical }} 条即将超时</template>
      </div>
      <div v-for="q in questions" :key="String(q.id)" class="qa-item" :class="urgencyClass(q)">
        <div class="qa-q">
          <span v-if="isRetortQuestion(q)" class="retort-tag">Retort 澄清</span>
          <span v-if="urgencyLabel(q)" class="urgency-tag" :class="urgencyClass(q)">{{ urgencyLabel(q) }}</span>
          {{ q.question || q.content || q.title }}
        </div>
        <div class="qa-meta">
          {{ q.employee_id ? employeeLabel(q.employee_id) : '—' }} · {{ q.asked_at || q.created_at || '' }}
          <template v-if="countdownText(q)"> · {{ countdownText(q) }}</template>
          <template v-else-if="q.expires_at"> · 截止 {{ q.expires_at }}</template>
        </div>
        <div v-if="structuredQuestions(q).length" class="qa-multi">
          <div v-for="sub in structuredQuestions(q)" :key="String(sub.id)" class="qa-sub">
            <label>{{ sub.question || sub.id }}</label>
            <input
              :disabled="acting" v-model="structuredAnswers[answerKey(q.id, sub.id)]"
              type="text"
              :placeholder="sub.blocking === false ? '可选补充' : '必答：确认意图/风险边界'"
            />
          </div>
          <div class="qa-answer">
            <input :disabled="acting" v-model="answers[String(q.id)]" type="text" placeholder="或统一答复（覆盖全部必答题）" />
            <button type="button" class="btn btn-primary" :disabled="writeLocked" @click="answerOne(q)">提交</button>
          </div>
        </div>
        <div v-else class="qa-answer">
          <input :disabled="acting" v-model="answers[String(q.id)]" type="text" placeholder="输入答复（确认意图/风险边界）" />
          <button type="button" class="btn btn-primary" :disabled="writeLocked" @click="answerOne(q)">提交</button>
        </div>
      </div>
      <div v-if="!questions.length" class="empty">{{ sectionState['问答'] || '暂无待答问题' }}</div>
    </section>

    <section v-show="tab === 'scorecard'" class="card table-card">
      <table v-if="scorecard.length" class="data-table">
        <thead>
          <tr>
            <th>员工</th>
            <th>任务数</th>
            <th>成功率</th>
            <th>最近活跃</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="(row, idx) in scorecard" :key="String(row.employee_id || idx)">
            <td>{{ row.employee_id ? employeeLabel(row.employee_id) : row.name || '—' }}</td>
            <td>{{ row.total_tasks ?? row.task_count ?? '—' }}</td>
            <td>{{ formatRate(row.success_rate) }}</td>
            <td>{{ row.last_run_at || row.last_active_at || row.updated_at || '—' }}</td>
          </tr>
        </tbody>
      </table>
      <div v-else class="empty">{{ sectionState['成绩单'] || '暂无成绩单数据' }}</div>
    </section>
  </div>
</template>

<script lang="ts">
export default { name: 'EmployeeAutonomyView' }
</script>
<script setup lang="ts">
import { computed, onDeactivated, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import DutyCronHandoffs from '../components/workflow/dutyRoster/DutyCronHandoffs.vue'
import { useRoute } from 'vue-router'
import { xcmaxEmployeeAutonomyApi } from '../api/xcmaxEmployeeAutonomy'
import { appAlert, appPrompt } from '@/utils/appDialog'
import { readWithDeadline } from '@/utils/readDeadline'
import { getAuthSessionEpoch } from '@/utils/authSessionCache'
import { productReadScopeKey } from '@/utils/productReadAccountScope'
import { ALL_PLANNED_YUANGON_PKG_IDS, YUANGON_PKG_ROLE_LABELS } from '@/domain/yuangonDutyRoster'
const employeeLabel = (id: unknown) => id === 'evolution-engine' ? '自进化服务' : YUANGON_PKG_ROLE_LABELS[String(id)] || String(id || '未记录提出方')
const suggestionStates: Record<string, string> = { pending: '待审批', approved: '已批准', rejected: '已拒绝', dispatched: '已派发', done: '已完成' }
const route = useRoute()
type Row = Record<string, any>
const tab = ref<'consistency' | 'suggestions' | 'questions' | 'scorecard'>('consistency')
const loading = ref(false)
const acting = ref(false)
const needsCheck = ref(false)
const writeLocked = computed(() => loading.value || acting.value || needsCheck.value)
let writing: AbortController | undefined
const error = ref('')
const suggestions = ref<Row[]>([])
const questions = ref<Row[]>([])
const scorecard = ref<Row[]>([])
const runtime = ref<Row>({})
const selectedDuty = ref('')
const coverage = ref<Row>({})
const selectedIds = ref<Array<string | number>>([])
const answers = reactive<Record<string, string>>({})
const structuredAnswers = reactive<Record<string, string>>({})
const nowMs = ref(Date.now())
const retortMeta = ref({ open: 0, critical: 0 })
let tickTimer: ReturnType<typeof setInterval> | undefined

const retortStats = computed(() => ({
  open: Number(retortMeta.value.open || 0),
  critical: Number(retortMeta.value.critical || 0),
}))
const runtimeSummary = computed<Row>(() => asRecord(runtime.value.summary))
const employeeDuty = computed<Row>(() => asRecord(runtime.value.employee_duty))
const runtimeKnown = computed(() => typeof runtime.value.ok === 'boolean' && Array.isArray(runtime.value.jobs))
const ledgerKnown = computed(() => runtimeKnown.value && !runtimeSummary.value.error)
const employeeDutyDetails = computed<Row>(() => ledgerKnown.value ? asRecord(runtime.value.employee_duty_details) : {})
const countsKnown = computed(() => ledgerKnown.value && isCount(runtimeSummary.value.actionable_failing)
  && isCount(runtimeSummary.value.actionable_stale))
const cronKnown = computed(() => {
  const { observed_cron_count: observed, registered_cron_count: registered } = employeeDuty.value
  return ledgerKnown.value && isCount(observed) && isCount(registered) && observed <= registered
    && runtimeSummary.value.actionable_never_run === registered - observed
})
function hasProof(count: unknown, missing: unknown, requireList: boolean) {
  const planned = coverage.value.planned_count
  if (!isCount(planned) || !isCount(count) || count > planned) return false
  if (missing === undefined && !requireList) return true
  return Array.isArray(missing) && missing.length === planned - count
    && missing.every(id => typeof id === 'string' && id.trim()) && new Set(missing).size === missing.length
}
const coverageKnown = computed(() => hasProof(coverage.value.proven_count, coverage.value.unproven_employee_ids, true))
const productionKnown = computed(() => hasProof(coverage.value.production_proven_count, coverage.value.production_unproven_employee_ids, false))
const neverRunEmployeeIds = computed<string[]>(() => stringList(employeeDutyDetails.value.never_run_employee_ids))
const approvalRequiredEmployeeIds = computed<string[]>(() => stringList(employeeDutyDetails.value.approval_required_employee_ids))
const issueJobs = computed<Row[]>(() => {
  if (!ledgerKnown.value) return []
  const policyHeld = new Set(approvalRequiredEmployeeIds.value.map((id) => `employee_cron:${id}`))
  return asList(runtime.value.jobs, ['items', 'rows']).filter((row) => {
    const state = String(row.state || '')
    if (state !== 'failing' && state !== 'stale') return false
    if (row.diagnostic_scope === 'current') return true
    if (row.diagnostic_scope === 'historical' || row.diagnostic_scope === 'policy_held' || row.diagnostic_scope === 'retired') return false
    // Older runtimes expose aggregate counts and approval holds without per-job scopes.
    return runtimeSummary.value[`actionable_${state}`] !== 0 && !policyHeld.has(String(row.job_id || ''))
  })
})
const runtimeClass = computed(() => {
  if (!runtimeKnown.value) return 'unknown'
  if (!runtime.value.ok || runtime.value.status === 'degraded' || issueJobs.value.length ||
    runtimeSummary.value.actionable_failing > 0 || runtimeSummary.value.actionable_stale > 0) return 'degraded'
  return countsKnown.value ? 'healthy' : 'unknown'
})
const unprovenEmployeeIds = computed<string[]>(() => stringList(coverage.value.unproven_employee_ids))
const platformLlmLabel = computed(() => {
  const llm = asRecord(coverage.value.platform_llm)
  if (!Object.keys(llm).length) return '模型状态待核实'
  const provider = String(llm.provider || '').trim()
  const model = String(llm.model || '').trim()
  return provider && model ? `${provider}/${model}` : '模型未配置'
})

function isCount(value: unknown): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0
}

function numberValue(value: unknown) {
  return isCount(value) ? value : '待核实'
}

function formatPercent(value: unknown) {
  return typeof value === 'number' && value >= 0 && value <= 1 ? `${(value * 100).toFixed(1)}%` : '待核实'
}

function stringList(value: unknown): string[] {
  return Array.isArray(value) ? value.map((item) => String(item || '').trim()).filter(Boolean) : []
}
function formatRate(value: unknown) {
  if (value == null || value === '') return '—'
  const n = Number(value)
  if (Number.isNaN(n)) return String(value)
  return n <= 1 ? `${(n * 100).toFixed(1)}%` : `${n.toFixed(1)}%`
}

function isRetortQuestion(q: Row) {
  const employee = String(q.employee_id || '')
  const kind = String((q.context && q.context.kind) || q.source || '')
  return employee === 'retort-clarification' || kind.includes('retort_clarification') || String(q.id || '').startsWith('retort:')
}

function structuredQuestions(q: Row): Row[] {
  return Array.isArray(q.questions) ? q.questions.filter((item) => item && typeof item === 'object') : []
}

function answerKey(questionId: string | number, subId: unknown) {
  return `${String(questionId)}::${String(subId || '')}`
}
function secondsRemaining(q: Row): number | null {
  if (typeof q.seconds_remaining === 'number') {
    const asked = q.asked_at || q.created_at
    if (!asked || !q.expires_at) return Math.max(0, q.seconds_remaining)
  }
  const expires = String(q.expires_at || '').trim()
  if (!expires) return typeof q.seconds_remaining === 'number' ? Math.max(0, q.seconds_remaining) : null
  const end = new Date(expires).getTime()
  if (Number.isNaN(end)) return typeof q.seconds_remaining === 'number' ? Math.max(0, q.seconds_remaining) : null
  return Math.max(0, Math.floor((end - nowMs.value) / 1000))
}

function urgencyOf(q: Row): string {
  const explicit = String(q.urgency || '')
  if (explicit && explicit !== 'none') return explicit
  const secs = secondsRemaining(q)
  if (secs == null) return ''
  if (secs <= 0) return 'expired'
  if (secs <= 300) return 'critical'
  if (secs <= 900) return 'soon'
  return 'normal'
}

function urgencyClass(q: Row) {
  const u = urgencyOf(q)
  return u ? `urgency-${u}` : ''
}

function urgencyLabel(q: Row) {
  const map: Record<string, string> = {
    critical: '即将超时',
    soon: '临近截止',
    expired: '已过期',
    normal: '待答',
  }
  return map[urgencyOf(q)] || ''
}

function countdownText(q: Row) {
  const secs = secondsRemaining(q)
  if (secs == null) return ''
  if (secs <= 0) return '已到期'
  const h = Math.floor(secs / 3600)
  const m = Math.floor((secs % 3600) / 60)
  const s = secs % 60
  if (h > 0) return `剩余 ${h}h ${m}m`
  if (m > 0) return `剩余 ${m}m ${s}s`
  return `剩余 ${s}s`
}

function asList(payload: unknown, keys: string[] = ['items', 'suggestions', 'questions', 'rows', 'data']): Row[] {
  if (Array.isArray(payload)) return payload
  if (!payload || typeof payload !== 'object') return []
  const obj = payload as Record<string, unknown>
  for (const key of keys) {
    const val = obj[key]
    if (Array.isArray(val)) return val as Row[]
    if (val && typeof val === 'object') {
      const nested = asList(val, ['items', 'rows'])
      if (nested.length) return nested
    }
  }
  return []
}

function asRecord(payload: unknown): Row {
  if (!payload || typeof payload !== 'object' || Array.isArray(payload)) return {}
  const row = payload as Row
  if (row.data && typeof row.data === 'object' && !Array.isArray(row.data)) {
    return row.data as Row
  }
  return row
}
const sectionState = reactive<Record<string, string>>({})
const reads = reactive(new Map<string, AbortController>())

const localProof = ref<{ verified: string[]; unverified: string[]; partial: boolean } | null>(null)
const localReadFailed = ref(false)
const rehearsing = ref('')
const notice = ref('')

async function rehearse(id: string) {
  if (rehearsing.value || !localProof.value?.unverified.includes(id)) return
  rehearsing.value = id
  notice.value = ''
  try {
    const receipt = await xcmaxEmployeeAutonomyApi.rehearse(id)
    if (rehearsing.value === id) notice.value = receipt?.success === true
      ? '请在任务中心查看原演练，完成后重新核验。演练仅验证只读能力。' : '未取得受理回执，请核对原任务。'
  } catch (error) {
    if (rehearsing.value === id) notice.value = error instanceof Error ? error.message : '请核对原任务。'
  } finally {
    if (rehearsing.value === id) rehearsing.value = ''
  }
}
const checkingLocal = computed(() => reads.has('本机派工'))

function resetLocal() {
  rehearsing.value = ''
  notice.value = ''
  reads.get('本机派工')?.abort()
  reads.delete('本机派工')
  localProof.value = null
  localReadFailed.value = false
}

function validRoster(ids: unknown): ids is string[] {
  return Array.isArray(ids) && ids.every(id => typeof id === 'string' && ALL_PLANNED_YUANGON_PKG_IDS.has(id))
    && new Set(ids).size === ids.length
}

async function checkLocal() {
  if (disposed || tab.value !== 'consistency' || checkingLocal.value) return
  resetLocal()
  const controller = new AbortController()
  reads.set('本机派工', controller)
  try {
    const data = await readWithDeadline(xcmaxEmployeeAutonomyApi.localExecutionCoverage, 12_000, '读取超时', controller)
    if (reads.get('本机派工') !== controller) return
    const { planned_employee_ids: planned, verified_employee_ids: verified, unverified_employee_ids: unverified, partial } = data
    if (data.success !== true || data.source !== 'management_sql' || data.window_hours !== 24
      || typeof partial !== 'boolean' || !validRoster(planned) || !planned.length
      || planned.length !== ALL_PLANNED_YUANGON_PKG_IDS.size
      || !validRoster(verified) || !validRoster(unverified)
      || verified.length + unverified.length !== planned.length
      || new Set([...verified, ...unverified]).size !== planned.length) {
      localReadFailed.value = true
      return
    }
    localProof.value = { verified, unverified, partial }
  } catch {
    if (reads.get('本机派工') === controller) localReadFailed.value = true
  } finally {
    if (reads.get('本机派工') === controller) reads.delete('本机派工')
  }
}

watch([getAuthSessionEpoch, () => productReadScopeKey(''), () => route.fullPath, tab], resetLocal, { flush: 'sync' })
onDeactivated(resetLocal)

function metricPlaceholder(label: string) {
  return reads.has(label) ? '读取中…' : '待核实'
}
let generation = 0
let disposed = false
function retireReads() {
  resetLocal()
  generation++
  for (const controller of reads.values()) controller.abort()
  reads.clear()
}

async function refresh() {
  if (disposed) return
  writing?.abort()
  writing = undefined
  acting.value = false
  retireReads()
  const request = generation
  loading.value = true
  error.value = ''
  runtime.value = {}
  selectedDuty.value = ''
  coverage.value = {}
  suggestions.value = []
  selectedIds.value = []
  questions.value = []
  retortMeta.value = { open: 0, critical: 0 }
  scorecard.value = []
  const failures: string[] = []

  // The overview only needs the scheduler and coverage. Each other tab owns
  // one read, which is cancelled on navigation just like a page-level read.
  async function loadSection(
    label: string,
    read: (signal: AbortSignal) => Promise<Row>,
    publish: (data: Row) => void,
  ) {
    const controller = new AbortController()
    reads.set(label, controller)
    sectionState[label] = '正在读取' + label + '…'
    try {
      const data = await readWithDeadline(read, 12_000, '读取超时', controller)
      if (generation !== request) return
      if (!data || typeof data !== 'object' || data.success === false) throw new Error('未取得有效数据')
      publish(data)
      sectionState[label] = ''
    } catch (reason) {
      if (generation !== request) return
      sectionState[label] = label + '暂时无法确认，请刷新重试'
      failures.push(label + '：' + errorText(reason))
      error.value = '部分数据刷新失败：' + failures.join('；')
    } finally {
      if (reads.get(label) === controller) reads.delete(label)
    }
  }
  const api = xcmaxEmployeeAutonomyApi
  if (tab.value === 'consistency') {
    await Promise.all([
      loadSection('运行态', signal => api.runtime(signal), data => {
        const row = asRecord(data)
        if (typeof row.ok !== 'boolean' || !Array.isArray(row.jobs)) throw new Error('未取得调度运行明细')
        runtime.value = row
      }),
      loadSection('履职覆盖', signal => api.executionCoverage({ window_hours: 24, production_window_hours: 720 }, signal), data => {
        const row = asRecord(data)
        if (!isCount(row.planned_count) || (!Array.isArray(row.unproven_employee_ids) && !isCount(row.production_proven_count))) throw new Error('未取得员工履职统计')
        coverage.value = row
      }),
    ])
  } else if (tab.value === 'suggestions') {
    await loadSection('建议', signal => api.listSuggestions({ limit: 50 }, signal), data => { suggestions.value = asList(data) })
  } else if (tab.value === 'questions') {
    await loadSection('问答', signal => api.listQuestions({ include_history: false }, signal), data => {
      const payload = asRecord(data)
      questions.value = asList(payload)
      retortMeta.value = {
        open: Number(payload.retort_open_count || 0),
        critical: Number(payload.retort_critical_count || 0),
      }
    })
  } else {
    await loadSection('成绩单', signal => api.scorecard({ days: 7, top_n: 50 }, signal), data => { scorecard.value = asList(data) })
  }
  if (request === generation) {
    needsCheck.value = failures.length > 0
    nowMs.value = Date.now()
    loading.value = false
  }
}

function errorText(error: unknown) {
  return error instanceof Error ? error.message : String(error)
}
async function submitAction(
  send: (signal: AbortSignal) => Promise<Row>,
  confirm: (receipt: Row) => string,
) {
  if (writeLocked.value || disposed) return
  const controller = new AbortController()
  writing = controller
  acting.value = true
  error.value = ''
  try {
    const receipt = await readWithDeadline(send, 30_000, '提交超时', controller)
    if (writing !== controller || disposed) return
    const message = confirm(receipt)
    if (message) {
      needsCheck.value = true
      error.value = message + '，请刷新原列表核对。'
      return
    }
    void refresh()
  } catch {
    if (writing === controller && !disposed) {
      needsCheck.value = true
      error.value = '操作结果未确认，请刷新原列表核对。'
    }
  } finally {
    if (writing === controller) {
      writing = undefined
      acting.value = false
    }
  }
}

function suggestionReceipt(receipt: Row, id: string | number) {
  if (String(receipt?.suggestion_id) !== String(id)) return '建议回执未确认'
  if (receipt.status === 'awaiting_host') return '已转交宿主，执行结果待核实'
  return receipt.ok === true ? '' : '建议回执未确认'
}

function approveOne(id: string | number) {
  return submitAction(signal => xcmaxEmployeeAutonomyApi.approveSuggestion(id, signal),
    receipt => suggestionReceipt(receipt, id))
}

async function rejectOne(id: string | number) {
  if (writeLocked.value) return
  const request = generation
  const reason = await appPrompt('拒绝原因（可选）', '')
  if (reason === null || request !== generation) return
  return submitAction(signal => xcmaxEmployeeAutonomyApi.rejectSuggestion(id, reason || undefined, signal),
    receipt => suggestionReceipt(receipt, id))
}

function batchApprove() {
  const ids = [...selectedIds.value]
  if (!ids.length) return
  return submitAction(signal => xcmaxEmployeeAutonomyApi.batchReview({
    ids, action: 'approve', dispatch_now: true,
  }, signal), receipt => {
    const { total, success, pending_count: pending, failed } = receipt || {}
    if (receipt?.ok !== true || receipt.action !== 'approve' || total !== ids.length ||
      ![success, pending, failed].every(isCount) || success + pending + failed !== total) return '批量审批回执未确认'
    return failed || pending ? `批量审批成功 ${success}，等待宿主 ${pending}，失败 ${failed}` : ''
  })
}

async function answerOne(qOrId: Row | string | number) {
  const q = typeof qOrId === 'object' && qOrId ? qOrId : { id: qOrId }
  const id = q.id as string | number
  const freeform = String(answers[String(id)] || '').trim()
  const subs = structuredQuestions(q)
  const perQuestion: Record<string, string> = {}
  for (const sub of subs) {
    const sid = String(sub.id || '')
    if (!sid) continue
    const text = String(structuredAnswers[answerKey(id, sid)] || '').trim()
    if (text) perQuestion[sid] = text
  }
  const blockingIds = subs
    .filter((sub) => sub.blocking !== false)
    .map((sub) => String(sub.id || ''))
    .filter(Boolean)
  const missing = blockingIds.filter((sid) => !perQuestion[sid])
  if (!freeform && missing.length) {
    await appAlert(`请先回答全部必答题（还差 ${missing.length} 题），或填写统一答复`)
    return
  }
  if (!freeform && !Object.keys(perQuestion).length) {
    await appAlert('请输入答复')
    return
  }
  return submitAction(signal => xcmaxEmployeeAutonomyApi.answerQuestion(
    id, freeform, Object.keys(perQuestion).length ? perQuestion : undefined, signal,
  ), receipt => {
    if (receipt?.ok !== true || receipt.status !== 'answered' || String(receipt.question_id) !== String(id)) {
      return '答复结果未确认'
    }
    answers[String(id)] = ''
    for (const key of Object.keys(structuredAnswers)) {
      if (key.startsWith(`${String(id)}::`)) structuredAnswers[key] = ''
    }
    return ''
  })
}

function applyTabFromRoute() {
  const requested = String(route.query.tab || '')
  if (requested === 'consistency' || requested === 'questions' || requested === 'scorecard' || requested === 'suggestions') {
    tab.value = requested
  }
}

watch(() => route.query.tab, applyTabFromRoute, { immediate: true })
watch(tab, () => { void refresh() })

onMounted(() => {
  void refresh()
  tickTimer = setInterval(() => {
    nowMs.value = Date.now()
  }, 1000)
})

onUnmounted(() => {
  disposed = true
  writing?.abort()
  retireReads()
  if (tickTimer) clearInterval(tickTimer)
})
</script>
<style scoped src="../styles/EmployeeAutonomyView.css"></style>
