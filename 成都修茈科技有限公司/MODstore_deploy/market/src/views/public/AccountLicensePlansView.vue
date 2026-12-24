<template>
  <main class="license-page">
    <header class="license-header">
      <p class="eyebrow">{{ t('XCAGI 购买与费用', 'XCAGI Licensing & Pricing') }}</p>
      <h1>{{ permanentActivated ? t('XCAGI 软件已开通', 'XCAGI License Active') : selectedPlan ? selectedPlan.license_type === 'free' ? t('免费体验 XCAGI', 'Try XCAGI Free') : t('确认购买 XCAGI', 'Checkout XCAGI') : t('软件一次买断，按需定制', 'One-Time Buyout License, Pay-As-You-Go AI') }}</h1>
      <p v-if="selectedPlan?.license_type === 'free'">{{ t('个人基础功能免费使用，不含企业业务模块。AI 使用费另计。', 'Free personal foundation features without enterprise business Mods. Model usage billed separately.') }}</p>
      <p v-else-if="selectedPlan?.license_type === 'trial'">{{ t('体验标准企业功能，时长与 AI 额度以以下说明为准。完成支付后即可在 XCAGI 登录使用。', 'Full 30-day enterprise evaluation with included AI compute quota. Sign in to XCAGI Desktop right after checkout.') }}</p>
      <p v-else>{{ t('标准功能永久使用，AI 调用按量付费。完成支付后即可在 XCAGI 登录使用。', 'Perpetual buyout for standard enterprise features; AI compute billed by usage or BYOK.') }}</p>
    </header>

    <div v-if="errorMessage" class="error" role="alert">{{ errorMessage }}</div>
    <section v-if="permanentActivated" class="flow-note" role="status">
      <strong>{{ t('已开通永久使用，无需重复购买软件或体验。', 'Your permanent license is active; no repeat purchase needed.') }}</strong>
      <span><a :href="isEn ? '/en-download.html' : '/download'">{{ t('下载 XCAGI 企业版', 'Download XCAGI Desktop') }}</a>{{ t('，使用已开通的账号登录。已安装可直接打开应用，或', ' and sign in with this account, or ') }}<router-link to="/orders">{{ t('查看购买订单', 'view your orders') }}</router-link>.</span>
    </section>
    <section v-if="personalActivated" class="flow-note allowance-panel" aria-label="个人使用版和活动赠额">
      <strong role="status">{{ t('个人使用版已开通。请回到 XCAGI 登录。', 'Personal Free plan activated. Sign in on XCAGI Desktop.') }}</strong>
      <p id="allowance-status" role="status">{{ allowance?.message || t('赠额状态暂未确认，请稍后查询。', 'Allowance status pending verification.') }}</p>
      <template v-if="allowance?.status === 'verification_required'">
        <p>{{ t('完成当前账号邮箱验证后，可按活动规则申请 AI 赠额。验证和领取结果不影响免费方案使用。', 'Verify your email to claim promotional AI credits.') }}</p>
        <form v-if="accountLoaded" @submit.prevent="claimAllowance(true)">
          <label for="allowance-email">{{ accountEmail ? t('当前账号邮箱', 'Account email') : t('首次绑定邮箱', 'Email address') }}</label>
          <input id="allowance-email" v-model.trim="email" type="email" autocomplete="email" :readonly="!!accountEmail" :disabled="checkingOut || sendingCode" required />
          <button type="button" id="send-allowance-code" :disabled="checkingOut || sendingCode || cooldown > 0 || !email" @click="sendCode">
            {{ sendingCode ? t('正在发送…', 'Sending…') : cooldown > 0 ? `${cooldown} ${t('秒后可重新获取', 's resend')}` : t('获取验证码', 'Send Code') }}
          </button>
          <span v-if="codeSent" role="status">{{ t('验证码发送请求已受理，请查收邮箱。', 'Verification code requested; check your inbox.') }}</span>
          <label for="allowance-code">{{ t('邮箱验证码', 'Verification code') }}</label>
          <input id="allowance-code" v-model.trim="verificationCode" inputmode="numeric" autocomplete="one-time-code" pattern="[0-9]{6}" maxlength="6" :disabled="checkingOut" required />
          <button type="submit" :disabled="checkingOut || sendingCode || !email || !verificationCode">{{ checkingOut ? t('正在确认…', 'Verifying…') : t('验证邮箱并申请赠额', 'Verify & Claim Credit') }}</button>
        </form>
        <button v-else type="button" id="reload-account" :disabled="accountLoading" @click="loadAccount">{{ accountLoading ? t('正在读取账号…', 'Loading account…') : t('重新读取账号邮箱', 'Reload Account') }}</button>
      </template>
      <button v-else-if="allowance?.status !== 'granted' && allowance?.status !== 'already_claimed'" type="button" id="claim-allowance" :disabled="checkingOut" @click="claimAllowance()">
        {{ checkingOut ? t('正在确认…', 'Checking…') : allowance?.status === 'available' ? t('领取 AI 赠额', 'Claim AI Credit') : allowance?.status === 'pending' ? t('查询入账结果', 'Check Credit Status') : t('重新查询赠额', 'Recheck Allowance') }}
      </button>
    </section>
    <div v-if="loading" class="loading">{{ t('正在加载方案…', 'Loading plans…') }}</div>
    <section v-else class="license-grid" :aria-label="t('XCAGI 使用方案', 'XCAGI Plans')">
      <article
        v-for="plan in visiblePlans"
        :key="plan.id"
        class="license-card"
        :class="{ 'license-card--requested': requestedPlanId === plan.id, 'license-card--standard': plan.id === 'saas-permanent-standard', 'license-card--trial': plan.id === 'saas-trial-30' }"
      >
        <div class="card-top">
          <span class="badge">{{ plan.badge || t('使用方案', 'Plan') }}</span>
          <h2>{{ plan.name }}</h2>
          <p v-if="plan.license_type === 'free'" class="price">{{ t('免费', 'Free') }}</p>
          <p v-else-if="isUsd" class="price">{{ formatUsdLabel(plan) }}<small v-if="plan.license_type === 'permanent'"> · {{ t('永久买断', 'One-time buyout') }}</small><small v-else-if="plan.license_type === 'trial'"> / {{ plan.duration_days || 30 }} {{ t('天', 'days') }}</small></p>
          <p v-else class="price"><small>¥</small>{{ formatPrice(plan) }}<small v-if="plan.license_type === 'permanent'"> · 永久买断</small><small v-else-if="plan.license_type === 'trial'"> / {{ plan.duration_days || 30 }} 天</small></p>
          <p class="description">{{ plan.description }}</p>
          <p v-if="plan.license_type === 'free'" class="description">{{ t('个人基础功能，不含企业业务模块。', 'Personal foundation features without enterprise Mods.') }}</p>
          <p v-else-if="plan.license_type === 'permanent'" class="description">{{ t('一次付费，标准功能永久使用；AI 使用费和定制费另计。', 'One-time buyout for standard features; model usage and custom Mods billed separately.') }}</p>
          <div v-if="plan.id === 'saas-permanent-standard' && campaignClock && !permanentActivated" class="launch-campaign" aria-label="首发权益活动">
              <strong>✦ {{ t('首发专属权益', 'Launch Offer') }}</strong>
              <p>{{ launchCampaign?.benefits.join(' · ') }}</p>
              <div class="launch-campaign-clock"><span>{{ t('权益领取倒计时', 'Ends in') }}</span><output :key="campaignClock" role="timer" aria-live="off">{{ campaignClock }}</output></div>
              <small>{{ t('活动结束后长期买断价与定制起价不变。', 'Base buyout pricing stays unchanged after offer ends.') }}</small>
            </div>
        </div>
        <ul>
          <li v-for="feature in plan.features || []" :key="feature">{{ feature }}</li>
        </ul>
        <button :disabled="checkingOut || accountLoading || permanentActivated || (personalActivated && plan.license_type === 'free')" @click="buy(plan)">
          {{ planActionLabel(plan) }}
        </button>
      </article>
    </section>

    <aside class="flow-note" aria-label="其他费用">
      <strong>{{ t('费用分开，按需使用', 'Transparent, Modular Pricing') }}</strong>
      <span>{{ t('定制', 'Custom work') }}{{ customizationFrom === null ? t('按需求报价', ' quoted by scope') : isUsd ? ` from ${formatMoneyFromCny(customizationFrom / 100, 'USD')}` : ` ¥${(customizationFrom / 100).toLocaleString('zh-CN')} 起` }}：{{ t('先确认需求、报价与验收内容，再下定制订单。', 'Scope and acceptance criteria are confirmed upfront before payment.') }} <a href="/solutions.html">{{ t('咨询定制', 'Request custom scope') }}</a></span>
      <span>{{ t('AI 调用按实际用量付费，价格与余额以费用页为准。', 'Model tokens are billed at actual usage or via BYOK.') }} <router-link to="/recharge">{{ t('查看 AI 费用与充值', 'View AI Wallet & Rates') }}</router-link></span>
    </aside>
    <p v-if="selectedPlan" class="other-options"><router-link :to="{ name: 'account-plans', query: { source: route.query.source } }">{{ t('查看免费体验与软件说明', 'View all plans & free tier') }}</router-link></p>
  </main>
