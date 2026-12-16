import api from '@/api/core'

/** MODstore employee-autonomy surface (proxied via FHD market admin when needed). */
const PROXY = '/api/xcmax/market-proxy'
const AUTONOMY = '/admin/employee-autonomy'
const PREFIX = PROXY + AUTONOMY

async function loadAdminData(path: string, params?: Record<string, unknown>, signal?: AbortSignal) {
  const get = (url: string) => {
    if (signal) return api.get<Record<string, unknown>>(url, params, { signal, quiet: true, retry: false })
    return params ? api.get<Record<string, unknown>>(url, params) : api.get<Record<string, unknown>>(url)
  }
  try {
    return await get(PROXY + path)
  } catch (e: unknown) {
    const err = e as { status?: number }
    if (err?.status === 404 && !signal?.aborted) return get('/api' + path)
    throw e
  }
}

async function empPost<T = Record<string, unknown>>(path: string, body?: Record<string, unknown>, signal?: AbortSignal) {
  const post = (url: string) => signal
    ? api.post<T>(url, body || {}, { signal, retry: false, quiet: true })
    : api.post<T>(url, body || {})
  try {
    return await post(`${PREFIX}${path}`)
  } catch (e: unknown) {
    const err = e as { status?: number }
    if (err?.status === 404 && !signal?.aborted) {
      return post(`/api/admin/employee-autonomy${path}`)
    }
    throw e
  }
}

export const xcmaxEmployeeAutonomyApi = {
  dashboard() {
    return loadAdminData(AUTONOMY + '/dashboard')
  },
  listSuggestions(params: Record<string, unknown> = {}, signal?: AbortSignal) {
    return loadAdminData(AUTONOMY + '/suggestions', params, signal)
  },
  approveSuggestion(id: string | number, signal?: AbortSignal) {
    return empPost(`/suggestions/${encodeURIComponent(String(id))}/approve`, {}, signal)
  },
  rejectSuggestion(id: string | number, reason?: string, signal?: AbortSignal) {
    return empPost(`/suggestions/${encodeURIComponent(String(id))}/reject`, { reason }, signal)
  },
  batchReview(payload: {
    ids: Array<string | number>
    action: 'approve' | 'reject'
    reason?: string
    dispatch_now?: boolean
  }, signal?: AbortSignal) {
    return empPost('/suggestions/batch-review', payload, signal)
  },
  listQuestions(params: Record<string, unknown> = {}, signal?: AbortSignal) {
    return loadAdminData(AUTONOMY + '/questions', params, signal)
  },
  answerQuestion(
    id: string | number,
    answer: string,
    answers?: Record<string, string>,
    signal?: AbortSignal,
  ) {
    const body: Record<string, unknown> = {}
    if (answer) body.answer = answer
    if (answers && Object.keys(answers).length) body.answers = answers
    return empPost(`/questions/${encodeURIComponent(String(id))}/answer`, body, signal)
  },
  scorecard(params: Record<string, unknown> = {}, signal?: AbortSignal) {
    return loadAdminData(AUTONOMY + '/scorecard', params, signal)
  },
  executionCoverage(params: Record<string, unknown> = {}, signal?: AbortSignal) {
    return loadAdminData(AUTONOMY + '/execution-coverage', params, signal)
  },
  rehearse(employee: string) {
    return api.post<Record<string, unknown>>('/api/agent/tasks', { duty_burn_in: employee }, { retry: false })
  },
  localExecutionCoverage(signal: AbortSignal) {
    // A missing local ledger cannot be substituted by the market coverage report.
    return api.get<Record<string, unknown>>('/api/xcmax/local/employees/execution-coverage', {}, {
      signal, quiet: true, retry: false, cache: 'no-store',
    })
  },
  runtime(signal?: AbortSignal) {
    return loadAdminData('/scheduler/runtime', undefined, signal)
  },
  employeeScorecard(employeeId: string, params: Record<string, unknown> = {}) {
    return loadAdminData(AUTONOMY + `/scorecard/${encodeURIComponent(employeeId)}`, params)
  },
}
