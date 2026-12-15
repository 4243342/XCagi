<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { ElDialog } from 'element-plus/es/components/dialog/index'
import { ElForm, ElFormItem } from 'element-plus/es/components/form/index'
import { ElInputNumber } from 'element-plus/es/components/input-number/index'
import { ElTimeline, ElTimelineItem } from 'element-plus/es/components/timeline/index'
import './xiaocLife.css'
import { xiaocStateLabel, type XiaoCLifePolicy, type XiaoCPortfolioLimits } from '../../application/xiaocLifeApi'
import { useXiaoCLife } from '../../composables/useXiaoCLife'
import XiaoCLifeTaskBudget from './XiaoCLifeTaskBudget.vue'
import XiaoCLifeProposal from './XiaoCLifeProposal.vue'

const props = defineProps<{ owner: number }>()
const life = useXiaoCLife(() => props.owner)
const editing = ref(false)
const draft = ref<XiaoCLifePolicy | null>(null)
const expiresAt = ref('')
const expectedRevision = ref(0)
const formError = ref('')
const notice = ref('')
const taskBudgetPolicy = ref<XiaoCLifePolicy | null>(null)
const taskBudgetRevision = ref(0)
const reviewing = ref('')
const needsDailyLimit = ref(false)

watch(() => props.owner, () => {
  editing.value = false
  draft.value = null
  taskBudgetPolicy.value = null
  notice.value = ''
  formError.value = ''
  expiresAt.value = ''
}, { flush: 'sync' })

function validLimit(value: number) {
  return Number.isInteger(value) && value >= 0 && value <= 1_000_000
}

function tokenLabel(policy: XiaoCLifePolicy) {
  if (!validLimit(policy.daily_token_limit)) return '额度待核对'
  return policy.daily_token_unlimited === true ? '不限额' : `${policy.daily_token_limit} 上限`
}

function expiryLabel(policy: XiaoCLifePolicy) {
  if (policy.authorization_indefinite === true && !policy.authorization_expires_at) return '长期有效（可随时撤销）'
  if (!policy.authorization_expires_at) return '未授权后台模型消费'
  return Number.isFinite(Date.parse(policy.authorization_expires_at)) ? formatTime(policy.authorization_expires_at) : '期限待核对'
}

const canPromote = computed(
  () =>
    !!life.state?.policy.portfolio_limits &&
    !!life.state.policy.employee_id &&
    life.state.owner_user_id === props.owner &&
    Date.parse(life.state.policy.portfolio_limits.expires_at) > Date.now(),
)
const assessment = computed(() => {
  const value = life.state?.self_model
  return typeof value?.title === 'string' && typeof value.description === 'string'
    ? { title: value.title, description: value.description }
    : null
})
const dateTime = new Intl.DateTimeFormat('zh-CN', { dateStyle: 'short', timeStyle: 'short' })

function formatTime(value: string | null | undefined) {
  const time = value ? Date.parse(value) : NaN
  return Number.isFinite(time) ? dateTime.format(time) : '尚未安排'
}

function toLocalInput(value: string | null) {
  const date = value ? new Date(value) : null
  if (!date || !Number.isFinite(date.getTime())) return ''
  return new Date(date.getTime() - date.getTimezoneOffset() * 60_000).toISOString().slice(0, 16)
}

const planningEnabled = computed(() => draft.value?.management_planning_unlimited === true)
const revokingPlanning = computed(() => life.state?.policy.management_planning_unlimited === true && !planningEnabled.value)
const planningOwner = computed(() => life.state?.scope === 'enterprise' && Number.isSafeInteger(props.owner) && props.owner > 0 &&
  life.state.owner_user_id === props.owner && life.state.revision === expectedRevision.value)
const planningCurrent = computed(() => {
  const current = life.state
  return !!current && !life.error && current.level === 4 && current.policy.management_planning_unlimited === true &&
    current.policy.daily_token_unlimited === true && current.policy.authorization_indefinite === false &&
    Date.parse(current.policy.authorization_expires_at ?? '') > Date.now()
})

function selectedExpiry() {
  const original = life.state?.policy.authorization_expires_at ?? null
  if (!expiresAt.value || draft.value?.authorization_indefinite) return null
  // The native input only displays minutes. Preserve the complete server timestamp.
  if (toLocalInput(original) === expiresAt.value) return original
  const parsed = new Date(expiresAt.value)
  return Number.isFinite(parsed.getTime()) ? parsed.toISOString() : null
}

