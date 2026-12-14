import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { effectScope, ref } from 'vue'
import { useChatAttachmentPicker } from './useChatAttachmentPicker'
import { useChatExcelContext } from './useChatExcelContext'

const { fetchFile, word, parse } = vi.hoisted(() => ({ fetchFile: vi.fn(), word: vi.fn(), parse: vi.fn() }))
vi.mock('@/utils/apiBase', () => ({ apiFetch: fetchFile }))
vi.mock('@/utils/officeEmployeeReadApi', () => ({ uploadChatWordAttachment: word }))
vi.mock('@/utils/multimodalAttachments', () => ({ filesToMultimodalRows: parse }))
vi.mock('./useChatPersistence', () => ({ readPersistedExcelAnalysisContext: () => null }))

function composer() {
  const sessionId = ref('original')
  const scope = effectScope()
  const ctx = scope.run(() => useChatExcelContext({ sessionId, getIdentity: () => 'local', addAndSaveMessage: vi.fn() }))!
  const picker = useChatAttachmentPicker(ctx, () => {
    const id = sessionId.value
    return () => id === sessionId.value
  })
  const select = (...names: string[]) => picker.onAttachmentFileChange({
    target: { files: names.map(name => new File(['data'], name)) },
  } as unknown as Event)
  return { ctx, sessionId, scope, select, busy: picker.attachmentUploading }
}
const result = { results: [{ status: 'ok', artifact: { id: 'original-id' } }] }
beforeEach(() => { vi.resetAllMocks(); vi.useFakeTimers() })
afterEach(() => { vi.useRealTimers() })

it('releases the composer when the workbook body stalls and ignores late ids', async () => {
  let finish!: (body: unknown) => void
  fetchFile.mockResolvedValue({ ok: true, json: () => new Promise(resolve => { finish = resolve }) })
  const { ctx, select, busy } = composer()
  void select('a.xlsx')
  await vi.advanceTimersByTimeAsync(60_000)
  expect(busy.value).toBe(false)
  expect(fetchFile.mock.calls[0][1].signal.aborted).toBe(true)
  expect(ctx.unsupportedStaging.value).toEqual(['a.xlsx'])
  finish(result)
  await vi.advanceTimersByTimeAsync(0)
  expect(ctx.captureChatArtifacts().ids).toEqual([])
  expect(ctx.artifactStaging.value).toEqual([])
})

it('shares one deadline across Word files and retains only confirmed receipts', async () => {
  word.mockImplementationOnce(() => new Promise(resolve => setTimeout(() => resolve({ name: 'a.docx', uploadId: 'a' }), 45_000)))
    .mockReturnValue(new Promise(() => {}))
  const { ctx, select, busy } = composer()
  void select('a.docx', 'b.docx', 'c.docx')
  await vi.advanceTimersByTimeAsync(60_000)
  expect(busy.value).toBe(false)
  expect(word).toHaveBeenCalledTimes(2)
  expect(ctx.unsupportedStaging.value).toEqual(['b.docx', 'c.docx'])
  expect(ctx.captureChatArtifacts().uploadIds).toEqual(['a'])
  expect(ctx.artifactStaging.value.map(row => row.filename)).toEqual(['a.docx'])
})

it.each(['session', 'dispose'])('stops pending uploads immediately on %s', async reason => {
  word.mockReturnValue(new Promise(() => {}))
  const { ctx, select, busy, sessionId, scope } = composer()
  void select('a.docx')
  await vi.advanceTimersByTimeAsync(0)
  if (reason === 'session') sessionId.value = 'other'
  else scope.stop()
  await vi.advanceTimersByTimeAsync(0)
  expect(busy.value).toBe(false)
  expect(word.mock.calls[0][1].aborted).toBe(true)
  expect(ctx.unsupportedStaging.value).toEqual([])
})

