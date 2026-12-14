import type { AiGroup } from '@/api/aiGroups'

export function validGroup(group: AiGroup) {
  return typeof group?.id === 'string' && !!group.id.trim() && typeof group.name === 'string'
    && !!group.name.trim() && Array.isArray(group.members)
    && group.members.every(member => typeof member?.employee_id === 'string' && member.employee_id.trim())
}

/** Count before filtering so a broken copy cannot silently select its namesake. */
export function readableGroups(rows: AiGroup[]): AiGroup[] {
  const counts = new Map<string, number>()
  for (const row of rows) {
    if (typeof row?.id === 'string') counts.set(row.id, (counts.get(row.id) ?? 0) + 1)
  }
  return rows.filter(row => validGroup(row) && counts.get(row.id) === 1)
}