function planningBlocker() {
  const current = life.state
  if (!current || !planningOwner.value || current.level !== 4) return '仅原授权管理员可在 L4 模式下开启。'
  if (current.paused || current.stopped || current.activity || current.unknown_usage) return '请先核对运行状态和未结用量。'
  if (draft.value?.daily_token_unlimited !== true || (draft.value.authorization_indefinite ?? false) !== false) return '请先选择每日 token 不限额，关闭长期有效并填写到期时间。'
  if (draft.value.daily_cycle_limit !== current.policy.daily_cycle_limit) return '请保留原每日轮次上限，关闭不限额后将恢复此上限。'
  const now = Date.now()
  const original = Date.parse(current.policy.authorization_expires_at ?? '')
  const expiry = Date.parse(selectedExpiry() ?? '')
  if (!(expiry > now)) return '请填写未来的授权到期时间。'
  if (original > now && expiry !== original) return '开启时须保留原授权到期时间。'
  if (!(original > now) && expiry > now + 86_400_000) return '没有有效期限时，请明确选择未来 24 小时内的到期时间。'
  return ''
}

function editPolicy() {
  if (!life.state) return
  draft.value = { ...life.state.policy }
  needsDailyLimit.value = !validLimit(draft.value.daily_token_limit)
  if (needsDailyLimit.value) draft.value.daily_token_limit = 0
  expiresAt.value = toLocalInput(life.state.policy.authorization_expires_at)
  expectedRevision.value = life.state.revision
  formError.value = ''
  notice.value = ''
  editing.value = true
}

const limitFields = [
  { key: 'daily_token_limit', label: '每日模型 token 上限', min: 0, max: 1_000_000, step: 1000 },
  { key: 'daily_cycle_limit', label: '每日自主轮次上限', min: 1, max: 96, step: 1 },
  { key: 'exploration_percent', label: '自主探索预算占比（%）', ariaLabel: '自主探索预算占比', min: 0, max: 50, step: 1 },
  { key: 'wake_interval_seconds', label: '唤醒间隔（秒）', ariaLabel: '唤醒间隔秒数', min: 60, max: 86400, step: 60 },
] as const

function setPolicyNumber({ key, min }: typeof limitFields[number], value: number | undefined) {
  if (!draft.value) return
  if (key === 'daily_token_limit') needsDailyLimit.value = value === undefined || !validLimit(value)
  draft.value[key] = value ?? min
}

const canReview = computed(() => {
  const s = life.state
  if (!s || s.owner_user_id !== props.owner || life.error || life.saving) return false
  if (s.reviewed_planning_hold) return true
  const remaining = Date.parse(s.policy.authorization_expires_at ?? '') - Date.now()
  return !!s.planning_hold_sha256 && s.level === 4 && !s.activity && !s.unknown_usage && !s.paused && !s.stopped &&
    !s.policy.management_planning_unlimited && s.policy.daily_token_unlimited && remaining > 0 && remaining <= 86_400_000
})

async function reviewRoute() {
  const s = life.state
  if (!s || !canReview.value) return
  const review = s.reviewed_planning_hold ? '' : s.planning_hold_sha256
  if (review === undefined || review === null) return
  notice.value = ''
  if (await life.save({ review_planning_hold: review }, s.revision)) {
    notice.value = review ? '已确认新周期的替代线路，原轮次上限和到期时间不变。' : '已撤销替代线路授权。'
  }
}

async function savePolicy() {
  if (!draft.value) return
  formError.value = ''
  if (revokingPlanning.value) {
    if (!planningOwner.value) {
      formError.value = '请由原授权管理员核对最新授权后关闭。'
      return
    }
    if (await life.save({ policy: { management_planning_unlimited: false } }, expectedRevision.value)) {
      editing.value = false
      notice.value = '已关闭管理端规划不限额，恢复原每日轮次上限。'
    }
    return
  }
  if (planningEnabled.value) {
    formError.value = planningBlocker()
    if (formError.value) return
  }
  if (needsDailyLimit.value && draft.value.daily_token_unlimited !== true) {
    formError.value = '原每日额度无效，请重新填写上限或明确选择不限额。'
    return
  }
  const indefinite = draft.value.authorization_indefinite === true
  const expiryValue = selectedExpiry()
  const expiry = Date.parse(expiryValue ?? '')
  if (!indefinite && expiresAt.value && (!Number.isFinite(expiry) || expiry <= Date.now() || expiry > Date.now() + 31 * 86_400_000)) {
    formError.value = '授权到期时间须在未来 31 天内。'
    return
  }
  if (!indefinite && (draft.value.daily_token_unlimited || draft.value.daily_token_limit > 0) && !Number.isFinite(expiry)) {
    formError.value = '开启后台模型预算时，请填写授权到期时间。'
    return
  }
  const saved = await life.save(
    {
      policy: {
        ...draft.value,
        ...(planningEnabled.value ? { authorization_indefinite: false } : {}),
        daily_token_limit: draft.value.daily_token_unlimited === true ? 0 : draft.value.daily_token_limit,
        authorization_expires_at: expiryValue,
      },
    },
    expectedRevision.value,
  )
  if (saved) {
    editing.value = false
    notice.value = '企业预算设置已保存；实际运行以状态与执行回执为准。'
  }
}

