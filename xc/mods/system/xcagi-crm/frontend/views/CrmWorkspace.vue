<script setup>
import { computed, onMounted, ref } from 'vue'
import { activeOpportunity, cell, sections, useCrmApi } from '../workspace'
import CrmEditor from './CrmEditor.vue'
import QuoteHistory from './QuoteHistory.vue'
const { read, write } = useCrmApi()

const tab = ref('leads')
const activeSection = computed(() => sections[tab.value])
const stats = ref({})
const permissions = ref({})
const metrics = [
  ['leads', '销售线索'], ['customers', '客户'], ['contacts', '联系人'],
  ['open_opportunities', '进行中商机'], ['won_opportunities', '已赢单'], ['due_followups', '到期跟进'],
]
const term = ref('')
const searchTerm = ref('')
const page = ref(1)
const size = 20
const scope = ref(null)
const rows = ref([])
const total = ref(0)
const pending = ref(false)
const notice = ref('')
const error = ref('')
const editor = ref(null)
const history = ref(null)
const completing = ref(null)
const savingFollowup = ref(false)

// Keep the pending write visible to navigation even if the editor is replaced.
async function createFollowup(body) {
  if (savingFollowup.value) throw Error('正在保存跟进，请稍候。')
  savingFollowup.value = true
  let timer
  try {
    return await Promise.race([
      write('/followups', body),
      new Promise((_, reject) => {
        timer = setTimeout(() => reject(Object.assign(
          Error('跟进保存结果待核对，请查看跟进记录，勿重复提交。'),
          { unconfirmed: true },
        )), 15000)
      }),
    ])
  } finally {
    clearTimeout(timer)
    savingFollowup.value = false
  }
}

let seq = 0
const foreignKey = { leads: 'lead_id', customers: 'customer_id', opportunities: 'opportunity_id' }

async function load() {
  const key = ++seq
  pending.value = true
  rows.value = []; total.value = 0; error.value = ''
  const params = { page: page.value, per_page: size, q: searchTerm.value }
  if (scope.value) params[foreignKey[scope.value.resource]] = scope.value.id
  try {
    const [counts, list] = await Promise.all([read('/summary'), read('/' + tab.value, params)])
    if (key !== seq) return
    stats.value = counts.data
    permissions.value = counts.permissions
    rows.value = list.data
    total.value = list.total
  } catch (e) {
    if (key === seq) { error.value = e.message || '读取失败'; stats.value = {}; permissions.value = {} }
  } finally {
    if (key === seq) pending.value = false
  }
}
function go(resource, filter = null) {
  editor.value = null; history.value = null; scope.value = filter
  tab.value = resource; page.value = 1; term.value = ''; searchTerm.value = ''
  notice.value = ''
  load()
}
function search() {
  page.value = 1; searchTerm.value = term.value.trim(); load()
}
function move(by) { page.value += by; load() }
function context(resource, row) {
  return { resource, id: row.id, name: row.customer_name || row.name }
}
let formId = 0
function openForm(action, resource, row = {}, related = null, previousQuote = null) {
  history.value = null
  editor.value = { action, resource, row, related, previousQuote, key: ++formId }
  notice.value = ''; error.value = ''
}
function showQuotes(row) { editor.value = null; history.value = row; notice.value = '' }
async function saved(result) {
  if (!editor.value) return
  const { action, resource } = editor.value
  editor.value = null
  if (action === 'convert') {
    go('opportunities', context('customers', result.customer))
    notice.value = '已转化为客户「' + result.customer.customer_name + '」和商机「' + result.opportunity.name + '」。'
  } else {
    if (action === 'quote') {
      history.value = result.opportunity
      notice.value = 'ERP 报价已保存 · ' + result.quote.order_no
    } else notice.value = action === 'stage' ? '销售阶段已更新。' : sections[resource].singular + '已保存。'
    load()
  }
}
function confirmed(result) {
  history.value = null
  notice.value = '已确认 ERP 单 ' + result.quote.order_no + '，商机已赢单。'
  load()
}
async function complete(row) {
  if (completing.value) return
  completing.value = row.id
  try {
    await write('/followups/' + row.id + '/complete', {})
    notice.value = '跟进待办已完成。'
    load()
  } catch (e) { error.value = e.message }
  finally { completing.value = null }
}
onMounted(load)
</script>

