import { flushPromises, mount } from '@vue/test-utils'
import { expect, it, vi } from 'vitest'
import { apiFetch } from '@/utils/apiBase'
import IndustryHandover from './IndustryHandover.vue'

vi.mock('@/utils/apiBase', () => ({ apiFetch: vi.fn() }))

it('records the disposition on the original discrepancy and reads it back', async () => {
  const modId = 'wholesale-distribution-industry'
  const base = '/api/mod/' + modId + '/handovers'
  const workflow = {title: '经销交付', units: ['件']}
  const row = {code: 'D-1', subject: '订单', unit: '件', expected: '3', accepted: '2',
    rejected: '1', outstanding: '0', status: 'closed_with_discrepancy', unresolved_receipts: 1}
  const receipt = {code: 'R-1', evidence: 'POD1', accepted: '2', rejected: '1', reason: '缺件',
    resolution: null, recorded_at: '2026-01-01'}
  const resolution = {outcome: 'replacement_received', evidence: 'POD2', note: '补交签收'}
  const fetch = vi.mocked(apiFetch)
  const page = {workflow, records: [row], next_after: null}
  fetch.mockResolvedValueOnce(Response.json(page))
    .mockResolvedValueOnce(Response.json({...row, receipts: [receipt]}))
    .mockResolvedValueOnce(Response.json(row, {status: 201}))
    .mockResolvedValueOnce(Response.json({...row, unresolved_receipts: 0,
      receipts: [{...receipt, resolution: {...resolution, recorded_at: '2026-01-02'}}]}))
    .mockResolvedValueOnce(Response.json({...page, records: [{...row, unresolved_receipts: 0}]}))

  const wrapper = mount(IndustryHandover, {props: {modId}})
  try {
    await flushPromises()
    expect(wrapper.text()).toContain('1 笔差异待处置')
    await wrapper.get('li button').trigger('click')
    await flushPromises()
    const form = wrapper.get('article form')
    for (const [name, value] of Object.entries(resolution)) {
      await form.get(`[name="${name}"]`).setValue(value)
    }
    await form.trigger('submit')
    await flushPromises()
    expect(fetch.mock.calls[2][0]).toBe(base + '/D-1/receipts/R-1/resolution')
    expect(JSON.parse(fetch.mock.calls[2][1]!.body as string)).toEqual(resolution)
    expect(wrapper.get('article').text()).toContain('补交已签收 · POD2 · 补交签收')
    expect(wrapper.find('article form').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('笔差异待处置')
  } finally {
    wrapper.unmount()
  }
})


it('preserves exact applied filters while paging and clears them on reset', async () => {
  const modId = 'wholesale-distribution-industry'
  const base = '/api/mod/' + modId + '/handovers'
  const workflow = {title: '经销交付', source: 'ERP 出货单号', receiver: '经销商', units: ['件']}
  const row = {code: 'D-1', subject: '商品', unit: '件', status: 'open', outstanding: '3'}
  const page = {workflow, records: [row], next_after: null}
  const fetch = vi.mocked(apiFetch)
  fetch.mockClear()
  fetch.mockResolvedValueOnce(Response.json(page))
    .mockResolvedValueOnce(Response.json({...page, next_after: 'D-1'}))
    .mockResolvedValueOnce(Response.json({...page, records: [{...row, code: 'D-2'}]}))
    .mockResolvedValueOnce(Response.json(page))
  const wrapper = mount(IndustryHandover, {props: {modId}})
  try {
    await flushPromises()
    await wrapper.get('[name="source_filter"]').setValue('ERP/1')
    await wrapper.get('[name="receiver_filter"]').setValue('Dealer A')
    await wrapper.findAll('form')[1].trigger('submit')
    await flushPromises()
    expect(fetch.mock.calls[1][0]).toBe(base + '?source_ref=ERP%2F1&receiver=Dealer+A')
    await wrapper.get('[name="source_filter"]').setValue('unsubmitted')
    const more = wrapper.findAll('button').find(b => b.text() === '加载更多')!
    await more.trigger('click')
    await flushPromises()
    expect(fetch.mock.calls[2][0]).toBe(base + '?after=D-1&source_ref=ERP%2F1&receiver=Dealer+A')
    expect(wrapper.text()).toContain('D-2')
    await wrapper.get('button[type="button"]').trigger('click')
    await flushPromises()
    expect(fetch.mock.calls[3][0]).toBe(base)
    expect(wrapper.text()).not.toContain('D-2')
  } finally {
    wrapper.unmount()
  }
})

it.each(['桶', '千克'])('keeps coating receipt units independent of the new dispatch unit: %s', async (unit) => {
  const row = {code: 'C-1', subject: '涂料批次', unit, expected: unit === '桶' ? '10' : '10.015',
    accepted: '0', rejected: '0', outstanding: '10', status: 'open', revision: 1, receipts: []}
  const fetch = vi.mocked(apiFetch)
  fetch.mockReset()
  fetch.mockResolvedValueOnce(Response.json({workflow: {title: '涂料交接', units: ['桶', '千克']}, records: [row], next_after: null}))
    .mockResolvedValueOnce(Response.json(row))
    .mockResolvedValueOnce(Response.json({detail: '涂料验收量和差异量须分别为整数桶'}, {status: 422}))
  const wrapper = mount(IndustryHandover, {props: {modId: 'coating-industry'}})
  try {
    await flushPromises()
    await wrapper.get('li button').trigger('click')
    await flushPromises()
    expect(wrapper.get('article').text()).toContain('千克可保留三位小数')
    const dispatch = wrapper.findAll('form')[0]
    await dispatch.get('select').setValue(unit === '桶' ? '千克' : '桶')
    const receipt = wrapper.get('article form')
    const quantities = receipt.findAll('input[inputmode]')
    expect(dispatch.get('input[inputmode]').attributes('inputmode')).toBe(unit === '桶' ? 'decimal' : 'numeric')
    expect(quantities.map(input => input.attributes('inputmode'))).toEqual([unit === '桶' ? 'numeric' : 'decimal', unit === '桶' ? 'numeric' : 'decimal'])
    if (unit === '桶') {
      await receipt.findAll('input')[0].setValue('CR-1')
      await receipt.findAll('input')[1].setValue('POD-1')
      await quantities[0].setValue('1.5')
      await receipt.trigger('submit')
      await flushPromises()
      expect(wrapper.get('[role="alert"]').text()).toBe('涂料验收量和差异量须分别为整数桶')
      expect((quantities[0].element as HTMLInputElement).value).toBe('1.5')
      expect(wrapper.get('article').text()).toContain('C-1')
    }
  } finally { wrapper.unmount() }
})

const packaging = 'accessories-packaging-industry'
const packPage = {workflow: {title: '包材验收', units: ['件', '箱']}, records: [], next_after: null}

it.each(['件', '箱'])('keeps fractional %s input visible after a rejected receipt', async unit => {
  const row = {code: 'P1', unit, expected: '2', outstanding: '2', revision: 1, status: 'open'}
  vi.mocked(apiFetch).mockReset()
    .mockResolvedValueOnce(Response.json({...packPage, records: [row]}))
    .mockResolvedValueOnce(Response.json({...row, receipts: []}))
    .mockResolvedValueOnce(Response.json({detail: '验收量和差异量须分别为整数' + unit}, {status: 422}))
  const w = mount(IndustryHandover, {props: {modId: packaging}})
  try {
    await flushPromises()
    await w.get('li button').trigger('click')
    await flushPromises()
    await w.get('form select').setValue(unit)
    expect(w.get('form input[inputmode]').attributes('inputmode')).toBe('numeric')
    const form = w.get('article form')
    const quantities = form.findAll('input[inputmode]')
    expect(quantities.map(q => q.attributes('inputmode'))).toEqual(['numeric', 'numeric'])
    for (const input of quantities) await input.setValue('0.5')
    await form.trigger('submit')
    await flushPromises()
    expect(w.get('[role=alert]').text()).toContain('整数' + unit)
    expect(quantities.map(q => (q.element as HTMLInputElement).value)).toEqual(['0.5', '0.5'])
  } finally { w.unmount() }
})

it('allows a read-only retry after a stalled initial response body', async () => {
  vi.useFakeTimers()
  vi.mocked(apiFetch).mockReset().mockResolvedValueOnce({ok: true, json: () => new Promise(() => {})} as Response)
    .mockResolvedValueOnce(Response.json(packPage))
  const w = mount(IndustryHandover, {props: {modId: packaging}})
  try {
    await vi.advanceTimersByTimeAsync(30001)
    expect(w.get('[role=alert]').text()).toContain('超时')
    await w.get('button').trigger('click')
    await flushPromises()
    expect(w.get('h1').text()).toBe('包材验收')
  } finally { w.unmount(); vi.useRealTimers(); vi.mocked(apiFetch).mockReset() }
})

it('times out once, retains the original code and ignores a late write reply', async () => {
  vi.useFakeTimers()
  let finish!: (r: Response) => void
  const fetch = vi.mocked(apiFetch).mockReset().mockResolvedValueOnce(Response.json(packPage))
    .mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
  const w = mount(IndustryHandover, {props: {modId: packaging}})
  try {
    await flushPromises()
    const form = w.get('form')
    await form.get('input').setValue('ORIGINAL')
    await form.trigger('submit')
    await form.trigger('submit')
    await vi.advanceTimersByTimeAsync(30001)
    expect(w.get('[role=alert]').text()).toContain('原单号')
    expect(form.get('button').attributes('disabled')).toBeUndefined()
    finish(Response.json({code: 'ORIGINAL'}))
    await flushPromises()
    expect(fetch).toHaveBeenCalledTimes(2)
    expect((form.get('input').element as HTMLInputElement).value).toBe('ORIGINAL')
  } finally { w.unmount(); vi.useRealTimers(); fetch.mockReset() }
})

it('releases the busy state on module change and ignores the previous list', async () => {
  let finish!: (r: Response) => void
  const fetch = vi.mocked(apiFetch).mockReset()
    .mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
    .mockResolvedValueOnce(Response.json(packPage))
  const w = mount(IndustryHandover, {props: {modId: 'coating-industry'}})
  try {
    await w.setProps({modId: packaging})
    await flushPromises()
    expect(fetch.mock.calls[0][1]?.signal?.aborted).toBe(true)
    finish(Response.json({...packPage, workflow: {title: '涂料', units: ['桶']}}))
    await flushPromises()
    expect(w.get('h1').text()).toBe('包材验收')
    expect(w.get('button').attributes('disabled')).toBeUndefined()
  } finally { w.unmount(); fetch.mockReset() }
})

it.each([
  [packaging, '件'], [packaging, '箱'], ['coating-industry', '桶'],
])('identifies each fractional receipt even when the total is whole for %s %s', async (modId, unit) => {
  const row = {code: 'P1', unit, expected: '4', accepted: '1', rejected: '1', outstanding: '2',
    status: 'partial', revision: 3}
  const receipts = ['R1', 'R2'].map(code => ({code, evidence: '凭证' + code, accepted: '0.5',
    rejected: '0.5', reason: '原单差异', recorded_at: '2026-01-02', resolution: null}))
  const other = {...row, code: 'P2', expected: '4.000'}
  const fetch = vi.mocked(apiFetch).mockReset()
    .mockResolvedValueOnce(Response.json({...packPage, records: [row, other]}))
    .mockResolvedValueOnce(Response.json({...row, receipts}))
    .mockResolvedValueOnce(Response.json({...other, receipts: [{...receipts[0], accepted: '1.000', rejected: '1'}]}))
  const w = mount(IndustryHandover, {props: {modId}})
  try {
    await flushPromises()
    await w.get('li button').trigger('click')
    await flushPromises()
    const article = w.get('article')
    expect(article.get('[role=alert]').text()).toContain('2 笔')
    expect(article.text()).not.toContain('确认回执')
    for (const [i, entry] of article.findAll('li').entries()) {
      expect(entry.text()).toContain(receipts[i].evidence)
      expect(entry.text()).toContain('验收 0.5，差异 0.5')
      expect(entry.text()).toContain('数量待核对')
      expect(entry.get('button').text()).toBe('登记差异处置')
    }
    await w.findAll('section > ul > li button')[1].trigger('click')
    await flushPromises()
    expect(w.get('article').text()).toContain('确认回执')
    expect(w.get('article').text()).not.toContain('数量待核对')
    expect(fetch.mock.calls.every(([, init]) => !init?.method)).toBe(true)
  } finally { w.unmount() }
})

it.each(['件', '箱'])('flags a historical fractional dispatch without receipts for %s', async unit => {
  const row = {code: 'P3', unit, expected: '1.5', outstanding: '1.5', status: 'open', revision: 1}
  vi.mocked(apiFetch).mockReset()
    .mockResolvedValueOnce(Response.json({...packPage, records: [row]}))
    .mockResolvedValueOnce(Response.json({...row, receipts: []}))
  const w = mount(IndustryHandover, {props: {modId: packaging}})
  try {
    await flushPromises()
    await w.get('li button').trigger('click')
    await flushPromises()
    expect(w.get('article [role=alert]').text()).toContain('应交量')
    expect(w.get('article').text()).toContain('应交 1.5')
    expect(w.find('article form').exists()).toBe(false)
  } finally { w.unmount() }
})

it.each([
  [packaging, '箱', '0.5', '0', true],
  [packaging, '件', '0', '0.5', true],
  ['coating-industry', '千克', '0.125', '0.5', false],
  ['wholesale-distribution-industry', '件', '0.5', '0', false],
] as const)('checks individual quantities only for counted packaging in %s %s', async (modId, unit, accepted, rejected, review) => {
  const row = {code: 'P4', unit, expected: '4', outstanding: String(4 - Number(accepted) - Number(rejected)),
    accepted, rejected, status: 'partial', revision: 2}
  vi.mocked(apiFetch).mockReset()
    .mockResolvedValueOnce(Response.json({workflow: {title: '数量交接', units: [unit]}, records: [row]}))
    .mockResolvedValueOnce(Response.json({...row, receipts: [{code: 'R4', accepted, rejected}]}))
  const w = mount(IndustryHandover, {props: {modId}})
  try {
    await flushPromises()
    await w.get('li button').trigger('click')
    await flushPromises()
    expect(w.find('article [role=alert]').exists()).toBe(review)
    expect(w.get('article').text().includes('确认回执')).toBe(!review)
  } finally { w.unmount() }
})
