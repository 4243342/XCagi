function record(value: unknown): value is Record<string, unknown> {
  return !!value && typeof value === 'object' && !Array.isArray(value)
}

// The host numbers calls before separating page actions and read-only queries.
// Only show identifiers from confirmed executions, never the model's draft.
export function hostExecutionReceipts(raw: unknown, requestId: string) {
  const lines: string[] = []
  if (raw === undefined) return { lines, blocked: false }
  if (!Array.isArray(raw)) return { lines, blocked: true }
  const prefix = 'admin-butler:' + requestId + ':'
  const seen = new Set<string>()
  for (const entry of raw) {
    if (!record(entry) || typeof entry.name !== 'string' || !entry.name.trim()) return { lines, blocked: true }
    if (entry.name === 'discover_capabilities' || entry.name === 'read_enterprise_state') continue
    if (entry.name !== 'execute_capability') return { lines, blocked: true }
    const result = entry.result
    if (!record(result) || result.success !== true || result.execution_state !== 'completed'
      || result.pending_approval || result.requires_reconciliation || result.reconciliation_required) {
      return { lines, blocked: true }
    }
    const id = result.request_id
    if (typeof id !== 'string' || !id.startsWith(prefix) || !/^(0|[1-9]\d*)$/.test(id.slice(prefix.length)) || seen.has(id)) {
      return { lines, blocked: true }
    }
    seen.add(id)
    const task = typeof result.task_id === 'string' && /^[\w:.-]{1,160}$/.test(result.task_id) ? '，任务 ' + result.task_id : ''
    lines.push('宿主已确认执行请求 ' + id + task)
  }
  return { lines, blocked: false }
}
