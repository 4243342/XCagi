import api from '@host/api/core'
import { asRecord } from '@host/utils/typeGuards'
import { adminEmployeeMessage, adminEmployeeState, executeAdminEmployee,
  readPendingAdminEmployeeReceipts, type EmployeeRequestTransport } from '@host/utils/adminEmployeeRequest'
import { management_professions } from '../../../../../config/duty_roster.json'

const managementIds = new Set(Object.values(management_professions).flat())
export const isManagementEmployee = (id: string) => managementIds.has(id)

// Only the original host task with independent verification can close a
// management request. Keep the key available if the response is incomplete.
function checkedReceipt(raw: unknown) {
  const receipt = asRecord(raw)
  if (receipt.execution_state === 'completed' && (receipt.verified !== true || receipt.success !== true
    || typeof receipt.task_id !== 'string' || !receipt.task_id.trim())) {
    return { ...receipt, requires_reconciliation: true }
  }
  return receipt
}

export async function managementTask(employee: string, brief: string, input: Record<string, unknown>,
  key: string, current: () => boolean) {
  const transport: EmployeeRequestTransport = {
    canSubmit: current,
    post: async (path, body, signal) => {
      try {
        return checkedReceipt(await api.post(path, body, { signal, retry: false, authRetried: true }))
      } catch (error) {
        const status = (error as { status?: number })?.status
        if (status !== 401 && status !== 403) throw error
        return { success: false, execution_state: 'not_started', error_code: 'employee_access_denied',
          message: '未获派工授权，请核对当前管理账号和员工权限。' }
      }
    },
    get: async (path, signal) => checkedReceipt(await api.get(path, {}, { signal, retry: false, quiet: true })),
  }
  const result = key
    ? (await readPendingAdminEmployeeReceipts(employee, transport, undefined, key))[0]
    : await executeAdminEmployee(employee, { task: brief, input_data: input }, transport)
  if (!result) throw new Error('未找到原请求，请在员工工作台核对，勿重复提交。')
  if (result.execution_state === 'not_started') throw new Error(String(result.message || '小 X 未受理派工'))
  const state = adminEmployeeState(result)
  const taskId = typeof result.task_id === 'string' ? result.task_id.trim() : ''
  const request = String(result.idempotency_key || key)
  const done = state === 'completed' && result.verified === true && result.success === true
  const failed = ['failed', 'cancelled', 'rejected'].includes(state)
  const unknown = state === 'unknown' || !taskId || (state === 'completed' && !done)
  const message = unknown ? '结果待核对，勿重复提交。' : done ? '已核验完成。' : adminEmployeeMessage(result)
  return {
    taskId, key: done || failed ? '' : request,
    error: unknown || failed || state === 'blocked',
    message: '小 X · ' + message + '\n' + (taskId ? '任务号 ' + taskId : '请求号 ' + request),
  }
}
