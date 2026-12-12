import { ref } from 'vue'
import { productReadAccountEpoch } from '@/utils/productReadAccountScope'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const mocks = vi.hoisted(() => ({
  post: vi.fn(),
  supported: vi.fn(),
  upload: vi.fn(),
}))

vi.mock('@/api/core', () => ({ default: { post: mocks.post } }))
vi.mock('@/utils/officeEmployeeReadApi', () => ({
  isOfficeDockingFileSupported: mocks.supported,
  uploadChatOfficeFile: mocks.upload,
}))

import { useChatOfficeDocking } from './useChatOfficeDocking'

function createHarness(scopeKey = ref('original')) {
  const deps = {
    scopeKey,
    addAndSaveMessage: vi.fn().mockResolvedValue(undefined),
    stageExcelAnalysisContext: vi.fn(),
    sendDatabaseImportMessage: vi.fn().mockResolvedValue(undefined),
  }
  return { deps, docking: useChatOfficeDocking(deps) }
}

describe('useChatOfficeDocking ELT', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mocks.supported.mockReturnValue(true)
    mocks.upload.mockImplementation(async (file: File) => ({
      file_path: `uploads/${file.name}`,
      workspace_root: '/workspace',
      filename: file.name,
    }))
  })

  it('parses through ELT, keeps the worksheet template optional, and queues approval on save', async () => {
    mocks.post
      .mockResolvedValueOnce({
        success: true,
        data: {
          pipeline: 'elt',
          summary: 'ELT 已解析',
          row_count: 2,
          headers: ['产品名称'],
          templates: [
            { id: '人员', label: '人员', sheet: '人员' },
            { id: '部门', label: '部门', sheet: '部门' },
          ],
          selected_template_index: -1,
        },
      })
      .mockResolvedValueOnce({
        success: true,
        data: { status: 'awaiting_approval', auto_ingest: { status: 'awaiting_approval', batch_id: 'aib-1', approval_request_id: 'req-1' } },
      })
    const { deps, docking } = createHarness()
    const input = document.createElement('input')
    const file = new File(['x'], '宗南.xlsx')
    Object.defineProperty(input, 'files', { value: [file] })
    await docking.onOfficeDockingFileChange({ target: input } as unknown as Event)

    const item = docking.officeDockingReviewItems.value[0]
    expect(mocks.post.mock.calls[0][0]).toBe('/api/platform-shell/office/confirm')
    expect(mocks.post.mock.calls[0][1]).toMatchObject({ intent: 'elt_parse', template_index: -1 })
    expect(mocks.post.mock.calls[0][2]).toMatchObject({ retry: false, signal: expect.any(AbortSignal) })
    expect(item.selectedTemplateIndex).toBe(-1)
    expect(item.pipeline).toBe('elt')
    docking.pickOfficeWorksheetTemplate(item.id, 9)
    expect(item.selectedTemplateIndex).toBe(-1)
    docking.pickOfficeWorksheetTemplate(item.id, 0)
    expect(item.selectedTemplateIndex).toBe(0)
    await docking.confirmOfficeDockingReview()
    expect(mocks.post.mock.calls[1][1]).toMatchObject({ intent: 'elt_save', template_index: 0, expected_sheet: '人员' })
    expect(mocks.post.mock.calls[1][2]).toMatchObject({ retry: false, signal: expect.any(AbortSignal) })
    expect(item.commitStatus).toBe('committed')
    expect(deps.sendDatabaseImportMessage).not.toHaveBeenCalled()
    expect(deps.addAndSaveMessage).toHaveBeenCalledWith(expect.stringContaining('数据对接入库：宗南.xlsx'), 'ai')
  })
  it.each([
    { pipeline: 'template', status: 'unknown', template_ingest: { success: true } },
    { status: 'awaiting_approval', auto_ingest: { status: 'awaiting_approval', batch_id: 'b' } },
    {},
  ])('holds an incomplete receipt across repeated saves', async (data) => {
    mocks.post.mockResolvedValueOnce({ success: true, data: { templates: [] } })
      .mockResolvedValueOnce({ success: true, data })
    const { docking } = createHarness()
    await docking.onOfficeDockingFileChange({ target: { files: [new File(['x'], '表.xlsx')] } } as unknown as Event)
    await docking.confirmOfficeDockingReview()
    expect(docking.officeDockingReviewItems.value[0].commitStatus).toBe('unknown')
    expect(docking.officeDockingPendingCount.value).toBe(0)
    await docking.confirmOfficeDockingReview()
    expect(mocks.post).toHaveBeenCalledTimes(2)
  })

  it('preserves a queued approval when the chat notification fails, including simultaneous saves', async () => {
    mocks.post.mockResolvedValueOnce({ success: true, data: { templates: [] } })
      .mockResolvedValueOnce({ success: true, data: { status: 'awaiting_approval', batch_id: 'b', approval_request_id: 'q' } })
    const { deps, docking } = createHarness()
    deps.addAndSaveMessage.mockRejectedValueOnce(new Error('chat unavailable'))
    await docking.onOfficeDockingFileChange({ target: { files: [new File(['x'], '表.xlsx')] } } as unknown as Event)
    await Promise.all([docking.confirmOfficeDockingReview(), docking.confirmOfficeDockingReview()])
    expect(docking.officeDockingReviewItems.value[0].commitStatus).toBe('committed')
    await docking.confirmOfficeDockingReview()
    expect(mocks.post).toHaveBeenCalledTimes(2)
  })

  it('holds a lost transport acknowledgement and allows a corrected pre-write rejection', async () => {
    mocks.post.mockResolvedValueOnce({ success: true, data: { templates: [] } })
      .mockRejectedValueOnce(Object.assign(new Error('重新解析'), { status: 409 }))
      .mockRejectedValueOnce(new Error('response lost'))
    const { docking } = createHarness()
    await docking.onOfficeDockingFileChange({ target: { files: [new File(['x'], '表.xlsx')] } } as unknown as Event)
    await docking.confirmOfficeDockingReview()
    expect(docking.officeDockingReviewItems.value[0].commitStatus).toBe('failed')
    await docking.confirmOfficeDockingReview()
    expect(docking.officeDockingReviewItems.value[0].commitStatus).toBe('unknown')
    await docking.confirmOfficeDockingReview()
    expect(mocks.post).toHaveBeenCalledTimes(3)
  })

})

