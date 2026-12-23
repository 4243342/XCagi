function record(value: unknown): value is Record<string, unknown> {
  return !!value && typeof value === 'object' && !Array.isArray(value)
}

function identifier(value: unknown) {
  return typeof value === 'string' && /^[\w:.-]{1,160}$/.test(value) ? value : ''
}

function incompleteStatus(result: Record<string, unknown>) {
  const state = result.execution_state
  const unknown = { label: '结果待核对', pending: false }
  if (result.requires_reconciliation || result.reconciliation_required || state === 'unknown') return unknown
  if (state === 'waiting_approval' || (result.pending_approval === true && (!state || state === 'waiting_user'))) {
    const approval = identifier(result.approval_request_id)
    return { label: approval ? '待审批，审批编号 ' + approval : '待审批', pending: true }
  }
  if (result.pending_approval) return unknown
  if (state === 'waiting_user' || state === 'waiting_input' || result.requires_confirmation === true) {
    return { label: '等待确认', pending: true }
  }
  if (state === 'queued') return { label: '已排队', pending: true }
  if (state === 'running' || state === 'processing') return { label: '执行中', pending: true }
  if (state === 'failed') return { label: '执行失败', pending: false }
  if (state === 'cancelled') return { label: '已取消', pending: false }
  if (state === 'rejected') return { label: '已拒绝', pending: false }
  if (state === 'not_started') return { label: '尚未开始', pending: false }
  return unknown
}

function employeeLabel(result: Record<string, unknown>) {
  const raw = typeof result.employee_name === 'string' ? result.employee_name : ''
  const name = raw.replace(/[\r\n\t]+/g, ' ').trim().slice(0, 40)
  return name ? '「' + name + '」' : ''
}

// The host numbers calls before separating page actions and read-only queries.
// Only show identifiers from matching receipts, never the model's draft.
export function hostExecutionReceipts(raw: unknown, requestId: string) {
  const lines: string[] = []
  if (raw === undefined) return { lines, blocked: false }
  if (!Array.isArray(raw)) return { lines, blocked: true }
  const seen = new Set<string>()
  for (const entry of raw) {
    if (!record(entry) || typeof entry.name !== 'string' || !entry.name.trim()) return { lines, blocked: true }
    if (entry.name === 'discover_capabilities' || entry.name === 'read_enterprise_state') continue
    const delegate = entry.name === 'delegate_employee'
    if (entry.name !== 'execute_capability' && !delegate) return { lines, blocked: true }
    const result = entry.result
    if (!record(result)) return { lines, blocked: true }
    const prefix = (delegate ? 'employee-butler:' : 'admin-butler:') + requestId + ':'
    const id = result.request_id
    if (typeof id !== 'string' || !id.startsWith(prefix) || !/^(0|[1-9]\d*)$/.test(id.slice(prefix.length)) || seen.has(id)) {
      return { lines, blocked: true }
    }
    seen.add(id)
    if (delegate) {
      if (result.success === false && result.execution_state === 'rejected') {
        lines.push('未执行，请求 ' + id)
        continue
      }
      const employee = employeeLabel(result)
      if (result.success !== true || result.execution_state !== 'completed' || result.pending_approval
        || result.requires_confirmation || result.requires_reconciliation || result.reconciliation_required) {
        if (result.success === false && result.execution_state !== 'completed') {
          const status = incompleteStatus(result)
          lines.push(status.label + '，请求 ' + id)
          return { lines, blocked: true, status }
        }
        return { lines, blocked: true }
      }
      lines.push('AI 员工' + employee + '已处理请求 ' + id)
      continue
    }
    const taskId = identifier(result.task_id)
    const task = taskId ? '，任务 ' + taskId : ''
    if (result.success !== true || result.execution_state !== 'completed' || result.pending_approval
      || result.requires_confirmation || result.requires_reconciliation || result.reconciliation_required) {
      if (result.success === false && result.execution_state !== 'completed') {
        const status = incompleteStatus(result)
        lines.push(status.label + '，请求 ' + id + task)
        return { lines, blocked: true, status }
      }
      return { lines, blocked: true }
    }
    lines.push('宿主已确认执行请求 ' + id + task)
  }
  return { lines, blocked: false }
}
