import { api } from '../api'
import { ApiError } from '../infrastructure/http/client'
import { waitForReceipt } from './workbenchReceipt'

export async function startMeeting(payload: Parameters<typeof api.butlerAllHandsReportStartSession>[0], parent?: AbortSignal) {
  const result = (await waitForReceipt(30_000, (signal) => api.butlerAllHandsReportStartSession(payload, signal), parent).catch((error) => {
    if (error instanceof ApiError && [400, 401, 403, 404, 409, 422, 429].includes(error.status)) throw error
    throw new Error('未取得会议回执，请核对原会议，勿重复发起。')
  })) as { session_id?: string }
  if (typeof result?.session_id !== 'string' || !result.session_id.trim()) {
    throw new Error('后端未返回 session_id，请先核对，勿重复发起。')
  }
  return result.session_id
}

export async function readMeeting(id: string, owner: number | undefined, remaining: number, parent?: AbortSignal) {
  const unknown = () => new Error(`请核对原会议 ${id}，勿重复发起。`)
  if (remaining <= 0) throw unknown()
  const result = await waitForReceipt(Math.min(remaining, 12_000), (signal) => api.workbenchGetSession(id, signal), parent).catch((error) => {
    if (error instanceof ApiError && [401, 403, 404].includes(error.status)) throw error
    throw unknown()
  })
  if (
    result?.id !== id ||
    (owner !== undefined && result.user_id !== owner) ||
    !['running', 'done', 'error'].includes(result.status ?? '')
  ) {
    throw unknown()
  }
  return result
}

// The draft can change while the meeting runs. Match both independently
// produced question fields against the submitted text, never the live input.
export function matchesMeetingQuestion(report: {
  summary?: { user_question?: string }
  synthesized_answer?: { question: string; markdown: string; cited_employees: string[]; error?: string } | null
}, question: string) {
  const recorded = report.summary?.user_question
  if (recorded !== undefined && recorded !== question) return false
  const answer = report.synthesized_answer
  if (answer == null) return (recorded ?? '') === question
  return !!question && answer.question === question && typeof answer.markdown === 'string'
    && Array.isArray(answer.cited_employees) && answer.cited_employees.every(id => typeof id === 'string')
    && (!answer.error || !answer.markdown.trim())
}
