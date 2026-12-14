<template>
  <section v-if="workflow" class="industry-handover">
    <h1>{{ workflow.title }}</h1>
    <p>{{ workflow.instructions }}</p>
    <p role="alert" v-if="error">{{ error }}</p>
    <form @submit.prevent="submitDispatch">
      <label>交接单号 <input v-model.trim="dispatch.code" required pattern="[A-Za-z0-9_\-]+" maxlength="64" /></label>
      <label>{{ workflow.subject }} <input v-model.trim="dispatch.subject" required maxlength="200" /></label>
      <label>{{ workflow.source }} <input v-model.trim="dispatch.source_ref" required maxlength="200" /></label>
      <label>{{ workflow.receiver }} <input v-model.trim="dispatch.receiver" required maxlength="200" /></label>
      <label>应交量 <input v-model="dispatch.expected" type="text" :inputmode="(modId === 'automotive-sales-service-industry' || modId === 'accessories-packaging-industry' || (modId === 'coating-industry' && dispatch.unit === '桶')) ? 'numeric' : 'decimal'" required /></label>
      <label>单位 <select v-model="dispatch.unit" required><option v-for="unit in workflow.units" :key="unit">{{ unit }}</option></select></label>
      <button :disabled="busy">登记交接</button>
    </form>
    <h2>交接单</h2>
    <form @submit.prevent="applyFilters">
      <label>{{ workflow.source }}（精确查询） <input v-model.trim="filters.source_ref" name="source_filter" maxlength="200" :disabled="busy" /></label>
      <label>{{ workflow.receiver }}（精确查询） <input v-model.trim="filters.receiver" name="receiver_filter" maxlength="200" :disabled="busy" /></label>
      <button :disabled="busy">查询交接</button>
      <button type="button" :disabled="busy" @click="resetFilters">清除条件</button>
    </form>
    <section v-if="sourceTotals && !busy && !error">
      <h3>原出货单全部已登记交接汇总（按单位）</h3>
      <p>原单号 {{ applied.source_ref }}<span v-if="applied.receiver">，经销商及收货点 {{ applied.receiver }}</span>。不受列表分页影响，不代表 ERP 原单核验或库存过账。</p>
      <p v-if="sourceTotals.length === 0">无匹配交接记录</p>
      <ul><li v-for="total in sourceTotals" :key="total.unit">
        {{ total.unit }}：{{ total.dispatch_count }} 笔交接，应交 {{ total.expected }}，验收 {{ total.accepted }}，差异 {{ total.rejected }}，待确认 {{ total.outstanding }}，{{ total.unresolved_receipts }} 笔差异待处置
      </li></ul>
    </section>
    <p v-if="!busy && !error && records.length === 0" role="status">未找到交接单</p>
    <ul><li v-for="row in records" :key="row.code">
      <button :disabled="busy" @click="open(row.code)">{{ row.code }} · {{ row.subject }}</button>
      {{ statuses[row.status] }}，待确认 {{ row.outstanding }} {{ row.unit }}
      <span v-if="row.unresolved_receipts">，{{ row.unresolved_receipts }} 笔差异待处置</span>
    </li></ul>
    <button v-if="next" :disabled="busy" @click="run(s => listing(s, true))">加载更多</button>
    <article v-if="detail" :key="detail.code">
      <h2>{{ detail.code }} · {{ detail.subject }}</h2>
      <p>{{ workflow.source }} {{ detail.source_ref }}，{{ workflow.receiver }} {{ detail.receiver }}</p>
      <p v-if="modId === 'pharma-medical-industry'" role="note">验收量仅表示实物点收，不代表资料真实性、质量放行或库存过账。当天到期按差异处理。</p>
      <p v-if="modId === 'automotive-sales-service-industry' && [detail.expected, detail.accepted, detail.rejected, detail.outstanding].some(value => !Number.isInteger(Number(value)))" role="note">历史车辆数量含小数，保留原凭证；新增回执前须核对原单据。</p>
      <p v-if="modId === 'coating-industry'" role="note">包装桶按整数点收；千克可保留三位小数。历史分数桶原凭证保留，新增回执前须核对原单据。签收登记不代表质量放行或库存过账。</p>
      <p v-if="modId === 'accessories-packaging-industry'" role="note">包材件、箱均按整数点收。历史分数原凭证保留，新增回执前须核对原单据。采购单号和验收凭证为登记索引，不代表库存过账或质量放行。</p>
      <p>应交 {{ detail.expected }}，验收 {{ detail.accepted }}，差异 {{ detail.rejected }}，待确认 {{ detail.outstanding }} {{ detail.unit }}</p>
      <p v-if="quantityReview" role="alert">
        {{ quantityReview }}请核对原单据，核对前不能新增回执。
      </p>
      <form v-if="!quantityReview && Number(detail.outstanding) > 0" @submit.prevent="submitReceipt">
        <label>回执编号 <input v-model.trim="receipt.code" required maxlength="64" pattern="[A-Za-z0-9_\-]+" /></label>
        <label>{{ workflow.evidence }} <input v-model.trim="receipt.evidence" required maxlength="200" /></label>
        <label>验收量 <input v-model="receipt.accepted" :inputmode="(modId === 'automotive-sales-service-industry' || modId === 'accessories-packaging-industry' || (modId === 'coating-industry' && detail.unit === '桶')) ? 'numeric' : 'decimal'" required /></label>
        <label>差异量 <input v-model="receipt.rejected" :inputmode="(modId === 'automotive-sales-service-industry' || modId === 'accessories-packaging-industry' || (modId === 'coating-industry' && detail.unit === '桶')) ? 'numeric' : 'decimal'" required /></label>
        <template v-if="modId === 'pharma-medical-industry' && Number(receipt.accepted)>0">
          <label>实物包装规格及批号 <input v-model.trim="receipt.label" maxlength="200" required /></label>
          <label>有效期 <input v-model="receipt.expiry" type="date" required /></label>
          <label>质量记录编号 <input v-model.trim="receipt.quality" maxlength="100" required /></label>
          <label>放行审核资料编号 <input v-model.trim="receipt.review" maxlength="100" required /></label>
          <label>追溯记录编号 <input v-model.trim="receipt.trace" maxlength="100" required /></label>
        </template>
        <label>差异原因 <input v-model.trim="receipt.reason" :required="Number(receipt.rejected)>0" maxlength="300" /></label>
        <button :disabled="busy">确认回执</button>
      </form>
      <ul><li v-for="entry in detail.receipts" :key="entry.code">
        <strong v-if="fractionalReceipts.has(entry.code)">数量待核对 · </strong>
        {{ entry.code }} · {{ entry.evidence }} · 验收 {{ entry.accepted }}，差异 {{ entry.rejected }} {{ detail.unit }} {{ entry.reason }} · {{ entry.recorded_at }} UTC
        <p v-if="entry.resolution">处置结果：{{ outcomes[entry.resolution.outcome] }} · {{ entry.resolution.evidence }} · {{ entry.resolution.note }} · {{ entry.resolution.recorded_at }} UTC</p>
        <form v-else-if="Number(entry.rejected) > 0" @submit.prevent="resolve(entry.code, $event)">
          <label>整笔差异处置结果
            <select name="outcome" required>
              <option value="">请选择</option>
              <option v-for="(label, key) in outcomes" :key="key" :value="key">{{ label }}</option>
            </select>
          </label>
          <label>处置凭证号 <input name="evidence" required maxlength="200" /></label>
          <label>处置说明 <input name="note" required maxlength="200" /></label>
          <button :disabled="busy">登记差异处置</button>
        </form>
      </li></ul>
    </article>
  </section>
  <div v-else-if="error">
    <p role="alert">{{ error }}</p>
    <button type="button" :disabled="busy" @click="run(s => listing(s))">重新读取交接单</button>
  </div>
  <p v-else-if="busy" role="status">正在读取交接单…</p>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { readWithDeadline } from '@/utils/readDeadline'