function domainLabel(domain: string) {
  return (
    (
      {
        enterprise: '企业任务',
        business: '企业任务',
        exploration: '自主探索',
        reflection: '自身改进',
        self_improvement: '自身改进',
      } as Record<string, string>
    )[domain] ?? '目标'
  )
}

function eventKind(kind: string) {
  return (
    (
      {
        enterprise: '企业研判',
        cognition: '自主思考',
        exploration: '自主探索',
        reflection: '自身复盘',
        policy: '设置变更',
        execution: '任务执行',
        reconciliation: '用量核对',
      } as Record<string, string>
    )[kind] ?? kind
  )
}

function editTaskBudget() {
  if (!life.state) return
  taskBudgetPolicy.value = { ...life.state.policy }
  taskBudgetRevision.value = life.state.revision
}

async function saveTaskBudget(value: { employee_id: string; portfolio_limits: XiaoCPortfolioLimits; task_input: Record<string, unknown> }) {
  if (!taskBudgetPolicy.value) return
  if (await life.save({ policy: { ...taskBudgetPolicy.value, ...value } }, taskBudgetRevision.value)) {
    taskBudgetPolicy.value = null
    notice.value = '企业任务模板已保存；每个新提案仍需分别审核批准。'
  }
}

async function promote(goalId: string) {
  if (!canPromote.value) return
  notice.value = ''
  if (await life.promote(goalId)) notice.value = '已转成待审核企业提案，尚未批准或执行。'
}
</script>