</template>

<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { api } from '@/api'
import { xcagiRegistrationSource } from '@/authPaths'
import { useAuthStore } from '@/stores/auth'
import { useMarketLocale } from '@/i18n/marketLocale'
import type { AccountLicensePlan, PersonalPlanAllowance, PersonalPlanVerification } from '@/domain/payment/types'
import { asUnknownRecord } from '@/utils/typeNarrowing'
import { ACCESS_TOKEN_KEY, getAccessToken } from '@/infrastructure/storage/tokenStore'

const route = useRoute()
const router = useRouter()
const authStore = useAuthStore()
const { isEn, isUsd, t, formatMoneyFromCny } = useMarketLocale()
const plans = ref<AccountLicensePlan[]>([])
const loading = ref(true)
const customizationFrom = ref<number | null>(null)
type LaunchCampaign = { enabled: boolean; starts_at: string | null; ends_at: string | null; benefits: string[] }
const launchCampaign = ref<LaunchCampaign | null>(null)
const campaignNow = ref(Date.now())
let campaignTimer: ReturnType<typeof setInterval> | undefined
const campaignClock = computed(() => {
  const campaign = launchCampaign.value
  if (!campaign || campaign.enabled !== true || !Array.isArray(campaign.benefits) ||
    !campaign.benefits.length || !campaign.benefits.every(item => typeof item === 'string' && item.trim())) return null
  const timestamp = (value: string | null) => typeof value === 'string' && /(?:Z|[+-]\d{2}:\d{2})$/.test(value) ? Date.parse(value) : NaN
  const start = timestamp(campaign.starts_at)
  const end = timestamp(campaign.ends_at)
  const now = campaignNow.value
  if (!Number.isFinite(start) || !Number.isFinite(end) || start >= end || now < start || now >= end) return null
  const seconds = Math.ceil((end - now) / 1000)
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${Math.floor(seconds / 86400)} 天 : ${pad(Math.floor(seconds / 3600) % 24)} 时 : ${pad(Math.floor(seconds / 60) % 60)} 分 : ${pad(seconds % 60)} 秒`
})
function startCampaignClock() {
  clearInterval(campaignTimer)
  campaignNow.value = Date.now()
  if (launchCampaign.value?.enabled === true) campaignTimer = setInterval(() => {
    campaignNow.value = Date.now()
    if (campaignNow.value >= Date.parse(launchCampaign.value?.ends_at || '')) clearInterval(campaignTimer)
  }, 1000)
}
onUnmounted(() => clearInterval(campaignTimer))

const checkingOut = ref(false)
const activePlanId = ref('')
const permanentActivated = computed(() => activePlanId.value.startsWith('saas-permanent-'))
const personalPlan = computed(() => plans.value.find(plan => plan.license_type === 'free'))
const personalActivated = computed(() => !!personalPlan.value && activePlanId.value === personalPlan.value.id)
const allowance = ref<PersonalPlanAllowance | null>(null)
const accountEmail = ref('')
const accountLoaded = ref(false)
const accountLoading = ref(false)
const email = ref('')
const verificationCode = ref('')
const sendingCode = ref(false)
const codeSent = ref(false)
const cooldown = ref(0)
let cooldownTimer: ReturnType<typeof setInterval> | undefined
let disposed = false
let accountToken = getAccessToken()
const checkingOutId = ref('')
const errorMessage = ref('')
const requestedPlanId = computed(() => String(Array.isArray(route.query.plan) ? route.query.plan[0] : route.query.plan || ''))
const selectedPlan = computed(() => plans.value.find(plan => plan.id === requestedPlanId.value))
const trialPlan = computed(() => plans.value.find(plan => plan.id === 'saas-trial-30'))
const visiblePlans = computed(() => {
  const selected = selectedPlan.value
  const trial = trialPlan.value
  if (selected) return trial && selected.id !== trial.id ? [selected, trial] : [selected]
  const rank = (plan: AccountLicensePlan) => plan.license_type === 'permanent' ? 0 : plan.license_type === 'trial' ? 1 : 2
  return [...plans.value].sort((a, b) => rank(a) - rank(b))
})
const formatPrice = (plan: AccountLicensePlan) => Number(plan.amount_cents == null ? plan.price : plan.amount_cents / 100).toLocaleString('zh-CN')
const formatUsdLabel = (plan: AccountLicensePlan) => formatMoneyFromCny(Number(plan.amount_cents == null ? plan.price : plan.amount_cents / 100), 'USD')

onMounted(() => {
  window.addEventListener('storage', onStorage)
  void loadPlans()
  void loadAccount()
})
onUnmounted(() => {
  disposed = true
  clearInterval(cooldownTimer)
  window.removeEventListener('storage', onStorage)
})

function onStorage(event: StorageEvent) {
  if (event.key === ACCESS_TOKEN_KEY || event.key === null) syncAccountIdentity()
}

function syncAccountIdentity(): boolean {
  if (disposed || accountToken === getAccessToken()) return false
  accountToken = getAccessToken()
  activePlanId.value = accountEmail.value = email.value = verificationCode.value = ''
  allowance.value = null
  accountLoaded.value = accountLoading.value = checkingOut.value = sendingCode.value = codeSent.value = false
  checkingOutId.value = errorMessage.value = ''
  cooldown.value = 0
  clearInterval(cooldownTimer)
  void loadAccount()
  return true
}

function isCurrentRequest(token: string): boolean {
  return !disposed && !syncAccountIdentity() && token === accountToken
}

async function loadPlans() {
  try {
    const result = await api.paymentAccountPlans()
    if (disposed) return
    plans.value = Array.isArray(result?.plans) ? result.plans.filter(plan => ['saas-personal-free', 'saas-trial-30', 'saas-permanent-standard'].includes(plan.id)) : []
    customizationFrom.value = result?.commercial_terms?.customization_from_cents ?? null
    launchCampaign.value = result?.commercial_terms?.launch_campaign ?? null
    startCampaignClock()
  } catch {
    if (!disposed) errorMessage.value = '暂时无法加载方案，请稍后重试。'
  } finally {
    if (!disposed) loading.value = false
  }
}

async function loadAccount() {
  if (disposed || !authStore.hasToken() || accountLoading.value) return
  const token = accountToken
  accountLoading.value = true
  try {
    const result = await api.accountBootstrap()
    if (!isCurrentRequest(token)) return
    activePlanId.value = result.account?.active_plan_id || ''
    allowance.value = result.account?.allowance || null
    accountEmail.value = result.user?.email?.trim() || ''
    email.value = accountEmail.value
    accountLoaded.value = true
  } catch {
    if (isCurrentRequest(token)) accountLoaded.value = false
  } finally {
    if (isCurrentRequest(token)) accountLoading.value = false
  }
}

async function sendCode() {
  if (disposed || syncAccountIdentity()) return
  if (!accountLoaded.value || sendingCode.value || checkingOut.value || cooldown.value > 0 || !email.value.trim()) return
  const token = accountToken
  sendingCode.value = true
  codeSent.value = false
  errorMessage.value = ''
  try {
    const result = asUnknownRecord(await (accountEmail.value ? api.sendVerificationCode(email.value.trim()) : api.sendRegisterVerificationCode(email.value.trim())))
    if (!isCurrentRequest(token)) return
    if (result.ok === false || result.success === false) throw new Error('verification code not sent')
    codeSent.value = true
    cooldown.value = 60
    clearInterval(cooldownTimer)
    cooldownTimer = setInterval(() => { if (--cooldown.value <= 0) clearInterval(cooldownTimer) }, 1000)
  } catch {
    if (isCurrentRequest(token)) errorMessage.value = '验证码暂时无法发送，请检查邮箱后稍后重试。'
  } finally {
    if (isCurrentRequest(token)) sendingCode.value = false
  }
}

async function claimAllowance(verify = false) {
  if (disposed || syncAccountIdentity()) return
  if (!personalPlan.value || (verify && (!accountLoaded.value || !email.value.trim() || !verificationCode.value.trim()))) return
  await buy(personalPlan.value, verify ? { email: email.value.trim(), verification_code: verificationCode.value.trim() } : undefined)
}

function planActionLabel(plan: AccountLicensePlan) {
  if (permanentActivated.value) return isEn.value ? 'Permanent License Active' : '已开通永久使用'
  if (plan.license_type === 'free') {
    if (personalActivated.value) return isEn.value ? 'Activated' : '已开通'
    return checkingOutId.value === plan.id ? (isEn.value ? 'Activating…' : '正在开通…') : (isEn.value ? 'Start Free' : '免费体验')
  }
  if (checkingOutId.value === plan.id) return isEn.value ? 'Redirecting to checkout…' : '正在前往支付…'
  if (isUsd.value) {
    return plan.license_type === 'trial'
      ? `Start 30-Day Trial ${formatUsdLabel(plan)}`
      : `Buy Permanent License ${formatUsdLabel(plan)}`
  }
  return plan.license_type === 'trial' ? `购买体验 ¥${formatPrice(plan)}` : `立即购买 ¥${formatPrice(plan)}`
}

async function buy(plan: AccountLicensePlan, verification?: PersonalPlanVerification) {
  if (disposed || syncAccountIdentity()) return
  if (!authStore.hasToken()) {
    const redirect = router.resolve({ name: 'account-plans', query: { ...route.query, plan: plan.id } }).fullPath
    await router.push({ name: 'login', query: { redirect, source: xcagiRegistrationSource(route) } })
    return
  }
  if (checkingOut.value || permanentActivated.value || accountLoading.value) return
  const token = accountToken
  checkingOut.value = true
  checkingOutId.value = plan.id
  errorMessage.value = ''
  try {
    if (plan.license_type === 'free') {
      const result = await (verification ? api.activatePersonalPlan(verification) : api.activatePersonalPlan())
      if (!isCurrentRequest(token)) return
      if (result.ok) {
        activePlanId.value = result.active_plan_id || plan.id
        allowance.value = result.allowance || null
        verificationCode.value = ''
      } else errorMessage.value = isEn.value ? 'Could not confirm personal plan status; please retry.' : '暂时无法确认个人使用版和赠额状态，请稍后重试。'
      return
    }
    const channel = isUsd.value ? 'stripe' : 'alipay'
    const result = await api.paymentCheckout({
      plan_id: plan.id,
      pay_channel: channel,
      currency: channel === 'stripe' ? 'usd' : 'cny',
    })
    if (!isCurrentRequest(token)) return
    if (!result.ok) {
      errorMessage.value = isEn.value ? 'Unable to start checkout; please retry.' : '暂时无法前往支付，请稍后重试。'
    } else if (result.type === 'page' || result.type === 'wap' || result.type === 'stripe_checkout') {
      window.location.assign(String(result.redirect_url))
    } else if (result.type === 'precreate' || result.type === 'wechat_native') {
      await router.push({ name: 'checkout', params: { orderId: result.order_id } })
    } else {
      errorMessage.value = isEn.value ? 'Unable to open payment page; please retry.' : '暂时无法打开支付页面，请稍后重试。'
    }
  } catch {
    if (!isCurrentRequest(token)) return
    errorMessage.value = plan.license_type === 'free'
      ? personalActivated.value ? (isEn.value ? 'Could not verify allowance; check email/code or retry.' : '暂时无法确认赠额，请检查邮箱和验证码或稍后重试。免费方案仍可使用。') : (isEn.value ? 'Unable to activate personal plan.' : '暂时无法开通个人使用版，请确认当前账号尚未开通其他方案。')
      : (isEn.value ? 'Unable to start checkout; please retry.' : '暂时无法前往支付，请稍后重试。')
  } finally {
    if (isCurrentRequest(token)) {
      checkingOut.value = false
      checkingOutId.value = ''
    }
  }
}
</script>

<style scoped>
/* Public purchase surface: use the same site tokens as the market landing page.
   Explicit scoped foregrounds prevent the workbench theme from overriding text
   on this public light surface, including after sign-in. */
.license-page {
  min-height: 100vh;
  padding: clamp(32px, 6vw, 64px) var(--site-container-gutter);
  color-scheme: light;
  color: var(--site-text);
  background: var(--site-bg);
  font-family: var(--site-font);
}
.license-header { max-width: 760px; margin: 0 auto 28px; text-align: center; }
.eyebrow { margin: 0; color: var(--site-blue); font-weight: 650; font-size: 14px; }
.license-page .license-header h1 { margin: 8px 0 12px; color: var(--site-text); font-size: clamp(28px, 4vw, 42px); line-height: 1.2; letter-spacing: -.025em; }
.license-header > p:last-child { color: var(--site-text-soft); line-height: 1.7; }
.license-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 280px), 1fr)); gap: 18px; max-width: 900px; margin: auto; }
.license-card { display: flex; flex-direction: column; min-width: 0; padding: clamp(20px, 4vw, 30px); border: 1px solid var(--site-line); border-radius: var(--site-radius-md); background: var(--site-panel); color: var(--site-text); }
.license-card:only-child { width: 100%; max-width: 680px; justify-self: center; }
.license-card--standard, .license-card--requested { border-color: var(--site-blue); }
.license-card--requested { box-shadow: 0 0 0 1px var(--site-blue); }
.other-options { max-width: 680px; margin: 20px auto; text-align: center; }
.license-page a { color: var(--site-blue); text-decoration: underline; text-underline-offset: 3px; }
.license-page a:hover { color: var(--site-blue); }
.badge { display: inline-block; padding: 4px 10px; color: var(--site-blue); background: var(--site-bg-soft); border-radius: var(--site-radius-pill); font-size: 13px; font-weight: 600; }
.license-page .license-card h2 { margin: 12px 0 4px; color: var(--site-text); font-size: 20px; line-height: 1.35; }
.price { margin: 8px 0 16px; color: var(--site-text); font-size: clamp(30px, 4vw, 36px); font-weight: 750; letter-spacing: -.02em; }
.price small { margin-right: 3px; color: var(--site-text-soft); font-size: 15px; font-weight: 500; letter-spacing: 0; }
.description, li { color: var(--site-text-soft); font-size: 15px; line-height: 1.7; }
ul { flex: 1; padding-left: 20px; }
.license-page button { width: 100%; min-height: 44px; padding: 12px 16px; color: var(--site-white); background: var(--site-blue); border: 1px solid transparent; border-radius: var(--site-radius-sm); font: inherit; font-weight: 650; cursor: pointer; }
.license-card:not(.license-card--standard) button { color: var(--site-text); background: var(--site-panel); border-color: var(--site-line); }
.license-page button:hover:not(:disabled) { filter: brightness(.96); }
.license-page button:disabled { color: var(--site-text-soft); background: var(--site-bg); border-color: var(--site-line); cursor: not-allowed; }
.license-page :is(button, a, input, summary):focus-visible { outline: 2px solid var(--site-blue); outline-offset: 3px; }
.flow-note, .error, .loading { max-width: 680px; margin: 20px auto 0; padding: 16px 18px; border-radius: var(--site-radius-sm); }
.flow-note { display: grid; gap: 6px; color: var(--site-text-soft); background: var(--site-panel); border: 1px solid var(--site-line); line-height: 1.7; }
.flow-note strong { color: var(--site-text); }
.allowance-panel { margin-bottom: 20px; }
.allowance-panel p { margin: 4px 0; line-height: 1.65; }
.allowance-panel form { display: grid; gap: 10px; max-width: 480px; }
.license-page .allowance-panel input { min-width: 0; width: 100%; padding: 12px; border: 1px solid var(--site-line); border-radius: var(--site-radius-sm); color: var(--site-text); background: var(--site-panel); font: inherit; }
.license-page .allowance-panel input[readonly] { color: var(--site-text-soft); background: var(--site-bg); }
.allowance-panel > button { max-width: 480px; }
.error { color: var(--site-text); background: var(--site-panel); border: 1px solid var(--site-red); border-inline-start-width: 4px; }
.loading { text-align: center; color: var(--site-text-soft); }
@media (max-width: 480px) {
  .license-page { padding-block: 28px; }
  .license-header { margin-bottom: 20px; }
  .price small:last-child { display: inline-block; }
  .flow-note, .error, .loading { padding: 14px; }
}

/* Launch benefits are separate from permanent pricing; inherit existing theme colors. */
.launch-campaign { margin: 16px 0; padding: 14px 18px; border: 1px solid var(--site-line); border-radius: var(--site-radius-sm); color: inherit; }
.launch-campaign[hidden] { display: none !important; }
.launch-campaign strong { letter-spacing: .04em; }
.launch-campaign p { margin: 4px 0; }
.launch-campaign-clock { display: flex; flex-wrap: wrap; gap: 6px 12px; align-items: baseline; }
.launch-campaign-clock time, .launch-campaign-clock output { font-weight: 750; font-variant-numeric: tabular-nums; animation: launch-clock-enter .24s ease-out both; }
.launch-campaign small { display: block; opacity: .8; }
@keyframes launch-clock-enter { from { opacity: .6; transform: translateY(3px); } to { opacity: 1; transform: translateY(0); } }
@media (prefers-reduced-motion: reduce) { .launch-campaign-clock time, .launch-campaign-clock output { animation: none; } }
</style>
