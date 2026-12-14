import { reactive } from 'vue'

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
