import { parseByExt, type ParsedDatasetFile } from './datasetFileParser'

export { KITTEN_DATASET_SAMPLE_LIMIT } from './datasetFileParser'
export type { KittenFieldProfile, KittenFieldType, ParsedDatasetFile } from './datasetFileParser'

const WORKER_SUPPORTED_EXTS = new Set(['csv', 'txt', 'json', 'xlsx', 'xls'])
const WORKER_PARSE_MIN_BYTES = 96 * 1024
let parserWorker: Worker | null = null
let parserWorkerReqId = 0

const getExtension = (filename: string): string => {
  const idx = filename.lastIndexOf('.')
  return idx >= 0 ? filename.slice(idx + 1).toLowerCase() : ''
}

const getParserWorker = (): Worker => {
  if (!parserWorker) {
    parserWorker = new Worker(new URL('../workers/datasetParser.worker.ts', import.meta.url), {
      type: 'module',
    })
    parserWorker.addEventListener('error', () => {
      parserWorker = null
    })
  }
  return parserWorker
}

const parseWithWorker = (file: File, ext: string): Promise<ParsedDatasetFile> => {
  const worker = getParserWorker()
  const requestId = ++parserWorkerReqId
  return new Promise((resolve, reject) => {
    const timeout = window.setTimeout(() => {
      cleanup()
      reject(new Error('Worker 解析超时，请稍后重试。'))
    }, 30000)

    const cleanup = () => {
      window.clearTimeout(timeout)
      worker.removeEventListener('message', onMessage)
    }

    const onMessage = (event: MessageEvent) => {
      const data = event.data as {
        requestId?: number
        ok?: boolean
        payload?: ParsedDatasetFile
        error?: string
      }
      if (!data || data.requestId !== requestId) return
      cleanup()
      if (!data.ok || !data.payload) {
        reject(new Error(data.error || 'Worker 解析失败'))
        return
      }
      resolve(data.payload)
    }

    worker.addEventListener('message', onMessage)
    worker.postMessage({ requestId, file, ext })
  })
}

export const parseDatasetFile = async (file: File): Promise<ParsedDatasetFile> => {
  const ext = getExtension(file.name)
  const shouldUseWorker = WORKER_SUPPORTED_EXTS.has(ext) && file.size >= WORKER_PARSE_MIN_BYTES
  if (shouldUseWorker) {
    try {
      return await parseWithWorker(file, ext)
    } catch (_err) {
      // Worker 不可用时自动回退主线程解析，保障功能可用。
    }
  }
  return parseByExt(file, ext, 'JSON 解析失败，请检查文件格式是否正确。')
}
