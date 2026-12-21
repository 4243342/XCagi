<template>
  <div class="auth-page signup-page">
    <div class="auth-card">
      <h2>创建 XCAGI 账号</h2>
      <p class="auth-intro">注册后继续当前购买或免费体验。</p>
      <div v-if="err" role="alert" class="flash flash-err">{{ err }}</div>
      <form @submit.prevent="doRegister">
        <button v-if="!generated" type="button" class="btn generate" :disabled="loading || !!username || !!password" @click="generate">自动生成账号和初始密码</button>
        <p v-else class="generated-note" role="status">请先保存账号和初始密码，关闭页面后不再显示。</p>
        <div class="form-group">
          <label for="register-username">用户名</label>
          <input id="register-username" class="input" v-model="username" required minlength="2" maxlength="64" autocomplete="username" />
        </div>
        <div class="form-group">
          <label for="register-email">邮箱（选填）</label>
          <p id="register-email-hint" class="field-hint">可不填；填写后可使用邮箱登录和找回密码。</p>
          <input id="register-email" aria-describedby="register-email-hint"
            class="input"
            type="email"
            v-model="email"
            autocomplete="email"
            placeholder="name@example.com"
          />
        </div>
        <div v-if="emailTrimmed" class="form-group form-group-code">
          <label for="register-code">邮箱验证码（填写邮箱后必填）</label>
          <div class="code-row">
            <input id="register-code"
              class="input input-code"
              v-model="verificationCode"
              required
              maxlength="8"
              autocomplete="one-time-code"
              placeholder="6 位数字"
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
          <div class="password-label"><label for="register-password">密码</label><button v-if="generated" type="button" class="link reveal" @click="reveal = !reveal">{{ reveal ? '隐藏密码' : '查看初始密码' }}</button></div>
          <input id="register-password" class="input" :type="reveal ? 'text' : 'password'"  v-model="password" required minlength="6" autocomplete="new-password" />
        </div>
        <button type="submit" class="btn btn-primary-solid btn-block" :disabled="loading">
          {{ loading ? '注册中...' : '注册' }}
        </button>
      </form>
      <p class="auth-footer">
        已有账号？<router-link :to="loginRoute" class="link">登录</router-link>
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

const router = useRouter()
const route = useRoute()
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
  if (sendCodeLoading.value) return '发送中…'
  if (cooldown.value > 0) return `${cooldown.value}s 后可重新获取`
  return '获取验证码'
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
