import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, expect, it, vi } from 'vitest'
import QuoteImage from './QuoteImage.vue'

const render = vi.hoisted(() => vi.fn())
vi.mock('html2canvas', () => ({ default: render }))
afterEach(() => { vi.restoreAllMocks(); render.mockReset() })

const content = `## 小X给您的方案建议
**费用与预算（初步估算）**
- 项目预估总价（新购）约 13,500.24 元–24,000.55 元。
- 已有买断授权，扣除软件费后约 10,500.24 元–21,000.55 元。
**下一步**
## 系统配置清单
**标准基础系统**
- 轻量 ERP
### 配置明细
**系统 MOD**
- 仓储管理
**AI 员工**
- [Excel 读取员](/market/catalog/88)
- 制表员
- 核对员
**定制 MOD**
- 补货单
**待核实的业务能力**
- 人工确认与缺货登记
## 实施明细
不应导出的业务原文 MXE1-test
**已核实的商品标价**
- [Excel 读取员](/market/catalog/88) 0 元
`

it('saves the exact reply with full selection, unchanged prices and no public code', async () => {
  const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
  let text = ''
  render.mockImplementation(async (sheet: HTMLElement) => {
    text = sheet.textContent || ''
    return { toBlob: (done: BlobCallback) => done(new Blob(['png'])) }
  })
  const view = mount(QuoteImage, { props: { content } })
  await view.get('button').trigger('click')
  await vi.waitFor(() => expect(click).toHaveBeenCalledOnce())
  for (const line of ['13,500.24 元–24,000.55 元', '10,500.24 元–21,000.55 元', '轻量 ERP', '仓储管理', 'Excel 读取员', '核对员', '补货单', '人工确认与缺货登记', '授权后']) expect(text).toContain(line)
  expect(text).not.toMatch(/MXE1-|业务原文|market\/catalog/)
  view.unmount()
})

it('cancels a private download if the signed-in offer disappears during rendering', async () => {
  const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
  let finish!: BlobCallback
  render.mockResolvedValue({ toBlob: (done: BlobCallback) => { finish = done } })
  const issued = { order: 'order', price: 'CNY 123.45', code: 'private-code', expiry: 'today', rows: [] }
  const view = mount(QuoteImage, { props: { issued } })
  await view.get('button').trigger('click')
  await vi.waitFor(() => expect(finish).toBeDefined())
  expect(document.querySelector('.quote-paper')?.textContent).toContain(issued.code)
  view.unmount()
  finish(new Blob(['png']))
  await flushPromises()
  expect(click).not.toHaveBeenCalled()
  expect(document.querySelector('.quote-paper')).toBeNull()
})
