export interface MemoryEntry {
  id: string
  title: string
  category: string
  content: string
  enabled: boolean
}

export interface BriefAttachment {
  name: string
  text: string
}

const MAX_ATTACHMENT_CHARS = 12000

export function buildEmployeeBrief(
  requirement: string,
  attachments: BriefAttachment[],
  memories: MemoryEntry[] = [],
): string {
  const parts = [requirement.trim()]
  const attachmentBlocks: string[] = []
  let used = 0
  for (const item of attachments) {
    const text = (item.text || '').trim()
    if (!text) continue
    const remaining = MAX_ATTACHMENT_CHARS - used
    if (remaining <= 0) break
    const clipped = text.length > remaining ? `${text.slice(0, remaining)}\n（已截断）` : text
    used += clipped.length
    attachmentBlocks.push(`【附件：${item.name}】\n${clipped}`)
  }
  if (attachmentBlocks.length) {
    parts.push(`以下是需求相关的附件内容：\n\n${attachmentBlocks.join('\n\n')}`)
  }
  const enabledMemories = memories.filter((m) => m.enabled && m.content.trim())
  if (enabledMemories.length) {
    const lines = enabledMemories.map((m, i) => {
      const title = m.title.trim() || `记忆 ${i + 1}`
      const category = m.category.trim() ? `（${m.category.trim()}）` : ''
      return `${i + 1}. ${title}${category}：${m.content.trim()}`
    })
    parts.push(`以下是该员工的基础记忆，请写入其长期记忆/行为规则并在回答时优先使用：\n${lines.join('\n')}`)
  }
  return parts.filter(Boolean).join('\n\n').trim()
}

function stripFence(raw: string): string {
  const trimmed = raw.trim()
  const fence = trimmed.match(/^```(?:json)?\s*([\s\S]*?)\s*```$/i)
  return fence ? fence[1].trim() : trimmed
}

export function parseMemorySuggestions(raw: string): Array<Omit<MemoryEntry, 'id' | 'enabled'>> {
  const cleaned = stripFence(raw)
  let parsed: unknown = null
  try {
    parsed = JSON.parse(cleaned)
  } catch {
    const start = cleaned.indexOf('[')
    const end = cleaned.lastIndexOf(']')
    if (start >= 0 && end > start) {
      try {
        parsed = JSON.parse(cleaned.slice(start, end + 1))
      } catch {
        parsed = null
      }
    }
  }
  const list = Array.isArray(parsed)
    ? parsed
    : parsed && typeof parsed === 'object' && Array.isArray((parsed as { memories?: unknown }).memories)
      ? ((parsed as { memories: unknown[] }).memories)
      : []
  const entries: Array<Omit<MemoryEntry, 'id' | 'enabled'>> = []
  for (const item of list) {
    if (typeof item === 'string' && item.trim()) {
      entries.push({ title: '基础记忆', category: '事实', content: item.trim() })
      continue
    }
    if (item && typeof item === 'object') {
      const obj = item as Record<string, unknown>
      const content = String(obj.content ?? obj.text ?? obj.value ?? '').trim()
      if (!content) continue
      entries.push({
        title: String(obj.title ?? obj.name ?? '基础记忆').trim() || '基础记忆',
        category: String(obj.category ?? obj.type ?? '事实').trim() || '事实',
        content,
      })
    }
  }
  if (!entries.length && cleaned) {
    entries.push({ title: '基础记忆', category: '事实', content: cleaned.slice(0, 2000) })
  }
  return entries
}
