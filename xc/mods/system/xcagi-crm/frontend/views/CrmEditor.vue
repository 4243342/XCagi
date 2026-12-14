<script setup>
import { computed, reactive, ref } from 'vue'
import CrmRecordPicker from './CrmRecordPicker.vue'
import { formRequestId, sections, stages, useCrmApi } from '../workspace'
const { write } = useCrmApi()

const props = defineProps({
  action: { type: String, required: true },
  resource: { type: String, required: true },
  row: { type: Object, default: () => ({}) },
  related: { type: Object, default: null },
  canQuote: Boolean,
  createFollowup: { type: Function, required: true },
  previousQuote: { type: Object, default: null },
})
const emit = defineEmits(['saved', 'cancel'])
const taskLabels = { convert: '转为客户与商机', stage: '更新销售阶段', quote: '创建 ERP 报价' }
const title = computed(() => taskLabels[props.action] || (props.action === 'edit' ? '编辑' : '新增') + sections[props.resource].singular)
const mode = ref('new')
const parentType = ref('customers')
const parentId = ref()
const values = reactive({
  customer_name: props.row.company || props.row.name || '',
  opportunity_name: props.row.name || '', currency: props.previousQuote?.currency || 'CNY',
  stage: '', next_at: '', next_action: '',
  ...(props.action === 'edit' ? props.row : {}),
})
const fields = {
  leads: [['name', '线索名称', 'text', true], ['company', '公司'], ['contact_name', '联系人'], ['phone', '联系电话', 'tel'], ['source', '来源']],
  customers: [['customer_name', '客户名称', 'text', true], ['contact_person', '主联系人'], ['contact_phone', '联系电话', 'tel'], ['contact_address', '地址']],
  contacts: [['name', '姓名', 'text', true], ['title', '职务'], ['phone', '联系电话', 'tel'], ['email', '邮箱', 'email']],
  opportunities: [['name', '商机名称', 'text', true], ['amount', '预计金额', 'number']],
}
const keyByResource = { customers: 'customer_id', opportunities: 'opportunity_id', leads: 'lead_id' }
const needsParent = computed(() => props.action === 'create' && ['contacts','opportunities','followups'].includes(props.resource))
const item = () => ({ product_name: '', quantity: 1, unit_price: '', unit: '' })
const items = reactive(props.previousQuote?.items?.length
  ? props.previousQuote.items.map(line => ({ product_name: line.product_name, quantity: line.quantity, unit_price: line.unit_price, unit: line.unit || '' }))
  : [item()])
const total = computed(() => items.reduce((v, line) => v + (Number(line.quantity) || 0) * (Number(line.unit_price) || 0), 0))
const stageOptions = computed(() => {
  const all = Object.keys(stages)
  const choices = all.slice(all.indexOf(props.row.stage) + 1)
  return props.row.quote_id ? choices.filter(key => key !== 'won' && (key !== 'lost' || props.canQuote)) : choices
})
const requestId = formRequestId()
const busy = ref(false)
const unconfirmed = ref(false)
const error = ref('')

