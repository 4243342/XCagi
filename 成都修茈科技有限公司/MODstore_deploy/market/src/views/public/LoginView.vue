<template>
  <div class="auth-page">
    <div class="auth-card">
      <h2>{{ t('登录', 'Sign in') }}</h2>
      <div v-if="route.query.handoff === 'expired'" class="flash flash-err" role="status">{{ t('登录连接已失效，请从桌面重新打开，或在此登录后继续。', 'Session link expired. Reopen from desktop or sign in here to continue.') }}</div>
      <div v-if="err" role="alert" class="flash flash-err">{{ err }}</div>
      <form @submit.prevent="doLogin">
        <div class="form-group">
          <label for="login-username">{{ t('用户名', 'Username or Email') }}</label>
          <input id="login-username" class="input" v-model="username" required autocomplete="username" />
        </div>
        <div class="form-group">
          <label for="login-password">{{ t('密码', 'Password') }}</label>
          <input id="login-password" class="input" type="password" v-model="password" required autocomplete="current-password" />
        </div>
        <button type="submit" class="btn btn-primary-solid btn-block" :disabled="loading">
          {{ loading ? t('登录中...', 'Signing in...') : t('登录', 'Sign in') }}
        </button>
      </form>
      <p class="auth-footer">
        <router-link :to="{ name: 'login-email', query: route.query }" class="link">{{ t('邮箱验证码登录', 'Sign in with email code') }}</router-link>
        · <router-link to="/forgot-password" class="link">{{ t('忘记密码', 'Forgot password') }}</router-link>
        · {{ t('没有账号？', 'New here? ') }}<router-link :to="registerRoute" class="link">{{ t('注册', 'Create account') }}</router-link>
      </p>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { useRouter, useRoute } from 'vue-router'
import { useAuthStore } from '@/stores/auth'
import { pickRedirectFromRoute } from '@/authPaths'
import { useMarketLocale } from '@/i18n/marketLocale'

const router = useRouter()
const route = useRoute()
const { t } = useMarketLocale()
const username = ref('')
const password = ref('')
const loading = ref(false)
const err = ref('')
const authStore = useAuthStore()
const registerRoute = computed(() => ({ name: 'register', query: route.query }))

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error || t('登录失败', 'Sign-in failed'))
}

async function doLogin() {
  loading.value = true
  err.value = ''
  try {
    await authStore.loginWithPassword(username.value, password.value)
    const dest = pickRedirectFromRoute(route)
    await router.replace(dest)
  } catch (e: unknown) {
    err.value = errorMessage(e)
  } finally {
    loading.value = false
  }
}
</script>
