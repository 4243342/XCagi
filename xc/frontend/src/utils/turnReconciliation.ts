import { asArray, asRecord } from './typeGuards'

/** A transport-level success cannot override an unknown tool or run outcome. */
export function requiresTurnReconciliation(value: unknown): boolean {
  const pending: Array<{ value: unknown; depth: number }> = [{ value, depth: 0 }]
  const seen = new Set<object>()
  while (pending.length) {
    const { value: item, depth } = pending.shift()!
    if (!item || typeof item !== 'object' || seen.has(item)) continue
    seen.add(item)
    const row = asRecord(item)
    const execution = asRecord(row.execution)
    if (['unknown', 'outcome_unknown'].includes(String(execution.effect || '').trim().toLowerCase())) return true
    if (row.requires_reconciliation || row.reconciliation_required || row.outcome_unknown === true ||
      ['execution_outcome', 'outcome', 'execution_state', 'status'].some(key => ['unknown', 'outcome_unknown'].includes(String(row[key] || '').toLowerCase()))) return true
    if (depth >= 3) continue
    for (const key of ['data', 'payload', 'result', 'execution']) pending.push({ value: row[key], depth: depth + 1 })
    for (const key of ['legacy_tool_records', '_tool_records', 'tool_records']) {
      const records = asArray(row[key])
      if (records.length > 100) return true
      for (const record of records) pending.push({ value: asRecord(record).output, depth: depth + 1 })
    }
  }
  return false
}
