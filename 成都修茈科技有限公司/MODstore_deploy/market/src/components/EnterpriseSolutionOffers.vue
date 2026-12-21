<template>
  <section v-if="plans.length || error" class="offers" aria-label="我的企业方案">
    <h2>我的企业方案</h2>
    <p v-if="error" role="alert">{{ error }} <button type="button" @click="load">重试</button></p>
    <article v-for="plan in plans" :key="plan.landing_contact_id">
      <h3>{{ plan.work_order_no }} · {{ plan.enterprise_subject_id }}</h3>
      <p>{{ plan.summary }}</p>
      <p>交付范围 · {{ plan.delivery_scope }}</p>
      <p v-if="plan.acceptance_criteria">验收条件 · {{ plan.acceptance_criteria }}</p>
      <p v-if="plan.pricing_status === 'verified_quote' && plan.pricing_summary">原工单已确认报价 · {{ plan.pricing_summary }}。付款以原工单为准。</p>
      <p v-else>价格及付款待另行确认。</p>
      <template v-if="plan.manifest">
        <h4>本方案邀请码对应的流程与清单</h4>
        <p v-if="plan.configuration_receipt?.recorded_at">桌面配置回执 · {{ expiry(plan.configuration_receipt.recorded_at) }}</p>
        <ol>
          <li v-for="(step, si) in plan.manifest.steps" :key="si">
            <strong>{{ step.action }}</strong>
            <ul><li v-for="(item, ii) in step.items" :key="ii">
              {{ item.status === 'ready' ? kinds[item.kind] : '实施范围' }} · {{ item.name }}
              <template v-if="item.status === 'ready' && item.package_id">
                （{{ item.package_id }} · v{{ item.version }}） · {{ deliveryMethod(plan, item.package_id) }}
              </template>
              <span v-else> · 配置与交付方式待确认</span>
              <span v-if="plan.configuration_receipt"> · {{ configStatus(plan, si, ii) }}</span>
            </li></ul>
          </li>
        </ol>
        <p v-if="plan.status === 'authorized'">一个开通码对应以上整套方案。桌面按本企业已有权益配置可用项目。</p>
      </template>
      <button v-if="plan.status === 'authorized'" type="button" :disabled="busy" @click="accept(plan)">确认以上方案并领取企业开通码</button>
      <template v-else-if="plan.status === 'issued'">
        <template v-if="issued?.id === plan.landing_contact_id">
          <p>桌面登录账号 · {{ auth.user?.username }}</p>
          <template v-if="signupSecret && signupSecret.owner === auth.user?.id">
            <label>初始密码 <input readonly :type="showInitial ? 'text' : 'password'" :value="signupSecret.password" /></label>
            <button type="button" @click="showInitial = !showInitial">{{ showInitial ? '隐藏' : '查看初始密码' }}</button>
          </template>
          <label>企业开通码 <output>{{ issued.code }}</output></label>
          <p>请保存此码，使用同一企业账号在桌面登录时填写。有效至 {{ expiry(plan.expires_at) }}。</p>
          <QuoteImage v-if="privateQuote" :issued="privateQuote" />
          <a href="/download">下载桌面端</a>
        </template>
        <button v-else type="button" :disabled="busy" @click="accept(plan, true)">换领开通码（原码立即失效）</button>
      </template>
      <p v-else>{{ statusLabels[plan.status] || '等待服务端更新' }}</p>
    </article>
  </section>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { signupSecret } from '../infrastructure/storage/tokenStore'
import QuoteImage from './QuoteImage.vue'
import { get, post } from '../api/http'
import { useAuthStore } from '../stores/auth'

const kinds = { foundation: '基础 Mod', system: '系统 Mod', industry: '行业 Mod', custom: '定制 Mod', employee: 'AI 员工' }
const configLabels: Record<string, string> = { verified: '桌面已核验配置', failed: '配置失败', pending: '待配置', pending_custom: '覆盖方式待确认' }
type Plan = {
  package_access?: Record<string, boolean>
  package_install_modes?: Record<string, string>
  manifest?: { steps: { action: string; items: { kind: keyof typeof kinds; name: string; status: string; package_id?: string; version?: string }[] }[] }
  configuration_receipt?: { recorded_at?: string; items: { step_index: number; item_index: number; status: string; detail?: string }[] }
  acceptance_criteria?: string; pricing_summary?: string; pricing_status?: string
  landing_contact_id: number; work_order_no: string; enterprise_subject_id: string
  summary: string; delivery_scope: string; approval_digest: string; status: string; expires_at?: string
}
const statusLabels: Record<string, string> = { awaiting_quote_review: '原报价已变更。顾问重新审批后，请重新确认并领取开通码。', approved: '等待授权领取', expired: '开通码已过期，请联系顾问重新授权。', revoked: '本次开通授权已撤销。', redeemed: '企业开通码已核销，可在桌面小C查看方案。' }
const auth = useAuthStore()
const plans = ref<Plan[]>([])
const showInitial = ref(false)
const issued = ref<{id: number; code: string} | null>(null)
const busy = ref(false)
const error = ref('')
let generation = 0

