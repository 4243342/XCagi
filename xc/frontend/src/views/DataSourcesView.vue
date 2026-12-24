<template>
  <HostModBridgeView v-if="!localAdmin" mod-id="kellai" view="KellaiView" title="客来来" />
  <section v-else class="page-content admin-screen" aria-label="客来来">
    <header class="page-header">
      <h2>客来来</h2>
      <button class="btn" :disabled="loading" @click="readBinding">刷新绑定</button>
    </header>
    <ElCard shadow="never">
      <template #header>抖音 · 本机小X</template>
      <p v-if="loading" role="status">正在读取接待账号…</p>
      <p v-else-if="error" role="alert">{{ error }}</p>
      <ElDescriptions v-else :column="1">
        <ElDescriptionsItem label="接待账号">已绑定</ElDescriptionsItem>
        <ElDescriptionsItem label="本人主页">{{ hasProfile ? '已绑定' : '待核对' }}</ElDescriptionsItem>
        <ElDescriptionsItem label="仅聊天好友">{{ count }} 位</ElDescriptionsItem>
      </ElDescriptions>
      <p>在小X对话的「全渠道接待」中管理抖音与微信的好友和监听状态。企业客户消息请在企业工作台查看。</p>
      <RouterLink class="btn" :to="{ name: 'chat' }">打开小X对话</RouterLink>
    </ElCard>
  </section>
</template>

<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { ElCard, ElDescriptions, ElDescriptionsItem } from 'element-plus'
import { api } from '@/api/core'
import HostModBridgeView from '@/components/HostModBridgeView.vue'
import { isAdminConsoleSpa } from '@/utils/adminConsoleUrl'
import { resolveChatIdentity } from '@/utils/chatStorageKeys'

const localAdmin = isAdminConsoleSpa() && !!window.xcagiAdminControl
const loading = ref(localAdmin)
const error = ref('')
const hasProfile = ref(false)
const count = ref(0)
async function readBinding() {
  const identity = resolveChatIdentity()
  loading.value = true
  try {
    const data = await api.post<Record<string, string>>('/api/desktop/automation/reception', { action: 'open' }, { retry: false })
    if (identity !== resolveChatIdentity()) throw new Error('登录身份已更改，请刷新绑定。')
    if (data.error || !data.scope) throw new Error(data.error || '未取得接待绑定')
    const guests = JSON.parse(data.guests)
    if (!Array.isArray(guests)) throw new Error('无法读取聊天好友名单')
    count.value = guests.length
    hasProfile.value = !!data.profile
    error.value = ''
  } catch (e) {
    error.value = e instanceof Error ? e.message : '读取接待绑定失败'
  } finally {
    loading.value = false
  }
}
onMounted(() => { if (localAdmin) void readBinding() })
</script>
