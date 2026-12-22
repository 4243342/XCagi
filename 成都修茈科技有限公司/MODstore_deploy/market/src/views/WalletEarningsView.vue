<script setup lang="ts">
import { ref, watch } from 'vue'
import { wallet } from '../api/wallet'
import { useAuthStore } from '../stores/auth'

const auth = useAuthStore()
const result = ref<Awaited<ReturnType<typeof wallet.authorEarnings>>>()
const error = ref('')
const status: Record<string, string> = { pending: '待结算', settled: '已结算', withdrawn: '已提现', refunded: '已退款', reversed: '已冲回' }
const money = (amount: number | string) => amount != null && String(amount).trim() && Number.isFinite(+amount) ? '¥' + Number(amount).toFixed(2) : '金额待核对'
let sequence = 0
let page = 1
async function load(next: number) {
  const request = ++sequence, owner = auth.user?.id
  result.value = undefined
  page = next
  error.value = ''
  if (!owner) return
  try {
    const data = await wallet.authorEarnings(page)
    if (request !== sequence) return
    if (!data.ok || !Array.isArray(data.items) || data.items.some(row => row.author_id !== owner)) throw new Error()
    result.value = data
  } catch {
    if (request === sequence) error.value = '分成记录暂时无法加载，请重试。'
  }
}
watch(() => auth.user?.id, () => load(1), { immediate: true, flush: 'sync' })
</script>

<template>
  <section class="card">
    <div class="finance-panel-head">
      <h1 class="page-title" style="margin:0">上架分成</h1>
      <button class="btn btn-ghost" type="button" :disabled="!result && !error" @click="load(page)">{{ error ? '重试' : '刷新' }}</button>
    </div>
    <p v-if="!auth.user" role="status">请登录发布账号查看分成。</p>
    <p v-else-if="error" role="alert">{{ error }}</p>
    <template v-else-if="result">
      <strong>待结算 {{ money(result.pending_net) }}</strong>
      <p class="recharge-intro" style="color:var(--color-text-secondary)">组件和 AI 员工审核上架后，付费成交的分成会记在这里。待结算金额尚未到账。</p>
      <div v-if="!result.total" class="empty-state">暂无分成记录</div>
      <div v-else class="finance-list">
        <article v-for="row in result.items" :key="row.id" class="finance-row finance-row--static">
          <span><strong>实付 {{ money(row.gross) }}</strong><small>订单 {{ row.order_id }}</small>
            <small>{{ row.item_id ? '商品 #' + row.item_id : '历史商品' }}{{ row.created_at ? " · " + row.created_at.slice(0, 10) + " UTC" : "" }}</small></span>
          <span class="finance-row-side"><b>分成 {{ money(row.net) }}</b><small>{{ status[row.status] || '状态待核对' }}</small></span>
        </article>
      </div>
      <div v-if="result.total > result.page_size" class="tx-more-wrap">
        <button class="btn btn-ghost" :disabled="page <= 1" @click="load(page - 1)">上一页</button>
        {{ page }} / {{ Math.ceil(result.total / result.page_size) }}
        <button class="btn btn-ghost" :disabled="page * result.page_size >= result.total" @click="load(page + 1)">下一页</button>
      </div>
    </template>
    <p v-else role="status">正在读取分成记录…</p>
  </section>
</template>

<style scoped src="./WalletView.css"></style>
