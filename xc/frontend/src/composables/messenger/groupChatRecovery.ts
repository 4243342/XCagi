import { reactive } from 'vue'
import type { AiGroupMessage } from '@/api/aiGroups'

// The messenger remounts the chat when the selected group changes. Keep only
// this page's drafts and readback requirements, never a queue of commands.
export function createGroupChatRecovery() {
  const drafts = new Map<string, { text: string; dispatch: boolean }>()
  const membership = reactive(new Set<string>())
  const denied = new Set<string>()
  const interrupted = new Set<string>()
  function clear() {
    drafts.clear()
    membership.clear()
    denied.clear()
    interrupted.clear()
  }
  return { drafts, membership, denied, interrupted, clear }
}

// Capture existing IDs before the POST. A live message for this same send can
// legitimately arrive over OpenIM or polling before the HTTP response.
export function matchesGroupSend(rows: AiGroupMessage[], text: string,
  previous: Set<string>, current: AiGroupMessage[]): boolean {
  const seen = new Set<string>()
  const visible = new Map(current.map(row => [row.id, row]))
  let echoed = false
  for (const row of rows) {
    if (row.id.startsWith('local-') || previous.has(row.id) || seen.has(row.id)) return false
    seen.add(row.id)
    const live = visible.get(row.id)
    if (live && (live.role !== row.role || live.body !== row.body || live.sender_id !== row.sender_id)) return false
    if (row.role === 'user') {
      if (echoed || row.body !== text || (row.sender_id && row.sender_id !== 'user')) return false
      echoed = true
    }
  }
  // Preserve reply-only responses from older hosts, but never an old message.
  return echoed || rows.some(row => row.role === 'ai' || String(row.role) === 'assistant')
}