<template>
  <section
    class="life-activity"
    v-bind="{ 'data-xiaoc-control-plane': '' }"
    aria-label="小 C 自主状态"
    :aria-busy="life.loading || life.saving"
  >
    <p class="xiaoc-muted">企业只有一个小 C。自主模式调节行动范围；记忆与经历持续保留。</p>
    <div class="xiaoc-toolbar">
      <button type="button" :disabled="life.loading || life.saving" @click="life.refresh()">刷新状态</button>
      <button type="button" :disabled="!life.state || life.saving" @click="editPolicy">设置预算</button>
      <button type="button" :disabled="!life.state || life.saving" @click="editTaskBudget">企业任务模板</button>
      <button v-if="life.state?.stopped" type="button" :disabled="life.saving || !!life.error" @click="life.save({ stopped: false, paused: false })">启动自主活动</button>
      <template v-else-if="life.state">
        <button type="button" :disabled="life.saving || !!life.error" @click="life.save({ paused: !life.state.paused })">{{ life.state.paused ? '恢复自主活动' : '暂停自主活动' }}</button>
        <button type="button" :disabled="life.saving || !!life.error" @click="life.save({ stopped: true })">停止自主活动</button>
      </template>
    </div>
    <p v-if="life.error" class="xiaoc-error" role="alert">{{ life.error }}</p>
    <p v-if="notice" role="status">{{ notice }}</p>
    <template v-if="life.state">
      <dl class="life-facts">
        <dt>当前状态</dt>
        <dd>{{ life.error ? '待同步' : life.state.stopped ? '自主活动已停止' : life.state.paused ? '自主活动已暂停' : life.state.activity?.summary || xiaocStateLabel(life.state.status) }}</dd>
        <template v-if="life.state.state_version !== undefined">
          <dt>状态版本</dt><dd :title="life.state.identity_id">{{ life.state.state_version }} · 授权版本 {{ life.state.revision }}</dd>
        </template>
        <template v-if="life.state.activity?.phase">
          <dt>活动阶段</dt><dd>{{ life.state.activity.phase }}</dd>
        </template>
        <template v-if="life.state.activity?.checkpoint_phase">
          <dt>活动回执</dt><dd>{{ life.state.activity.checkpoint_phase === 'reflect' ? '已保存复盘回执' : '已保存执行回执' }}</dd>
        </template>
        <dt>当前使命</dt>
        <dd>{{ life.state.mission || '尚未设置' }}</dd>
        <dt>下一次唤醒</dt>
        <dd>{{ formatTime(life.state.next_wake_at) }}</dd>
        <dt>今日 tokens</dt>
        <dd>
          {{ life.state.budget.used_tokens }} 已用 · {{ life.state.budget.reserved_tokens }} 预留 /
          {{ tokenLabel(life.state.policy) }}（北京时间）
        </dd>
        <dt>今日自主轮次</dt>
        <dd>{{ life.state.budget.cycles }} / {{ planningCurrent ? '不限额' : life.state.policy.daily_cycle_limit }}</dd>
        <template v-if="life.state.isolated_planning_hold">
          <dt>历史拒绝请求</dt>
          <dd>{{ life.state.isolated_planning_hold.reserved_tokens }} tokens 单独预留待核对，未结算</dd>
          <dt>新周期替代线路</dt>
          <dd>
            {{ life.state.isolated_planning_hold.replacement }} · 仅限新周期，原请求不重发。
            <template v-if="!life.state.policy.management_planning_unlimited">
              <p>每天最多 {{ life.state.policy.daily_cycle_limit }} 轮，每 {{ life.state.policy.wake_interval_seconds }} 秒唤醒。需 L4、每日 token 不限额且授权在 24 小时内到期。使用平台额度可能产生费用，修改预算需重新确认。</p>
              <button v-if="life.state.planning_hold_sha256 || life.state.reviewed_planning_hold" type="button" :disabled="!canReview" @click="reviewRoute">
                {{ life.state.reviewed_planning_hold ? '撤销替代线路授权' : '按现有每日轮次上限授权此线路' }}
              </button>
            </template>
          </dd>
        </template>
        <dt>管理端规划</dt>
        <dd>{{ planningCurrent ? '不限额，可能产生费用' : life.state.policy.management_planning_unlimited === true ? '请核对授权与有效期' : '按原预算核验' }}</dd>
        <dt>自主探索</dt>
        <dd>{{ life.state.budget.exploration_tokens }} tokens · 预算占比 {{ life.state.policy.exploration_percent }}%</dd>
        <dt>授权到期</dt>
        <dd>
          {{ expiryLabel(life.state.policy) }}
        </dd>
      </dl>
      <ul v-if="life.state.blockers.length" class="life-blockers" aria-label="运行等待原因">
        <li v-for="blocker in life.state.blockers" :key="blocker">{{ blocker }}</li>
      </ul>

      <ElDialog
        v-model="editing"
        title="小 C 自主思考预算"
        width="min(520px, calc(100vw - 24px))"
        :z-index="12120"
        append-to-body
        :close-on-click-modal="false"
        :close-on-press-escape="!life.saving"
        :show-close="!life.saving"
      >
        <div v-if="draft" v-bind="{ 'data-xiaoc-control-plane': '' }" @submit.prevent="savePolicy">
          <ElForm class="life-policy" label-position="top">
            <p>
              由当前管理员授权使用平台额度，思考和探索共用每日总额度；不扣管理员个人钱包。可设置每日 token 上限或明确授权不限额；提高等级不会自动开通预算。未授权不限额时，0 表示停止新增模型消费。
            </p>
            <label>
              <input v-model="draft.daily_token_unlimited" type="checkbox" :disabled="life.saving || planningEnabled || revokingPlanning" aria-label="每日 token 不限额" />
              每日 token 不限额
            </label>
            <ElFormItem v-for="field in limitFields" :key="field.key" :label="field.label">
              <ElInputNumber
                :model-value="field.key === 'daily_token_limit' && needsDailyLimit ? undefined : draft[field.key]"
                @update:model-value="setPolicyNumber(field, $event)"
                :min="field.min" :max="field.max" :step="field.step" :precision="0"
                :disabled="life.saving || revokingPlanning || (field.key === 'daily_token_limit' && draft.daily_token_unlimited) || (field.key === 'daily_cycle_limit' && planningEnabled)"
                v-bind="{ ariaLabel: 'ariaLabel' in field ? field.ariaLabel : field.label }"
              />
            </ElFormItem>
            <ElFormItem label="L6 自身改进验收方案">
              <input
                v-model="draft.retort_template_id"
                type="text"
                maxlength="100"
                aria-label="自身改进验收方案编号"
                :disabled="life.saving || revokingPlanning"
                placeholder="已配置的改进验收方案编号"
              />
              <p class="xiaoc-muted">有来源的反思将进入这个方案的原审核流程；工程执行继续使用已批准的公司预算。</p>
            </ElFormItem>
            <label>
              <input v-model="draft.authorization_indefinite" type="checkbox" :disabled="life.saving || planningEnabled || revokingPlanning" aria-label="授权长期有效" />
              授权长期有效（可随时撤销）
            </label>
            <ElFormItem label="授权到期时间（本地时间，最多 31 天）">
              <input v-model="expiresAt" type="datetime-local" aria-label="授权到期时间" :disabled="life.saving || draft.authorization_indefinite || planningEnabled || revokingPlanning" />
            </ElFormItem>
            <div class="planning-grant">
              <label>
                <input
                  v-model="draft.management_planning_unlimited"
                  type="checkbox"
                  aria-label="管理端规划不限额"
                  aria-describedby="planning-cost"
                  :disabled="life.saving || !planningOwner || (!planningEnabled && !!planningBlocker())"
                />
                管理端规划不限额
              </label>
              <p id="planning-cost">授权期内不限制每日自主轮次和管理端规划总额，持续调用模型可能产生费用。单次模型限制、公司预算和业务审批仍然有效。</p>
              <p v-if="revokingPlanning">本次只撤销规划不限额，其他设置保持不变。</p>
              <p v-else-if="planningBlocker()">{{ planningBlocker() }}</p>
              <p v-else>关闭后恢复每日 {{ draft.daily_cycle_limit }} 轮上限，原授权期限不会延长。</p>
            </div>
            <p v-if="formError || life.error" class="xiaoc-error" role="alert">{{ formError || life.error }}</p>
            <div class="xiaoc-toolbar">
              <button type="submit" :disabled="life.saving">保存预算授权</button>
              <button type="button" :disabled="life.saving" @click="editing = false">取消</button>
            </div>
          </ElForm>
        </div>
      </ElDialog>

      <XiaoCLifeTaskBudget
        v-if="taskBudgetPolicy"
        :policy="taskBudgetPolicy"
        :busy="life.saving"
        :error="life.error"
        @close="taskBudgetPolicy = null"
        @save="saveTaskBudget"
      />
      <XiaoCLifeProposal v-if="reviewing" :decision-id="reviewing" @close="reviewing = ''" @changed="life.refresh()" />

      <h3>企业任务与自主探索</h3>
      <ul v-if="life.state.goals.length" class="life-goals">
        <li v-for="goal in life.state.goals" :key="goal.id">
          <span class="xiaoc-muted">{{ domainLabel(goal.domain) }} · {{ xiaocStateLabel(goal.status) }}</span>
          <p>{{ goal.title }}</p>
          <p v-if="goal.description" class="xiaoc-muted">{{ goal.description }}</p>
          <p v-if="goal.retort_request_id" class="xiaoc-muted">
            原改进任务：{{ goal.retort_request_id }} · 可在改进闭环中审核与查看发布回执。
          </p>
          <div class="xiaoc-toolbar">
            <button v-if="goal.decision_id" type="button" @click="reviewing = String(goal.decision_id)">
              查看企业提案 {{ goal.decision_id }}
            </button>
            <button v-else-if="!goal.retort_request_id" type="button" :disabled="!canPromote || life.saving" @click="promote(goal.id)">
              转为企业提案
            </button>
          </div>
          <small v-if="!goal.decision_id && !goal.retort_request_id && !canPromote" class="xiaoc-muted"
            >由预算授权管理员设置有效的企业任务模板后，可转为提案。</small
          >
          <details v-if="goal.evidence_refs?.length">
            <summary>依据</summary>
            <ul>
              <li v-for="evidence in goal.evidence_refs" :key="evidence">{{ evidence }}</li>
            </ul>
          </details>
        </li>
      </ul>
      <p v-else class="xiaoc-muted">还没有记录目标。</p>

      <h3>正在关注</h3>
      <ul v-if="life.state.interests.length" class="life-interests">
        <li v-for="interest in life.state.interests" :key="interest.topic">{{ interest.topic }}</li>
      </ul>
      <p v-else class="xiaoc-muted">兴趣会随真实经历逐步积累。</p>

      <template v-if="assessment"
        ><h3>自我评估 · 待核验</h3>
        <strong>{{ assessment.title }}</strong>
        <p>{{ assessment.description }}</p></template
      >

      <h3>经历与执行回执</h3>
      <ElTimeline v-if="life.state.events.length">
        <ElTimelineItem v-for="event in life.state.events" :key="event.id" :timestamp="formatTime(event.created_at)" placement="top">
          <p>{{ event.summary }}</p>
          <small
            >{{ eventKind(event.kind) }} · {{ xiaocStateLabel(event.status) }}<template v-if="event.model"> · {{ event.model }}</template
            ><template v-if="event.actual_tokens != null"> · {{ event.actual_tokens }} tokens</template></small
          >
          <details v-if="event.evidence_refs?.length">
            <summary>执行依据</summary>
            <ul>
              <li v-for="evidence in event.evidence_refs" :key="evidence">{{ evidence }}</li>
            </ul>
          </details>
        </ElTimelineItem>
      </ElTimeline>
      <p v-else class="xiaoc-muted">还没有自主活动回执。</p>
      <p class="xiaoc-muted life-footnote">L1–L6 是运行模式。已提出、已排队和已验证分别按真实回执显示。</p>
    </template>
    <p v-else-if="!life.loading && !life.error" class="xiaoc-muted">尚未读取企业小 C 状态。</p>
  </section>