async function save() {
  if (busy.value || unconfirmed.value) return
  busy.value = true
  error.value = ''
  try {
    const { action, resource, row, related } = props
    let path = '/' + resource
    let body = {}
    if (action === 'convert') {
      path = '/leads/' + row.id + '/convert'
      body.opportunity_name = values.opportunity_name.trim()
      if (mode.value === 'existing') {
        if (!parentId.value) throw Error('请选择已有客户')
        body.customer_id = parentId.value
      } else body.customer_name = values.customer_name.trim()
    } else if (action === 'stage') {
      path = '/opportunities/' + row.id + '/stage'
      body.stage = values.stage
    } else if (action === 'quote') {
      path = '/opportunities/' + row.id + '/quote'
      body = { currency: values.currency, items: items.map(line => ({ ...line })) }
      if (props.previousQuote) body.base_version = props.previousQuote.version
    } else {
      for (const [key] of fields[resource] || []) {
        const value = values[key]
        if (action === 'edit' || (value != null && value !== '')) body[key] = typeof value === 'string' ? value.trim() : value
      }
      if (needsParent.value) {
        const id = related?.id || parentId.value
        if (!id) throw Error('请选择关联记录')
        body[keyByResource[related?.resource || parentType.value]] = id
      }
      if (resource === 'followups') {
        body.content = values.content.trim()
        if (values.next_at) body.next_at = new Date(values.next_at).toISOString()
        if (values.next_action) body.next_action = values.next_action.trim()
      }
    }
    if (action === 'create') body.request_id = requestId
    if (action === 'edit') {
      path += '/' + row.id
      body.expected_version = row.version
    }
    const response = resource === 'followups' && action === 'create'
      ? await props.createFollowup(body)
      : await write(path, body, action === 'edit' ? 'PATCH' : 'POST')
    emit('saved', response.data)
  } catch (e) {
    unconfirmed.value = e.unconfirmed === true
    error.value = e.message || '保存失败，请重试'
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <section class="editor" aria-labelledby="crm-editor-title">
    <header><h3 id="crm-editor-title">{{ title }}</h3><span v-if="row.id">{{ row.name || row.customer_name }} · #{{ row.id }}</span></header>
    <form @submit.prevent="save">
      <fieldset :disabled="busy">
        <template v-if="['create', 'edit'].includes(action)">
          <p v-if="needsParent && related">关联{{ sections[related.resource].singular }} · {{ related.name }}（#{{ related.id }}）</p>
          <template v-else-if="needsParent">
            <label v-if="resource === 'followups'">关联对象
              <select v-model="parentType"><option value="customers">客户</option><option value="opportunities">商机</option><option value="leads">线索</option></select>
            </label>
            <CrmRecordPicker v-model="parentId" :resource="parentType" />
          </template>
          <div class="field-grid">
            <label v-for="[key, caption, type = 'text', required] in fields[resource]" :key="key">
              {{ caption }}{{ required ? ' *' : '' }}
              <input v-model="values[key]" :type="type" :required="required" :min="type === 'number' ? 0 : undefined" :step="type === 'number' ? '0.01' : undefined" maxlength="250">
            </label>
          </div>
          <template v-if="resource === 'followups'">
            <label>沟通内容 *<textarea v-model="values.content" required rows="3" maxlength="4000"></textarea></label>
            <div class="field-grid">
              <label>下一步行动<input v-model="values.next_action" maxlength="250" :required="!!values.next_at"></label>
              <label>待办时间<input v-model="values.next_at" type="datetime-local" :required="!!values.next_action"></label>
            </div>
          </template>
        </template>
        <template v-else-if="action === 'convert'">
          <label>客户归属<select v-model="mode"><option value="new">创建或匹配同名客户</option><option value="existing">选择已有客户</option></select></label>
          <label v-if="mode === 'new'">客户名称 *<input v-model="values.customer_name" required maxlength="200"></label>
          <CrmRecordPicker v-else v-model="parentId" resource="customers" />
          <label>商机名称 *<input v-model="values.opportunity_name" required maxlength="200"></label>
        </template>
        <label v-else-if="action === 'stage'">下一阶段
          <select v-model="values.stage" required><option disabled value="">选择阶段</option><option v-for="key in stageOptions" :key="key" :value="key">{{ stages[key] }}</option></select>
        </label>
        <template v-else-if="action === 'quote'">
          <p v-if="previousQuote">基于 V{{ previousQuote.version }} 新建报价版本</p>
          <label>币种<select v-model="values.currency"><option>CNY</option><option>USD</option><option>EUR</option></select></label>
          <div v-for="(line, index) in items" :key="index" class="quote-line">
            <label>品名 *<input v-model="line.product_name" required maxlength="200"></label>
            <label>数量 *<input v-model.number="line.quantity" type="number" step="any" min="0.000001" required></label>
            <label>单价 *<input v-model.number="line.unit_price" type="number" step="0.01" min="0" required></label>
            <label>单位<input v-model="line.unit" maxlength="20"></label>
            <button v-if="items.length > 1" type="button" @click="items.splice(index, 1)">移除明细</button>
          </div>
          <div class="inline-controls"><button type="button" @click="items.push(item())">添加明细</button><strong>合计 {{ values.currency }} {{ total.toFixed(2) }}</strong></div>
        </template>
        <p v-if="error" class="error" role="alert">{{ error }}</p>
        <div class="editor-actions"><button class="primary" type="submit" :disabled="unconfirmed">{{ busy ? '正在保存…' : '保存' }}</button><button type="button" @click="emit('cancel')">取消</button></div>
      </fieldset>
    </form>
  </section>
</template>