import { apiFetch } from '@/utils/apiBase'
import { productReadAccountEpoch } from '@/utils/productReadAccountScope'

type Workflow = {title: string; instructions: string; subject: string; source: string; receiver: string; evidence: string; units: string[]}
const outcomes = {replacement_received: '补交已签收', return_confirmed: '退回已确认', variance_agreed: '差异已协商确认'}
type Resolution = {outcome: keyof typeof outcomes; evidence: string; note: string; recorded_at: string}
type Entry = {code: string; evidence: string; accepted: string; rejected: string; reason: string; recorded_at: string; resolution: Resolution | null}
type Dispatch = {code: string; subject: string; source_ref: string; receiver: string; expected: string; unit: string}
type Row = Dispatch & {revision: number; accepted: string; rejected: string; outstanding: string; status: string; unresolved_receipts: number}
type Detail = Row & {receipts: Entry[]}
type SourceTotal = Pick<Row, 'unit' | 'expected' | 'accepted' | 'rejected' | 'outstanding' | 'unresolved_receipts'> & {dispatch_count: number}
const statuses: Record<string, string> = {open: '待交接', partial: '部分确认', accepted: '已全部验收', closed_with_discrepancy: '交接已结束，有差异'}
const props = defineProps<{ modId: string }>()
const workflow = ref<Workflow>()
const records = ref<Row[]>([])
const sourceTotals = ref<SourceTotal[]>()
const detail = ref<Detail>()
const countedPackaging = computed(() => props.modId === 'accessories-packaging-industry'
  || (props.modId === 'coating-industry' && detail.value?.unit === '桶'))
