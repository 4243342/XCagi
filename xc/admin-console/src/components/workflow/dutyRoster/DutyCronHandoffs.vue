<script setup lang="ts">
import { onScopeDispose, ref, watch } from 'vue'
import api from '@host/api/core'
import { useAgentTaskCenterStore } from '@host/stores/agentTaskCenter'
import { getAuthSessionEpoch } from '@host/utils/authSessionCache'
import { productReadAccountEpoch } from '@host/utils/productReadAccountScope'

type Order = {
  task_id: string
  params: {
    employee_id: string
    task: string
    input: {
      management_skill_id?: string
      management_source_ref: { job_run_id: number; scheduled_for: string }
    }
  }
}
const path = '/api/xcmax/market-proxy/admin/duty-graph/handoffs'
const props = defineProps<{ employeeId?: string }>()
const center = useAgentTaskCenterStore()
const records = ref<number[]>([])
const selected = ref<number>()
const order = ref<Order>()
const message = ref('')
const busy = ref(false)
const ready = ref(false)
const refused = ref(false)
const expanded = ref(false)
const more = ref(false)
const read = { retry: false, quiet: true, authRetried: true }
let epoch = 0

function reset() {
  epoch++
  busy.value = ready.value = refused.value = expanded.value = more.value = false
  order.value = selected.value = undefined
  records.value = []
  message.value = ''
}
watch([() => props.employeeId, productReadAccountEpoch, getAuthSessionEpoch], reset, { flush: 'sync' })
onScopeDispose(reset)

async function list(append = false) {
  if (busy.value) return
  if (!append) reset()
  const start = epoch
  expanded.value = busy.value = true
  message.value = ''
  try {
    const page = await api.get<{ kind: string; records: number[] }>(path, {
      kind: 'cron', ...(props.employeeId ? { employee_id: props.employeeId } : {}), limit: 30, before_id: records.value.at(-1),
    }, read)
    if (start !== epoch) return
    if (page.kind !== 'cron' || !Array.isArray(page.records)
      || !page.records.every(id => Number.isSafeInteger(id) && id > 0)) throw new Error()
    records.value.push(...page.records)
    more.value = page.records.length === 30
    if (!records.value.length) message.value = '当前没有待交接的定时回执。'
  } catch {
    if (start === epoch) message.value = '暂时无法读取定时回执，请检查管理端连接。'
  } finally {
    if (start === epoch) busy.value = false
  }
}

async function preview() {
  const id = selected.value
  if (busy.value || !id) return
  const start = epoch
  busy.value = true
  order.value = undefined
  ready.value = refused.value = false
  message.value = ''
  try {
    const detail = await api.get<{ original_order?: Order; can_accept?: boolean }>(path + '/cron/' + id, {}, read)
    if (start !== epoch) return
    const item = detail.original_order
    if (!item?.task_id || (props.employeeId && item.params.employee_id !== props.employeeId)
      || item.params.input.management_source_ref.job_run_id !== id) {
      message.value = '原回执需要核对或审批，暂不能直接派工。'
      return
    }
    order.value = item
    if (detail.can_accept !== true) {
      refused.value = true
      message.value = '当前账号只能预览，请使用获准派工的平台管理员账号。'
      return
    }
    // Market receipts remain deferred. Check for prior host admission on reopen.
    try {
      await api.get('/api/agent/tasks/' + encodeURIComponent(item.task_id), {}, read)
      if (start === epoch) message.value = '已有原任务，请核对执行结果。'
    } catch (error) {
      if (start !== epoch) return
      if ((error as { status?: number }).status === 404) ready.value = true
      else message.value = '无法确认原任务状态，请稍后重新读取。'
    }
  } catch {
    if (start === epoch) message.value = '读取原回执失败，请刷新。'
  } finally {
    if (start === epoch) busy.value = false
  }
}

async function submit() {
  if (!ready.value || busy.value || !order.value) return
  const start = epoch
  busy.value = true
  ready.value = false
  try {
    const result = await api.post<{ success: boolean; data?: { run_id?: string } }>(
      '/api/agent/tasks', order.value, read,
    )
    if (start !== epoch) return
    if (!result.success || !result.data?.run_id) throw new Error()
    message.value = '小 X 已受理，请在原任务查看审批和结果。'
  } catch (error) {
    if (start !== epoch) return
    const status = (error as { status?: number }).status
    if (status === 401 || status === 403 || status === 422) {
      refused.value = true
      message.value = status === 403 ? '接单被拒绝，请核对当前账号的管理主机派工权限。'
        : status === 401 ? '登录已失效，请重新登录后读取回执。'
          : '原始回执格式无效，请核对来源。'
      return
    }
    message.value = status === 409 ? '回执已变化或有人接单，请核对原任务。'
      : '未确认受理，请核对原任务，勿重复派工。'
  } finally {
    if (start === epoch) busy.value = false
  }
}
</script>

<template>
  <section class="handoffs" aria-label="定时任务交接">
    <button class="dg-btn dg-btn--outline" :disabled="busy" @click="list()">
      {{ expanded ? '刷新定时回执' : '查看定时交接' }}
    </button>
    <template v-if="expanded">
      <select v-if="records.length" v-model="selected" aria-label="定时回执" :disabled="busy" @change="preview">
        <option disabled :value="undefined">选择原始回执</option>
        <option v-for="id in records" :key="id" :value="id">#{{ id }}</option>
      </select>
      <button v-if="more" class="dg-btn dg-btn--ghost" :disabled="busy" @click="list(true)">更早</button>
      <button class="dg-btn dg-btn--ghost" :disabled="busy" @click="reset">收起</button>
      <p v-if="order">
        {{ order.params.input.management_source_ref.scheduled_for }} · {{ order.params.employee_id }}
        {{ order.params.input.management_skill_id }} · {{ order.task_id }}<br>{{ order.params.task }}
      </p>
      <button v-if="ready" class="dg-btn dg-btn--outline" :disabled="busy" @click="submit">交给小 X</button>
      <button v-if="order && !ready && !refused" class="dg-btn dg-btn--outline" :disabled="busy"
        @click="center.openTask(order.task_id)">核对原任务</button>
      <span role="status">{{ busy ? '处理中…' : message }}</span>
    </template>
  </section>
</template>

<style scoped>
.handoffs { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; padding: 4px 16px;
  font-size: 13px; flex: none; max-height: 35vh; overflow: auto; }
.handoffs p { flex-basis: 100%; margin: 0; white-space: pre-line; overflow-wrap: anywhere; line-height: 1.6; }
</style>
