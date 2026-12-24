<template>
  <div class="auth-page signup-page">
    <div class="auth-card">
      <h2>{{ t('创建 XCAGI 账号', 'Create XCAGI Account') }}</h2>
      <p class="auth-intro">{{ t('注册后继续当前购买或免费体验。', 'Sign up to continue your checkout or free trial.') }}</p>
      <div v-if="err" role="alert" class="flash flash-err">{{ err }}</div>
      <form @submit.prevent="doRegister">
        <button v-if="!generated" type="button" class="btn generate" :disabled="loading || !!username || !!password" @click="generate">{{ t('自动生成账号和初始密码', 'Auto-generate username & password') }}</button>
        <p v-else class="generated-note" role="status">{{ t('请先保存账号和初始密码，关闭页面后不再显示。', 'Save your username and password now; they will not be shown again.') }}</p>
        <div class="form-group">
          <label for="register-username">{{ t('用户名', 'Username') }}</label>
          <input id="register-username" class="input" v-model="username" required minlength="2" maxlength="64" autocomplete="username" />
        </div>
        <div class="form-group">
          <label for="register-email">{{ t('邮箱（选填）', 'Email (optional)') }}</label>
          <p id="register-email-hint" class="field-hint">{{ t('可不填；填写后可使用邮箱登录和找回密码。', 'Optional. Used for email sign-in, receipts, and password recovery.') }}</p>
          <input id="register-email" aria-describedby="register-email-hint"
            class="input"
            type="email"
            v-model="email"
            autocomplete="email"
            placeholder="name@example.com"
          />
        </div>
        <div v-if="emailTrimmed" class="form-group form-group-code">
          <label for="register-code">{{ t('邮箱验证码（填写邮箱后必填）', 'Email verification code') }}</label>
          <div class="code-row">
            <input id="register-code"
              class="input input-code"
              v-model="verificationCode"
              required
              maxlength="8"
              autocomplete="one-time-code"
              :placeholder="t('6 位数字', '6-digit code')"
            />
            <button
              type="button"
              class="btn btn-send"
              :disabled="sendDisabled"
              :aria-busy="sendCodeLoading"
              @click="sendCode"
            >
              {{ sendLabel }}
            </button>
          </div>
        </div>
        <div class="form-group">
          <div class="password-label"><label for="register-password">{{ t('密码', 'Password') }}</label><button v-if="generated" type="button" class="link reveal" @click="reveal = !reveal">{{ reveal ? t('隐藏密码', 'Hide') : t('查看初始密码', 'Show') }}</button></div>
          <input id="register-password" class="input" :type="reveal ? 'text' : 'password'"  v-model="password" required minlength="6" autocomplete="new-password" />
        </div>
        <button type="submit" class="btn btn-primary-solid btn-block" :disabled="loading">
          {{ loading ? t('注册中...', 'Creating account...') : t('注册', 'Create Account') }}
        </button>
      </form>
      <p class="auth-footer">
        {{ t('已有账号？', 'Already have an account? ') }}<router-link :to="loginRoute" class="link">{{ t('登录', 'Sign in') }}</router-link>
      </p>
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, onUnmounted } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { api } from '@/api'
import { rememberSignupSecret } from '../../infrastructure/storage/tokenStore'
import { pickRegistrationNextFromRoute } from '@/authPaths'
import { useMarketLocale } from '@/i18n/marketLocale'

const router = useRouter()
const route = useRoute()
const { t } = useMarketLocale()
const username = ref('')
const email = ref('')
const verificationCode = ref('')
const password = ref('')
const generated = ref('')
const reveal = ref(false)
function generate() {
  username.value = 'xc_' + crypto.randomUUID().slice(0, 13).replace('-', '')
  generated.value = password.value = crypto.randomUUID().replaceAll('-', '')
}
const loading = ref(false)
const sendCodeLoading = ref(false)
const err = ref('')
const cooldown = ref(0)
let tick: ReturnType<typeof setInterval> | null = null

