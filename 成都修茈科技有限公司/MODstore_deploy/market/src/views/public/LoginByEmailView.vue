<template>
  <div class="auth-page">
    <div class="auth-card">
      <h2>{{ t('邮箱验证码登录', 'Sign in with Email Code') }}</h2>

      <div v-if="err" role="alert" class="flash flash-err">{{ err }}</div>
      <div v-if="sent" class="flash flash-ok" role="status">{{ t('验证码已发送，请查收邮箱', 'Verification code sent. Check your inbox.') }}</div>

      <form v-if="!codeSent" @submit.prevent="sendCode">
        <div class="form-group">
          <label for="login-email">{{ t('邮箱地址', 'Email Address') }}</label>
          <input id="login-email" v-model="email" type="email" autocomplete="email" class="input" required placeholder="your@email.com" />
        </div>
        <button type="submit" class="btn btn-primary-solid btn-block" :disabled="loading">
          {{ loading ? t('发送中...', 'Sending...') : t('发送验证码', 'Send Code') }}
        </button>
      </form>

      <form v-else @submit.prevent="doLogin">
        <div class="form-group">
          <label for="login-email">{{ t('邮箱地址', 'Email Address') }}</label>
          <input id="login-email" v-model="email" type="email" class="input" disabled />
        </div>
        <div class="form-group">
          <label for="login-code">{{ t('验证码', 'Verification Code') }}</label>
          <input id="login-code" v-model="code" type="text" autocomplete="one-time-code" class="input" required :placeholder="t('6位验证码', '6-digit code')" maxlength="6" />
        </div>
        <div class="countdown" v-if="countdown > 0">{{ countdown }}{{ t('s 后可重新发送', 's before resend') }}</div>
        <button v-else class="btn btn-text" @click.prevent="resendCode">{{ t('重新发送验证码', 'Resend verification code') }}</button>
        <button type="submit" class="btn btn-primary-solid btn-block" :disabled="loading">
          {{ loading ? t('登录中...', 'Signing in...') : t('登录', 'Sign in') }}
        </button>
      </form>

      <p class="auth-footer">
        <router-link :to="{ name: 'login', query: route.query }" class="link">{{ t('← 返回密码登录', '← Back to password sign-in') }}</router-link>
      </p>
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, onMounted } from 'vue'
import { useRouter, useRoute } from 'vue-router'
import { api } from '@/api'
import { useAuthStore } from '@/stores/auth'
import { pickRedirectFromRoute } from '@/authPaths'
import { useMarketLocale } from '@/i18n/marketLocale'

const router = useRouter()
const route = useRoute()
const { t } = useMarketLocale()
const email = ref('')
const code = ref('')
const err = ref('')
const loading = ref(false)
const sent = ref(false)
const codeSent = ref(false)
const countdown = ref(0)
const authStore = useAuthStore()

let timer: ReturnType<typeof setInterval> | null = null

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error || t('请求失败', 'Request failed'))
}

onMounted(() => {
  const storedEmail = sessionStorage.getItem('login_email')
  if (storedEmail) email.value = storedEmail
})

function startCountdown() {
  countdown.value = 60
  if (timer) clearInterval(timer)
  timer = setInterval(() => {
    countdown.value--
    if (countdown.value <= 0 && timer !== null) clearInterval(timer)
  }, 1000)
}

async function sendCode() {
  err.value = ''
  loading.value = true
  try {
    await api.sendVerificationCode(email.value)
    codeSent.value = true
    sent.value = true
    sessionStorage.setItem('login_email', email.value)
    startCountdown()
  } catch (e: unknown) {
    err.value = errorMessage(e)
  } finally {
    loading.value = false
  }
}

async function resendCode() {
  sent.value = false
  await sendCode()
}

async function doLogin() {
  err.value = ''
  loading.value = true
  try {
    await authStore.loginWithCode(email.value, code.value)
    const dest = pickRedirectFromRoute(route)
    await router.replace(dest)
  } catch (e: unknown) {
    err.value = errorMessage(e)
  } finally {
    loading.value = false
  }
}
</script>

<style scoped>
.btn-text {
  background: none;
  border: none;
  color: var(--wb-text-muted, #86868b);
  cursor: pointer;
  font-size: 13px;
  padding: 4px 0;
  margin-bottom: 8px;
}

.btn-text:hover {
  color: var(--wb-text-primary, #1d1d1f);
}

.countdown {
  font-size: 12px;
  color: var(--wb-text-muted, #86868b);
  text-align: center;
  margin-bottom: 8px;
}
</style>
