<template>
  <details class="enterprise-handoff" @toggle="onToggle">
    <summary>企业方案</summary>
    <p v-if="message" role="status">{{ message }}</p>
    <button v-if="failed" type="button" @click="readPlans">重新读取</button>
    <article v-for="plan in plans" :key="plan.work_order_no">
      <strong>{{ plan.work_order_no }}</strong>
      <p>{{ plan.summary }}</p>
      <p>交付范围 · {{ plan.delivery_scope }}</p>
      <p v-if="plan.acceptance_criteria">验收条件 · {{ plan.acceptance_criteria }}</p>
      <p v-if="plan.pricing_status === 'verified_quote' && plan.pricing_summary">原工单已确认报价 · {{ plan.pricing_summary }}</p>
      <p v-else>报价待确认</p>
      <template v-if="plan.manifest">
        <EnterpriseSolutionManifest :manifest="plan.manifest" :receipt="pending.has(planKey(plan)) ? undefined : states[plan.work_order_no]?.receipt || plan.configuration_receipt" />
        <button type="button" :disabled="states[plan.work_order_no]?.busy || pending.has(planKey(plan))" @click="configure(plan, true)">应用已确认的配置</button>
        <button type="button" :disabled="states[plan.work_order_no]?.busy || applying.has(planKey(plan))" @click="configure(plan, false)">复核本机配置</button>
        <p v-if="states[plan.work_order_no]?.message" role="status">{{ states[plan.work_order_no].message }}</p>
      </template>
      <button type="button" :disabled="composerBusy" @click="usePlan(plan, false)">梳理实施步骤</button>
      <button type="button" :disabled="composerBusy || pending.has(planKey(plan))" @click="usePlan(plan, true)">准备交给小C执行</button>
    </article>
  </details>
</template>

<script lang="ts">
import { onBeforeUnmount, ref, watch } from 'vue'
import { readWithDeadline } from '@/utils/readDeadline'
import { apiFetch } from '@/utils/apiBase'
import { captureAuthSession, getAuthSessionEpoch } from '@/utils/authSessionCache'
import { productReadAccountEpoch } from '@/utils/productReadAccountScope'

// The assistant can be destroyed and reopened without ending the login session.
const pending = ref(new Map<string, symbol>())
const applying = ref(new Set<string>())
watch([getAuthSessionEpoch, productReadAccountEpoch], () => {
  pending.value.clear()
  applying.value.clear()
}, { flush: 'sync' })
</script>

<script setup lang="ts">
import EnterpriseSolutionManifest, { type SolutionManifest, type SolutionReceipt } from './EnterpriseSolutionManifest.vue'

type Plan = { work_order_no: string; summary: string; delivery_scope: string; pricing_status: string; acceptance_criteria?: string; pricing_summary?: string; manifest?: SolutionManifest; configuration_receipt?: SolutionReceipt; approval_digest?: string }
const props = defineProps<{ composerBusy: boolean }>()
const emit = defineEmits<{ use: [text: string] }>()
const plans = ref<Plan[]>([])
const states = ref<Record<string, { busy: boolean; message: string; receipt?: SolutionReceipt }>>({})
const message = ref('')
const failed = ref(false)
let generation = 0
const waits = new Set<AbortController>()
const planKey = (plan: Plan) => JSON.stringify([plan.work_order_no, plan.approval_digest])
class PlanChanged extends Error {}

async function loadJson(path: string, plan?: Plan, apply = false) {
  const controller = new AbortController()
  waits.add(controller)
  try {
    return await readWithDeadline(async signal => {
      const res = await apiFetch(path, {
        method: apply ? 'POST' : 'GET', cache: 'no-store', signal,
        headers: plan ? { 'If-Match': '"' + plan.approval_digest + '"' } : undefined,
      })
      if (res.status === 412) throw new PlanChanged()
      if (!res.ok) throw new Error()
      return res.json()
    }, apply ? 90_000 : 20_000, '企业方案响应超时', controller)
  } finally {
    waits.delete(controller)
  }
}

function clear() {
  generation++
  for (const controller of waits) controller.abort()
  waits.clear()
  states.value = {}
  plans.value = []
  message.value = ''
  failed.value = false
}

function onToggle(event: Event) {
  if ((event.currentTarget as HTMLDetailsElement).open) void readPlans()
  else clear()
}

function completeReceipt(plan: Plan, result: unknown): boolean {
  if (!plan.manifest || !result || typeof result !== 'object') return false
  const saved = result as SolutionReceipt & { approval_digest?: string; work_order_no?: string }
  if (saved.approval_digest !== plan.approval_digest || !Array.isArray(saved.items)) return false
  if (saved.work_order_no !== undefined && saved.work_order_no !== plan.work_order_no) return false
  const positions = new Set(plan.manifest.steps.flatMap((step, si) => step.items.map((_, ii) => si + '/' + ii)))
  if (!positions.size || positions.size !== saved.items.length) return false
  return saved.items.every(item =>
    Number.isInteger(item?.step_index) && Number.isInteger(item?.item_index)
    && positions.delete(item.step_index + '/' + item.item_index)
    && ['verified', 'pending', 'pending_custom', 'failed'].includes(item.status)
    && typeof item.detail === 'string',
  )
}