const emailTrimmed = computed(() => email.value.trim())
const registrationNext = computed(() => pickRegistrationNextFromRoute(route))
const loginRoute = computed(() => ({ name: 'login', query: route.query }))

const sendDisabled = computed(
  () => cooldown.value > 0 || loading.value || sendCodeLoading.value || !emailTrimmed.value,
)

const sendLabel = computed(() => {
  if (sendCodeLoading.value) return t('发送中…', 'Sending…')
  if (cooldown.value > 0) return `${cooldown.value}${t('s 后可重新获取', 's resend')}`
  return t('获取验证码', 'Send Code')
})

function startCooldown(sec = 60) {
  cooldown.value = sec
  tick = setInterval(() => {
    cooldown.value -= 1
    if (cooldown.value <= 0 && tick) {
      clearInterval(tick)
      tick = null
    }
  }, 1000)
}

onUnmounted(() => {
  if (tick) clearInterval(tick)
})

async function sendCode() {
  err.value = ''
  if (!emailTrimmed.value) {
    err.value = '请先填写邮箱'
    return
  }
  if (sendCodeLoading.value) return
  sendCodeLoading.value = true
  try {
    await api.sendRegisterVerificationCode(emailTrimmed.value)
    startCooldown(60)
  } catch (e) {
    err.value = (e as Error)?.message || String(e)
  } finally {
    sendCodeLoading.value = false
  }
}

async function doRegister() {
  loading.value = true
  err.value = ''
  try {
    const em = emailTrimmed.value
    const code = verificationCode.value.trim()
    if (em && !code) {
      err.value = '请先点击「获取验证码」，填写邮件中的 6 位验证码'
      return
    }
    const result = await api.register(username.value, password.value, em, em ? code : '')
    if (generated.value && generated.value === password.value) {
      const account = result as { user?: { id?: number } }
      rememberSignupSecret(Number(account.user?.id), generated.value)
    }
    await router.replace(registrationNext.value)
  } catch (e) {
    err.value = (e as Error)?.message || String(e)
  } finally {
    loading.value = false
  }
}
</script>

<style scoped>
.signup-page { padding-block:clamp(12px, 3vh, 32px); }
.signup-page .auth-card { width:min(440px,100%); padding:clamp(18px,3.5vh,32px); }
.generate,.generated-note { width:100%; margin:0 0 16px; padding:10px; line-height:1.5; font-size:14px; border-radius:10px; color:var(--wb-accent-primary); background:color-mix(in srgb,currentColor 7%,transparent); }
.password-label { display:flex; justify-content:space-between; align-items:baseline; }
.reveal { padding:0; background:none; border:0; font-size:13px; cursor:pointer; }
.signup-page .auth-footer { margin:14px 0 0; }

.auth-intro {
  margin: -10px 0 22px;
  color: var(--wb-text-muted, #6e6e73);
  font-size: 14px;
  line-height: 1.65;
  text-align: center;
}
.field-hint {
  font-size: 12px;
  color: var(--wb-text-muted, #86868b);
  margin: 0 0 8px;
  line-height: 1.45;
}
.code-row { display: flex; gap: 10px; align-items: stretch; }
.input-code { flex: 1; min-width: 0; }
.btn-send {
  flex-shrink: 0;
  padding: 0 14px;
  font-size: 13px;
  font-weight: 500;
  border-radius: 8px;
  border: 0.5px solid var(--wb-border-default, rgba(0, 0, 0, 0.12));
  background: var(--wb-surface-sunken, rgba(0, 0, 0, 0.04));
  color: var(--wb-text-primary, #1d1d1f);
  cursor: pointer;
  white-space: nowrap;
  transition: background 0.15s ease, opacity 0.15s ease;
}
.btn-send:hover:not(:disabled) {
  background: var(--wb-surface-overlay, rgba(0, 0, 0, 0.06));
}
.btn-send:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}
</style>