it('prevents late background ids from entering the next message', async () => {
  let finish!: (body: unknown) => void
  fetchFile.mockResolvedValue({ ok: true, json: () => new Promise(resolve => { finish = resolve }) })
  parse.mockResolvedValue({ ok: true, rows: [{ filename: 'a.png' }] })
  const { ctx, select } = composer()
  await select('a.png')
  ctx.consumeMultimodalIntoPlannerContext({}, [])
  finish(result)
  await vi.advanceTimersByTimeAsync(0)
  expect(ctx.captureChatArtifacts().ids).toEqual([])
})

it('releases the composer if local file decoding stalls', async () => {
  fetchFile.mockResolvedValue({ ok: true, json: async () => result })
  parse.mockReturnValue(new Promise(() => {}))
  const { ctx, select, busy } = composer()
  void select('a.png')
  await vi.advanceTimersByTimeAsync(60_000)
  expect(busy.value).toBe(false)
  expect(ctx.unsupportedStaging.value).toEqual(['a.png'])
  expect(ctx.captureChatArtifacts().ids).toEqual([])
})

it.each(['before', 'after'])('drops the artifact when the chip is removed %s the receipt', async when => {
  let finish!: (body: unknown) => void
  fetchFile.mockResolvedValue({ ok: true, json: () => new Promise(resolve => { finish = resolve }) })
  parse.mockResolvedValue({ ok: true, rows: [{ filename: 'a.png' }] })
  const { ctx, select } = composer()
  await select('a.png')
  const row = ctx.multimodalStaging.value[0]
  if (when === 'before') ctx.removeMultimodalFile(row)
  finish(result)
  await vi.advanceTimersByTimeAsync(0)
  if (when === 'after') ctx.removeMultimodalFile(row)
  expect(ctx.captureChatArtifacts().ids).toEqual([])
})

it('registers retained attachments when the receipt arrives before send', async () => {
  fetchFile.mockResolvedValue({ ok: true, json: async () => result })
  parse.mockResolvedValue({ ok: true, rows: [{ filename: 'a.png' }] })
  const { ctx, select } = composer()
  await select('a.png')
  await vi.advanceTimersByTimeAsync(0)
  expect(ctx.captureChatArtifacts().ids).toEqual(['original-id'])
})

it('does not submit a workbook until the whole visible batch is staged', async () => {
  fetchFile.mockResolvedValue({ ok: true, json: async () => result })
  word.mockReturnValue(new Promise(() => {}))
  const { ctx, select } = composer()
  void select('a.xlsx', 'b.docx')
  await vi.advanceTimersByTimeAsync(0)
  expect(ctx.artifactStaging.value).toEqual([])
  expect(ctx.captureChatArtifacts().ids).toEqual([])
  await vi.advanceTimersByTimeAsync(60_000)
  expect(ctx.captureChatArtifacts().ids).toEqual(['original-id'])
})

it('only sends receipts for the 50 document chips still displayed', async () => {
  word.mockImplementation(async file => ({ name: file.name, uploadId: file.name }))
  const { ctx, select } = composer()
  await select(...Array.from({ length: 51 }, (_, i) => i + '.docx'))
  expect(ctx.artifactStaging.value).toHaveLength(50)
  expect(ctx.captureChatArtifacts().uploadIds).toEqual(ctx.artifactStaging.value.map(row => row.artifact_id))
})

it('drops a previously registered image receipt when its chip is evicted', async () => {
  fetchFile.mockResolvedValueOnce({ ok: true, json: async () => result }).mockResolvedValue({ ok: false })
  parse.mockResolvedValueOnce({ ok: true, rows: [{ filename: 'a.png' }] })
    .mockResolvedValueOnce({ ok: true, rows: Array.from({ length: 50 }, (_, i) => ({ filename: i + '.png' })) })
  const { ctx, select } = composer()
  await select('a.png')
  await vi.advanceTimersByTimeAsync(0)
  await select(...Array.from({ length: 50 }, (_, i) => i + '.png'))
  expect(ctx.captureChatArtifacts().ids).toEqual([])
})
