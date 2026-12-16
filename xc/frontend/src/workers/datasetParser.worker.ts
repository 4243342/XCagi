import { parseByExt } from '../utils/datasetFileParser'

self.onmessage = async (event: MessageEvent) => {
  const { requestId, file, ext } = (event.data || {}) as {
    requestId: number
    file: File
    ext: string
  }
  if (!requestId || !file) return
  try {
    const payload = await parseByExt(file, String(ext || '').toLowerCase())
    self.postMessage({ requestId, ok: true, payload })
  } catch (err) {
    self.postMessage({
      requestId,
      ok: false,
      error: err instanceof Error ? err.message : String(err || 'worker parse failed'),
    })
  }
}