async function readPlans() {
  clear()
  const request = generation
  const current = captureAuthSession()
  message.value = '正在读取已核销的方案…'
  try {
    const result = await loadJson('/api/workspace/enterprise-solutions')
    if (!Array.isArray(result.plans)) throw new Error()
    const ids = new Set<string>()
    for (const plan of result.plans as Plan[]) {
      if (!plan?.work_order_no || ids.has(plan.work_order_no)) throw new Error()
      ids.add(plan.work_order_no)
      if (plan.manifest && !/^[0-9a-f]{64}$/.test(plan.approval_digest || '')) throw new Error()
    }
    if (request !== generation || !current()) return
    plans.value = result.plans.map((plan: Plan) => ({
      ...plan,
      configuration_receipt: completeReceipt(plan, plan.configuration_receipt) ? plan.configuration_receipt : undefined,
    }))
    for (const plan of plans.value) {
      if (pending.value.has(planKey(plan))) {
        states.value[plan.work_order_no] = { busy: false, message: '应用结果尚未确认，请先复核本机配置。' }
      }
    }
    message.value = plans.value.length ? '' : '当前工作区暂无已核销的企业方案。'
  } catch {
    if (request !== generation || !current()) return
    failed.value = true
    message.value = '无法读取当前企业的方案，请检查网络和登录状态。'
  }
}

async function configure(plan: Plan, apply: boolean) {
  const id = plan.work_order_no
  const key = planKey(plan)
  if (!plans.value.includes(plan) || !plan.manifest || states.value[id]?.busy || (apply && pending.value.has(key))) return
  if (applying.value.has(key)) return
  const attempt = apply ? Symbol() : pending.value.get(key)
  if (apply && attempt) {
    pending.value.set(key, attempt)
    applying.value.add(key)
  }
  const receipt = states.value[id]?.receipt
  const request = generation
  const current = captureAuthSession()
  states.value[id] = { busy: true, receipt, message: apply ? '正在应用配置…' : '正在复核本机…' }
  try {
    const result = await loadJson(
      `/api/workspace/enterprise-solutions/${encodeURIComponent(id)}/${apply ? 'apply' : 'verification'}`, plan, apply,
    )
    if (request !== generation || !current()) return
    if (attempt !== pending.value.get(key)) throw new Error()
    if (result.work_order_no !== id) throw new Error()
    if (!completeReceipt(plan, result) || (apply && typeof result.reported !== 'boolean')) throw new Error()
    applying.value.delete(key)
    if (!apply || result.reported) pending.value.delete(key)
    const message = apply
      ? (result.reported ? '本机配置结果已回传原工单。' : '已取得本机结果，原工单回执尚未确认。请先复核本机配置和原工单。')
      : '已根据本机当前安装文件和运行状态复核。' + (result.reported === true
        ? '原工单回执与本机一致。' : result.reported === false ? '原工单尚无与本机一致的回执。' : '')
    states.value[id] = { busy: false, message, receipt: result }
  } catch (error) {
    if (request !== generation || !current()) return
    if (error instanceof PlanChanged) {
      clear()
      failed.value = true
      message.value = '方案已更新，请重新读取并核对后再操作。'
      return
    }
    states.value[id] = { busy: false, receipt, message: '本次操作结果尚未确认，请复核本机配置后重试。' }
  } finally {
    if (apply && attempt === pending.value.get(key)) applying.value.delete(key)
  }
}

function usePlan(plan: Plan, execute: boolean) {
  if (props.composerBusy || !plans.value.includes(plan) || (execute && pending.value.has(planKey(plan)))) return
  const terms = plan.pricing_status === 'verified_quote' && plan.pricing_summary
    ? `原工单已确认报价 · ${plan.pricing_summary}。付款以原工单为准。` : '报价待确认。'
  const acceptance = plan.acceptance_criteria ? `\n验收条件 · ${plan.acceptance_criteria}` : ''
  const steps = plan.manifest?.steps.map((step, i) =>
    `${i + 1}. ${step.action}（${step.items.map(item => item.status === 'ready' ? `${item.name} ${item.package_id}@${item.version}` : `${item.name} · 配置与交付方式待确认`).join('、')}）`
  ).join('\n')
  const workflow = steps ? `\n已确认流程\n${steps}` : ''
  const goal = execute ? '请在当前工作区已授权范围内执行企业方案' : '请梳理企业方案的实施步骤'
  emit('use', `${goal} ${plan.work_order_no}。\n\n${plan.summary}\n交付范围 · ${plan.delivery_scope}${workflow}${acceptance}\n${terms}\n缺少资料或授权时请先询问。需要验收时请提供可独立核验的结果。`)
}
watch([getAuthSessionEpoch, productReadAccountEpoch], () => {
  clear()
  failed.value = true
  message.value = '账号已切换，请重新读取当前企业的方案。'
}, { flush: 'sync' })
onBeforeUnmount(clear)
</script>

<style scoped>
.enterprise-handoff { padding: .45rem .75rem; border-bottom: 1px solid #dce1e8; max-height: 40%; overflow-y: auto; }
.enterprise-handoff summary { cursor: pointer; font-weight: 600; }
.enterprise-handoff p { white-space: pre-wrap; overflow-wrap: anywhere; margin: .5rem 0; }
.enterprise-handoff article { margin: .5rem 0; }
</style>
