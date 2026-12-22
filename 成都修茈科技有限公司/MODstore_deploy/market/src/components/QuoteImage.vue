<template>
  <button type="button" class="career-advisor-text-action" :disabled="busy" @click="save">
    {{ busy ? '生成中…' : issued ? '保存含邀请码的私有报价图' : '保存报价图' }}
  </button>
  <span v-if="failed" role="alert">报价图生成失败，请重试。</span>
  <Teleport v-if="busy" to="body">
    <div style="position:fixed;top:0;left:-10000px;pointer-events:none" aria-hidden="true">
      <div ref="paper" class="quote-paper">
        <div class="brand"><b>修茈科技　 /　 XCAGI</b><span>{{ issued ? '企业专属　请勿转发' : '小X　企业方案' }}</span></div>
        <div class="hero">
          <div>{{ issued ? '企业方案报价单' : amount ? amount[1] + ' · 约' : '企业方案预估单' }}</div>
          <strong>{{ amount?.[2] || price }}</strong>
          <div>{{ issued ? '原工单确认报价 · ' + issued.order : '以正式报价为准　·　上线后 AI 使用费另计' }}</div>
        </div>
        <div v-for="[name, rows] in groups" :key="name" class="row">
          <b>{{ name }}</b>
          <div><div v-for="(row, i) in rows" :key="i">{{ row }}</div></div>
        </div>
        <div class="invite">
          <b>企业邀请码</b>
          <div v-if="issued">{{ issued.code }}<br>有效至 {{ issued.expiry }}</div>
          <div v-else>确认报价并正式授权后，在「我的企业方案」领取</div>
        </div>
        <div class="brand"><b>xiu-ci.com</b><span>修茈科技 · 企业管理软件与 AI 数字员工</span></div>
      </div>
    </div>
  </Teleport>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref } from 'vue'

type PrivateQuote = { order: string; price: string; code: string; expiry: string; rows: [string, string[]][] }
const props = defineProps<{ content?: string; issued?: PrivateQuote }>()
const busy = ref(false)
const failed = ref(false)
const paper = ref<HTMLElement>()
const markdown = computed(() => (props.content || '').replace(/\r\n/g, '\n')
  .replace(/MXE1-[\w-]+/gi, '（已隐藏）')
  .replace(/\[([^\]]+)\]\(\/market\/catalog\/[^)]+\)/g, '$1')
  .replace(/\\([\\`*_{}[\]()<>#!|])/g, '$1'))
const estimate = computed(() => markdown.value.split('\n## 系统配置清单\n')[0]
  .split('**费用与预算（初步估算）**')[1]?.split('**下一步**')[0].split('\n')
  .filter(line => line.startsWith('- ') && !line.includes('展开「实施明细」')).map(line => line.slice(2)) || [])
const price = computed(() => props.issued?.price || estimate.value.find(line => /^(项目预估总价|软件与交付预估小计)/.test(line)) || '总价待核实')
const amount = computed(() => !props.issued && price.value.match(/^(.+（新购）)约 (.+?)。?$/) || null)
const groups = computed(() => {
  if (props.issued) return props.issued.rows
  const rows = new Map<string, string[]>()
  const config = markdown.value.split('\n## 系统配置清单\n')[1]?.split('\n## 实施明细\n')[0] || ''
  let heading = ''
  for (const line of config.split('\n')) {
    const title = line.match(/^\*\*(.+)\*\*$/)?.[1]
    if (title) { heading = title; rows.set(title, []) }
    else if (line.startsWith('- ')) rows.get(heading)?.push(line.slice(2))
  }
  const pending = rows.get('待核实的业务能力')
  if (pending?.length) rows.set('待核实的业务能力', [pending.join('、')])
  if (!rows.has('AI 员工')) rows.set('AI 员工', ['暂无已列明的岗位'])
  if (!rows.has('定制 MOD')) rows.set('定制 MOD', ['暂无已确认的定制模块'])
  const products = markdown.value.split('**已核实的商品标价**')[1]?.trim().split('\n\n')[0]
  if (products) rows.set('商品标价', products.split('\n').map(line => line.replace(/^- /, '')))
  rows.set('费用明细', estimate.value.filter(line => line !== price.value))
  const order = ['标准基础系统', '基础 MOD', '系统 MOD', '行业 MOD', 'AI 员工', '定制 MOD']
  const priority = (name: string) => order.includes(name) ? order.indexOf(name) : order.length
  return Array.from(rows).filter(([, items]) => items.length).sort(([a], [b]) => priority(a) - priority(b))
})

let active = true
onBeforeUnmount(() => { active = false })
async function save() {
  if (busy.value) return
  busy.value = true
  failed.value = false
  const source = props.issued ?? props.content
  try {
    const { default: render } = await import('html2canvas')
    await nextTick()
    if (!paper.value || !active) return
    const sheet = paper.value
    const scale = Math.min(2, 15000 / sheet.offsetHeight, Math.sqrt(15000000 / (sheet.offsetHeight * sheet.offsetWidth)))
    const canvas = await render(sheet, { scale, logging: false, backgroundColor: '#fff' })
    const blob = await new Promise<Blob | null>(resolve => canvas.toBlob(resolve, 'image/png'))
    if (!blob) throw new Error('PNG')
    if (!active || source !== (props.issued ?? props.content)) return
    const link = document.createElement('a')
    link.href = URL.createObjectURL(blob)
    link.download = props.issued ? '修茈科技-企业专属报价单.png' : '修茈科技-企业方案预估单.png'
    try { link.click() } finally { setTimeout(() => URL.revokeObjectURL(link.href), 30000) }
  } catch { failed.value = true } finally { busy.value = false }
}
</script>

<style scoped>
.quote-paper { width: 760px; box-sizing: border-box; padding: 0 36px; color: #163152; background: white; font: 18px/1.6 "PingFang SC","Microsoft YaHei",sans-serif; text-align: left; overflow-wrap: anywhere; white-space: normal; }
.brand, .row { display: flex; justify-content: space-between; align-items: baseline; }
.brand { padding: 24px 0; font-size: 16px; color: #476587; }
.brand b { font-size: 20px; color: #0c55b5; }
.hero { background: #114b9f; color: #e0eeff; padding: 22px 26px; border-radius: 14px; font-size: 16px; margin-bottom: 10px; }
.hero strong { display: block; font-size: 32px; color: white; margin: 5px 0; }
.row { border-bottom: 1px solid #dae4ef; padding: 15px 0; }
.row b { width: 145px; padding-right: 14px; box-sizing: border-box; color: #134f9a; }
.row > div { flex: 1; min-width: 0; }
.row > div > div + div { margin-top: 6px; }
.invite { margin-top: 20px; padding: 16px 22px; background: #edf5ff; color: #174680; border-radius: 12px; }
</style>