<template>
  <main class="crm-workspace">
    <header class="workspace-header"><div><h1>CRM 客户工作台</h1></div>
      <button :disabled="pending" @click="load">刷新数据</button>
    </header>
    <dl class="metrics" aria-label="销售概览"><div v-for="[key, caption] in metrics" :key="key"><dt>{{ caption }}</dt><dd>{{ stats[key] ?? '—' }}</dd></div></dl>
    <nav class="tabs" aria-label="CRM 业务"><button v-for="(section, key) in sections" :key="key" :disabled="key === 'followups' && savingFollowup" :aria-current="tab === key ? 'page' : undefined" @click="go(key)">{{ section.label }}</button></nav>
    <section class="records">
      <header><div><h2>{{ activeSection.label }}</h2><p v-if="scope">{{ sections[scope.resource].singular }} · {{ scope.name }}（#{{ scope.id }}）<button class="link" @click="go(tab)">显示全部</button></p></div>
        <button v-if="permissions.edit" class="primary" @click="openForm('create', tab, {}, scope)">新增{{ activeSection.singular }}</button>
      </header>
      <form class="search" @submit.prevent="search"><input v-model="term" type="search" :aria-label="'搜索' + activeSection.label" :placeholder="'搜索' + activeSection.label"><button>搜索</button></form>
      <p v-if="notice" role="status" class="notice">{{ notice }}</p>
      <p v-if="error" role="alert" class="error">{{ error }} <button @click="load">重新读取</button></p>
      <CrmEditor v-if="editor" :create-followup="createFollowup" v-bind="editor" :key="editor.key" :can-quote="permissions.quote" @saved="saved" @cancel="editor = null" />
      <QuoteHistory v-if="history" :row="history" :can-quote="permissions.quote" @close="history = null" @confirmed="confirmed" @revise="quote => openForm('quote', 'opportunities', history, null, quote)" />
      <p v-if="pending" class="empty" aria-live="polite">正在读取…</p>
      <div v-else-if="rows.length" class="table-scroll">
        <table><thead><tr><th v-for="[key, caption] in activeSection.columns" :key="key">{{ caption }}</th><th>操作</th></tr></thead>
          <tbody><tr v-for="row in rows" :key="row.id">
            <td v-for="[key] in activeSection.columns" :key="key">{{ cell(row, key) }}</td>
            <td class="row-actions">
              <button v-if="permissions.edit && (['customers','contacts'].includes(tab) || (tab === 'leads' && row.status !== 'converted') || (tab === 'opportunities' && activeOpportunity(row)))" @click="openForm('edit', tab, row)">编辑</button>
              <template v-if="tab === 'leads'">
                <button v-if="permissions.edit && row.status !== 'converted'" @click="openForm('convert', tab, row)">转化</button>
                <button v-if="permissions.edit" :disabled="savingFollowup" @click="openForm('create', 'followups', {}, context(tab, row))">记跟进</button>
                <button :disabled="savingFollowup" @click="go('followups', context(tab, row))">跟进记录</button>
              </template>
              <template v-else-if="tab === 'customers'">
                <button @click="go('contacts', context(tab, row))">联系人</button><button @click="go('opportunities', context(tab, row))">商机</button><button :disabled="savingFollowup" @click="go('followups', context(tab, row))">跟进记录</button>
              </template>
              <template v-else-if="tab === 'opportunities'">
                <button v-if="permissions.edit && activeOpportunity(row) && (row.stage !== 'proposal' || !row.quote_id || permissions.quote)" @click="openForm('stage', tab, row)">改阶段</button>
                <button v-if="permissions.quote && !row.quote_id && activeOpportunity(row)" @click="openForm('quote', tab, row)">创建报价</button>
                <button v-if="row.quote_id" @click="showQuotes(row)">报价版本</button>
                <button v-if="permissions.edit" :disabled="savingFollowup" @click="openForm('create', 'followups', {}, context(tab, row))">记跟进</button>
                <button :disabled="savingFollowup" @click="go('followups', context(tab, row))">跟进记录</button>
              </template>
              <button v-else-if="tab === 'followups' && permissions.edit && row.next_at && !row.completed_at" :disabled="!!completing" @click="complete(row)">完成待办</button>
              <span v-else-if="tab === 'followups'">—</span>
            </td>
          </tr></tbody>
        </table>
      </div>
      <p v-else-if="!error" class="empty">{{ searchTerm || scope ? '没有符合条件的记录。' : '暂无' + activeSection.label + '。' }}</p>
      <footer v-if="total" class="pagination"><span>共 {{ total }} 条 · 第 {{ page }} / {{ Math.ceil(total / size) }} 页</span><button :disabled="page === 1 || pending" @click="move(-1)">上一页</button><button :disabled="page * size >= total || pending" @click="move(1)">下一页</button></footer>
    </section>
  </main>
</template>