const privateQuote = computed(() => {
  const receipt = issued.value
  const plan = plans.value.find(row => row.landing_contact_id === receipt?.id)
  if (!receipt || plan?.status !== 'issued' || plan.pricing_status !== 'verified_quote' || !plan.pricing_summary) return
  const rows: [string, string[]][] = [['方案摘要', [plan.summary]], ['交付范围', [plan.delivery_scope]]]
  for (const step of plan.manifest?.steps || []) {
    rows.push([step.action, step.items.map(item =>
      item.status === 'ready' ? kinds[item.kind] + ' · ' + item.name : '覆盖方式待确认 · ' + item.name)])
  }
  if (plan.acceptance_criteria) rows.push(['验收条件', [plan.acceptance_criteria]])
  return { order: plan.work_order_no, code: receipt.code, expiry: expiry(plan.expires_at), price: plan.pricing_summary, rows }
})

function deliveryMethod(plan: Plan, id: string) {
  const mode = plan.package_install_modes?.[id]
  if (plan.package_access?.[id] !== true) return '当前账号的使用权益待确认'
  return mode === 'workspace' ? '可由小C核对并配置' : mode === 'market_managed' ? '请在市场「已购资产」管理' : '交付方式待核对'
}

function configStatus(plan: Plan, step: number, item: number) {
  const row = plan.configuration_receipt?.items.find(entry => entry.step_index === step && entry.item_index === item)
  if (!row) return '待回执'
  // Old pending receipts contain a stock sentence claiming custom development is required.
  if (row.status === 'pending_custom' && row.detail === '待定制交付签名版本。') return configLabels.pending_custom
  return [configLabels[row.status] || '待核对', row.detail].filter(Boolean).join(' · ')
}

function expiry(value?: string) { return value ? new Date(value).toLocaleString('zh-CN') : '请以服务端回执为准' }

async function load() {
  const version = ++generation
  plans.value = []
  issued.value = null
  error.value = ''
  busy.value = false
  if (!auth.user?.id) return
  try {
    const result = await get<{ok: boolean; plans: Plan[]}>('/api/enterprise-solutions/offers')
    if (version === generation && result.ok) plans.value = result.plans
  } catch (cause) {
    if (version === generation) error.value = cause instanceof Error ? cause.message : '企业方案读取失败。'
  }
}
watch(() => auth.user?.id, load, { immediate: true, flush: 'sync' })

async function accept(plan: Plan, replaceCode = false) {
  if (busy.value) return
  const version = generation
  busy.value = true
  error.value = ''
  try {
    const result = await post<{ok: boolean; code: string; plan: Plan}>('/api/enterprise-solutions/' + plan.landing_contact_id + '/accept', {
      accepted: true, approval_digest: plan.approval_digest, replace_code: replaceCode,
    })
    if (version !== generation) return
    if (!result.ok || !result.code || result.plan?.landing_contact_id !== plan.landing_contact_id) throw new Error('未能核对签发回执。请刷新方案状态。')
    showInitial.value = false
    issued.value = { id: plan.landing_contact_id, code: result.code }
    plans.value = plans.value.map(row => row.landing_contact_id === plan.landing_contact_id ? result.plan : row)
  } catch (cause) {
    if (version === generation) error.value = cause instanceof Error ? cause.message : '未能领取，请刷新方案状态。'
  } finally { if (version === generation) busy.value = false }
}
</script>

<style scoped>
.offers { background: var(--surface, #fff); color: var(--text, #18232e); border: 1px solid #d7dee6; border-radius: 12px; padding: 16px; }
article + article { border-top: 1px solid #d7dee6; padding-top: 12px; }
p { white-space: pre-wrap; overflow-wrap: anywhere; }
output { user-select: all; font-family: monospace; overflow-wrap: anywhere; }
button { font: inherit; cursor: pointer; }
</style>