const fractionalReceipts = computed(() => {
  const codes = new Set<string>()
  if (countedPackaging.value) {
    for (const entry of detail.value?.receipts ?? []) {
      if (![entry.accepted, entry.rejected].every(value => Number.isInteger(Number(value)))) {
        codes.add(entry.code)
      }
    }
  }
  return codes
})
const quantityReview = computed(() => {
  if (!countedPackaging.value || !detail.value) return ''
  const count = fractionalReceipts.value.size
  const expected = Number.isInteger(Number(detail.value.expected)) ? '' : '应交量含小数。'
  return expected + (count ? `有 ${count} 笔历史回执含小数。` : '')
})
const next = ref('')
const busy = ref(false)
const error = ref('')
const emptyFilters = () => ({source_ref: '', receiver: ''})
const filters = ref(emptyFilters())
const applied = ref(emptyFilters())
const emptyDispatch = () => ({code: '', subject: '', source_ref: '', receiver: '', expected: '', unit: ''})
const emptyReceipt = () => ({code: '', evidence: '', accepted: '', rejected: '0', reason: '', label: '', expiry: '', quality: '', review: '', trace: ''})
const dispatch = ref(emptyDispatch())
const receipt = ref(emptyReceipt())
let active = new AbortController()
async function request<T>(suffix: string, scope: AbortSignal, body?: unknown): Promise<T> {
  scope.throwIfAborted()
  const controller = new AbortController()
  const cancel = () => controller.abort()
  scope.addEventListener('abort', cancel, {once: true})
  const message = body === undefined
    ? '读取交接单超时，请重新查询。'
    : '提交超时，结果待核对。请按原单号查询交接单和回执，系统不会自动重提。'
  try {
    const result = await readWithDeadline(
      signal => fetchData<T>(suffix, signal, body), 30_000, message, controller,
    )
    scope.throwIfAborted()
    return result
  } finally {
    scope.removeEventListener('abort', cancel)
  }
}
async function fetchData<T>(suffix: string, signal: AbortSignal, body?: unknown): Promise<T> {
  const res = await apiFetch('/api/mod/' + encodeURIComponent(props.modId) + '/handovers' + suffix, {
    signal, ...(body === undefined ? {} : {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)}),
  })
  if (!res.ok) {
    const problem = await res.json().catch(() => ({}))
    throw new Error(typeof problem.detail === 'string' ? problem.detail : '请求失败（' + res.status + '）')
  }
  const data = await res.json()
  signal.throwIfAborted()
  return data
}
async function run(action: (signal: AbortSignal) => Promise<void>) {
  if (busy.value) return
  const signal = active.signal
  busy.value = true
  error.value = ''
  try { await action(signal) }
  catch (problem) { if (!signal.aborted) error.value = problem instanceof Error ? problem.message : '操作失败' }
  finally { if (!signal.aborted) busy.value = false }
}
async function listing(signal: AbortSignal, more = false) {
  sourceTotals.value = undefined
  const params = new URLSearchParams()
  if (more) params.set('after', next.value)
  if (applied.value.source_ref) params.set('source_ref', applied.value.source_ref)
  if (applied.value.receiver) params.set('receiver', applied.value.receiver)
  const query = params.toString()
  const page = await request<{workflow: Workflow; records: Row[]; next_after: string | null; source_totals?: SourceTotal[]}>(query ? '?' + query : '', signal)
  workflow.value = page.workflow
  sourceTotals.value = page.source_totals
  records.value = more ? [...records.value, ...page.records] : page.records
  next.value = page.next_after || ''
  if (!dispatch.value.unit) dispatch.value.unit = page.workflow.units[0] || ''
}
function applyFilters() {
  if (busy.value) return
  applied.value = {...filters.value}
  records.value = []
  next.value = ''
  detail.value = undefined
  receipt.value = emptyReceipt()
  return run(s => listing(s))
}
function resetFilters() {
  filters.value = emptyFilters()
  return applyFilters()
}
async function select(code: string, signal: AbortSignal) {
  detail.value = await request<Detail>('/' + encodeURIComponent(code), signal)
}
function open(code: string) {
  if (busy.value) return
  receipt.value = emptyReceipt()
  return run(s => select(code, s))
}
function submitDispatch() {
  return run(async s => {
    const row = await request<Row>('', s, dispatch.value)
    dispatch.value = emptyDispatch()
    receipt.value = emptyReceipt()
    await listing(s)
    await select(row.code, s)
  })
}
function submitReceipt() {
  const row = detail.value
  if (!row || quantityReview.value) return
  return run(async s => {
    const {label, expiry, quality, review, trace, ...body} = receipt.value
    if (props.modId === 'pharma-medical-industry' && Number(body.accepted)>0) {
      body.reason = 'MD1|' + JSON.stringify([label, expiry, quality, review, trace, body.reason])
      if (Array.from(body.reason).length > 300) throw new Error('点收资料合计超过300字符，请使用原资料短编号')
    }
    await request('/' + encodeURIComponent(row.code) + '/receipts', s, {...body, revision: row.revision})
    receipt.value = emptyReceipt()
    await select(row.code, s)
    await listing(s)
  })
}
function resolve(receiptCode: string, event: Event) {
  const row = detail.value
  if (!row || !(event.currentTarget instanceof HTMLFormElement)) return
  const body = Object.fromEntries(new FormData(event.currentTarget))
  return run(async s => {
    await request('/' + encodeURIComponent(row.code) + '/receipts/' + encodeURIComponent(receiptCode) + '/resolution', s, body)
    await select(row.code, s)
    await listing(s)
  })
}
watch([() => props.modId, productReadAccountEpoch], (_, __, cleanup) => {
  busy.value = false
  active = new AbortController()
  const scoped = active
  cleanup(() => scoped.abort())
  workflow.value = undefined
  sourceTotals.value = undefined
  filters.value = emptyFilters()
  applied.value = emptyFilters()
  detail.value = undefined
  records.value = []
  next.value = ''
  dispatch.value = emptyDispatch()
  receipt.value = emptyReceipt()
  void run(s => listing(s))
}, { immediate: true, flush: 'sync' })
</script>

<style scoped>
.industry-handover { padding: 1.25rem; min-width: 0; }
form { display: flex; flex-wrap: wrap; align-items: end; gap: .75rem 1rem; margin: 1rem 0; }
label { display: grid; gap: .25rem; }
button, input, select { padding: .45rem .6rem; }
li { margin: .4rem 0; overflow-wrap: anywhere; }
article { border-top: 1px solid var(--xc-color-border); margin-top: 1rem; }
</style>
