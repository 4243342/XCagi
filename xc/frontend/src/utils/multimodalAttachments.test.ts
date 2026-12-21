import { describe, expect, it, vi } from 'vitest'
import { filesToMultimodalRows } from './multimodalAttachments'

function makeFile(name: string, type: string, content = 'x'): File {
  return new File([content], name, { type })
}

describe('multimodalAttachments', () => {
  it('rejects empty file list', async () => {
    const r = await filesToMultimodalRows([])
    expect(r.ok).toBe(false)
    if (!r.ok) expect(r.error).toContain('未选择')
  })

  it('rejects too many files', async () => {
    const files = Array.from({ length: 51 }, (_, i) => makeFile(`f${i}.png`, 'image/png'))
    const r = await filesToMultimodalRows(files)
    expect(r.ok).toBe(false)
    if (!r.ok) expect(r.error).toContain('最多')
  })

  it('skips unsupported files and keeps the folder-relative path', async () => {
    const image = makeFile('a.png', 'image/png')
    Object.defineProperty(image, 'webkitRelativePath', { value: 'batch/a.png' })
    const r = await filesToMultimodalRows([image, makeFile('a.exe', 'application/octet-stream')], {
      skipUnsupported: true,
    })
    expect(r.ok).toBe(true)
    if (r.ok) {
      expect(r.rows).toHaveLength(1)
      expect(r.rows[0].filename).toBe('batch/a.png')
    }
  })

  it('rejects unsupported extension', async () => {
    const r = await filesToMultimodalRows([makeFile('a.exe', 'application/octet-stream')])
    expect(r.ok).toBe(false)
    if (!r.ok) expect(r.error).toContain('不支持')
  })

  it('accepts a plain text log', async () => {
    const r = await filesToMultimodalRows([makeFile('a.txt', 'text/plain')])
    expect(r.ok).toBe(true)
    if (r.ok) expect(r.rows[0].kind).toBe('log')
  })

  it('accepts png image', async () => {
    const r = await filesToMultimodalRows([makeFile('a.png', 'image/png')])
    expect(r.ok).toBe(true)
    if (r.ok) {
      expect(r.rows[0].kind).toBe('image')
      expect(r.rows[0].data_url).toMatch(/^data:image\/png;base64,/)
    }
  })

  it('accepts pdf', async () => {
    const r = await filesToMultimodalRows([makeFile('doc.pdf', 'application/pdf')])
    expect(r.ok).toBe(true)
    if (r.ok) expect(r.rows[0].kind).toBe('pdf')
  })
})

it('normalizes movie MIME even when the file picker reports none', async () => {
  const result = await filesToMultimodalRows([makeFile('01.mov', '')])
  expect(result).toMatchObject({ ok: true, rows: [
    { kind: 'video', mime_type: 'video/quicktime', data_url: expect.stringMatching(/^data:video\/quicktime;/) },
  ] })
})

it('samples oversized videos before reading data URLs and preserves the original label', async () => {
  const file = makeFile('讲解.mp4', 'video/mp4')
  Object.defineProperties(file, { size: { value: 30_000_000 }, webkitRelativePath: { value: '产品/讲解.mp4' } })
  const sample = vi.fn().mockResolvedValue(new Blob(['frames'], { type: 'video/webm' }))
  vi.doMock('./videoSamples', () => ({ videoSamples: sample }))
  try {
    const signal = new AbortController().signal
    const result = await filesToMultimodalRows([file, makeFile('对照.png', 'image/png')], { signal })
    expect(sample).toHaveBeenCalledWith(file, signal)
    expect(result).toMatchObject({ ok: true, rows: [
      { kind: 'video', filename: '产品/讲解.mp4', analysis_only: true, mime_type: 'video/webm', data_url: 'data:video/webm;base64,ZnJhbWVz' },
      { kind: 'image' },
    ] })
    sample.mockRejectedValueOnce(new Error('broken'))
    expect(await filesToMultimodalRows([file])).toMatchObject({ ok: false, error: expect.stringContaining('抽帧') })
    await expect(filesToMultimodalRows([file], { signal: AbortSignal.abort() })).rejects.toMatchObject({ name: 'AbortError' })
  } finally { vi.doUnmock('./videoSamples') }
})