</template>

<style scoped>
.life-activity {
  --el-text-color-regular: inherit;
  --el-text-color-primary: inherit;
  --el-text-color-secondary: var(--xiaoc-muted);
}
.life-facts {
  display: grid;
  grid-template-columns: auto minmax(0, 1fr);
  gap: 7px 12px;
}
.life-facts dt {
  color: var(--xiaoc-muted);
}
.life-facts dd {
  margin: 0;
}
.life-blockers {
  color: var(--xiaoc-alert);
  padding-left: 18px;
}
.life-policy {
  --xiaoc-border: #cdd6e2;
  --xiaoc-bg: #f2f6fc;
  --xiaoc-alert: #8a311d;
  color: #18283d;
  padding: 10px;
  max-height: 70vh;
  overflow: auto;
}
.life-policy button {
  border: 1px solid #c5d1e3;
  border-radius: 6px;
  background: #f5f8fc;
  color: #184994;
  padding: 6px 10px;
  font: inherit;
  cursor: pointer;
}
.life-policy .xiaoc-toolbar {
  display: flex;
  gap: 8px;
}
.life-policy .xiaoc-error {
  color: var(--xiaoc-alert);
}
.planning-grant {
  border-inline-start: 3px solid var(--xiaoc-alert);
  padding: 8px 12px;
  margin: 10px 0 16px;
  background: #fff6ec;
}
.planning-grant p {
  margin: 6px 0 0;
  line-height: 1.5;
}
.planning-grant label {
  font-weight: 600;
}
.life-policy input[type='datetime-local'] {
  min-width: 0;
  max-width: 100%;
  padding: 6px;
  color: inherit;
  background: var(--xiaoc-bg);
  border: 1px solid var(--xiaoc-border);
  border-radius: 6px;
  font: inherit;
}
.life-policy :deep(.el-form-item__label) {
  color: inherit;
}
.life-goals {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  gap: 8px;
}
.life-goals > li {
  border: 1px solid var(--xiaoc-border);
  border-radius: 8px;
  padding: 9px;
}
.life-goals p,
.life-activity :deep(.el-timeline-item__content p) {
  margin: 5px 0;
  white-space: pre-wrap;
}
.life-activity h3 {
  margin: 18px 0 10px;
  font-size: 0.9rem;
}
.life-activity :deep(.el-timeline) {
  padding-left: 3px;
}
.life-activity :deep(.el-timeline-item__content) {
  color: inherit;
}
.life-activity summary {
  cursor: pointer;
  color: var(--xiaoc-muted);
  margin-top: 6px;
}
.life-activity details li {
  overflow-wrap: anywhere;
}
.life-interests {
  display: flex;
  flex-wrap: wrap;
  list-style: none;
  padding: 0;
  gap: 6px;
}
.life-interests li {
  padding: 4px 8px;
  border: 1px solid var(--xiaoc-border);
  border-radius: 12px;
}
.life-footnote {
  margin-top: 18px;
  font-size: 0.75rem;
}
</style>