describe('office review lifetime', () => {
  const select = (...names: string[]) => ({ target: { files: names.map(name => new File(['x'], name)) } } as unknown as Event)
  beforeEach(() => {
    mocks.supported.mockReturnValue(true)
    mocks.post.mockReset().mockResolvedValue({ success: true, data: { summary: '原表' } })
    mocks.upload.mockReset().mockResolvedValue({ file_path: 'original.xlsx', workspace_root: 'test' })
  })

  it.each(['upload', 'save'])('stops the rest of a batch after scope changes during %s', async stage => {
    const scope = ref('A')
    const { deps, docking } = createHarness(scope)
    let finish!: (data: unknown) => void
    const delayed = new Promise(resolve => { finish = resolve })
    if (stage === 'upload') mocks.upload.mockReturnValueOnce(delayed)
    let pending = docking.onOfficeDockingFileChange(select('one.xlsx', 'two.xlsx'))
    if (stage === 'save') {
      await pending
      mocks.post.mockReturnValueOnce(delayed)
      pending = docking.confirmOfficeDockingReview()
      productReadAccountEpoch.value++
      finish({ success: true, data: { status: 'awaiting_approval', batch_id: 'b', approval_request_id: 'a' } })
    } else {
      scope.value = 'B'
      scope.value = 'A'
      finish({ file_path: 'old.xlsx' })
    }
    await pending
    expect(mocks.post).toHaveBeenCalledTimes(stage === 'save' ? 3 : 0)
    expect(mocks.upload).toHaveBeenCalledTimes(stage === 'save' ? 2 : 1)
    expect(deps.addAndSaveMessage).not.toHaveBeenCalled()
    expect(deps.stageExcelAnalysisContext).toHaveBeenCalledTimes(stage === 'save' ? 2 : 0)
    expect(docking.officeDockingReviewItems.value).toEqual([])
  })

  it.each(['upload', 'parse', 'save'])('releases a stalled %s without resubmitting', async stage => {
    vi.useFakeTimers()
    try {
      const { docking } = createHarness()
      const stalled = new Promise(() => {})
      if (stage === 'upload') mocks.upload.mockReturnValueOnce(stalled)
      if (stage === 'parse') mocks.post.mockReturnValueOnce(stalled)
      let pending = docking.onOfficeDockingFileChange(select('one.xlsx'))
      if (stage === 'save') {
        await pending
        mocks.post.mockReturnValueOnce(stalled)
        pending = docking.confirmOfficeDockingReview()
      }
      await vi.advanceTimersByTimeAsync(120_000)
      const item = docking.officeDockingReviewItems.value[0]
      expect(docking.officeDockingProcessing.value).toBe(false)
      if (stage === 'save') {
        expect(item.commitStatus).toBe('unknown')
        await docking.confirmOfficeDockingReview()
        expect(mocks.post).toHaveBeenCalledTimes(2)
      } else expect(item.status).toBe('error')
      await pending
    } finally {
      vi.useRealTimers()
    }
  })
})
