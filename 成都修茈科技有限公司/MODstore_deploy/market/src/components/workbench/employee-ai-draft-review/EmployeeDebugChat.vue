<script setup lang="ts">
/**
 * AI 员工草稿调试空间（微信式对话）：
 * - 试用员工：用户以客户视角提问，模型按员工当前工作说明与基础记忆回答，查看效果。
 * - 让 AI 修改：用户用自然语言提修改意见，AI 重写员工工作说明并回显改动说明。
 */
import { computed, nextTick, ref } from 'vue'
import MessageBody from '../MessageBody.vue'
import { api } from '../../../api'
import { authJsonHeaders } from './employeeDraftReviewHelpers'
import type { DraftForm } from './employeeDraftReviewHelpers'
import { parseMemorySuggestions } from '../simpleEmployeeMakerHelpers'
import type { MemoryEntry } from '../simpleEmployeeMakerHelpers'

interface PreviewMemory {
  title?: string
  category?: string
  content?: string
  enabled?: boolean
}

type DebugMode = 'employee' | 'adjust'
type DebugRole = 'user' | 'employee' | 'ai' | 'system'

interface DebugMessage {
  id: string
  role: DebugRole
  mode: DebugMode
  content: string
  changed?: boolean
}

const props = withDefaults(
  defineProps<{
    draft: DraftForm
    memories?: PreviewMemory[]
    saveManifest?: () => Promise<{ ok: boolean; error?: string; version?: string }>
  }>(),
  { memories: () => [], saveManifest: undefined },
)

const emit = defineEmits<{
  (e: 'back'): void
  (e: 'update-system-prompt', prompt: string): void
  (e: 'add-memories', memories: MemoryEntry[]): void
}>()

const mode = ref<DebugMode>('employee')
const input = ref('')
const sending = ref(false)
const messages = ref<DebugMessage[]>([])
const threadRef = ref<HTMLElement | null>(null)

function msgId(): string {
  return `dbg-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 7)}`
}

function scrollToBottom() {
  void nextTick(() => {
    const el = threadRef.value
    if (el) el.scrollTop = el.scrollHeight
  })
}

function appendMessage(msg: Omit<DebugMessage, 'id'>) {
  messages.value.push({ ...msg, id: msgId() })
  scrollToBottom()
}

const memoryPanelOpen = ref(false)
const memoryText = ref('')
const memoryFiles = ref<File[]>([])
const memoryBusy = ref(false)
const memoryError = ref('')
const memoryNotice = ref('')
const memoryProgress = ref('')

const enabledMemories = computed(() =>
  (props.memories || []).filter((m) => m.enabled !== false && String(m.content || '').trim()),
)
const memoryFileInput = ref<HTMLInputElement | null>(null)
const memoryDragOver = ref(false)

const MEMORY_ACCEPT = '.txt,.md,.markdown,.doc,.docx,.pdf,.xls,.xlsx,.csv'

function addMemoryFiles(list: File[]) {
  const existing = new Set(memoryFiles.value.map((f) => `${f.name}:${f.size}`))
  const fresh = list.filter((f) => !existing.has(`${f.name}:${f.size}`))
  if (fresh.length) memoryFiles.value = [...memoryFiles.value, ...fresh]
}

function onMemoryFilePick(e: Event) {
  const input = e.target as HTMLInputElement
  addMemoryFiles(input.files ? Array.from(input.files) : [])
  input.value = ''
}

function onMemoryFileDrop(e: DragEvent) {
  memoryDragOver.value = false
  addMemoryFiles(e.dataTransfer?.files ? Array.from(e.dataTransfer.files) : [])
}

function removeMemoryFile(index: number) {
  memoryFiles.value = memoryFiles.value.filter((_, i) => i !== index)
}

function formatFileSize(size: number): string {
  if (size < 1024) return `${size} B`
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`
  return `${(size / 1024 / 1024).toFixed(1)} MB`
}

const MEMORY_CHUNK_CHARS = 6000
const MEMORY_MAX_CHUNKS = 12
const MEMORY_MAX_ENTRIES = 40
const MEMORY_EXTRACT_SYS =
  '你是企业 AI 员工的基础记忆整理助手。请把用户提供的这一片段材料整理成该员工的基础记忆条目，每条是员工应当长期记住的事实、规则、话术、FAQ 或禁用项。只输出 JSON 数组，不要输出其它内容，格式：[{"title":"标题","category":"事实|规则|话术|FAQ|禁用项","content":"一条具体、可直接使用的记忆内容"}]。清理重复和噪声，不要编造材料里没有的信息。'
const MEMORY_MERGE_SYS =
  '你是企业 AI 员工的基础记忆整理助手。下面是分段从同一批材料中抽取出的候选记忆，请合并重复或语义相同的条目、去掉空泛或重复内容，保留信息最完整的表述。只输出 JSON 数组，不要输出其它内容，格式：[{"title":"标题","category":"事实|规则|话术|FAQ|禁用项","content":"一条具体、可直接使用的记忆内容"}]。不要编造候选里没有的信息。'

function splitMaterial(text: string): string[] {
  const chunks: string[] = []
  let current = ''
  const pushCurrent = () => {
    const trimmed = current.trim()
    if (trimmed) chunks.push(trimmed)
    current = ''
  }
  for (const rawLine of text.split(/\r?\n/)) {
    const line = rawLine.length > MEMORY_CHUNK_CHARS ? rawLine.slice(0, MEMORY_CHUNK_CHARS) : rawLine
    if (current && current.length + line.length + 1 > MEMORY_CHUNK_CHARS) pushCurrent()
    current = current ? `${current}\n${line}` : line
  }
  pushCurrent()
  return chunks
}

function memoryDedupeKey(m: { title: string; content: string }): string {
  return m.content
    .toLowerCase()
    .replace(/[\s，。,.；;：:！!？?、"'“”‘’()（）\-—]/g, '')
    .slice(0, 200)
}

function dedupeMemories(
  list: Array<{ title: string; category: string; content: string }>,
): Array<{ title: string; category: string; content: string }> {
  const seen = new Map<string, { title: string; category: string; content: string }>()
  for (const item of list) {
    const title = String(item.title || '').trim() || '基础记忆'
    const content = String(item.content || '').trim()
    if (!content) continue
    const key = memoryDedupeKey({ title, content })
    const prev = seen.get(key)
    if (!prev || content.length > prev.content.length) {
      seen.set(key, { title, category: String(item.category || '事实').trim() || '事实', content })
    }
  }
  return Array.from(seen.values()).slice(0, MEMORY_MAX_ENTRIES)
}

async function importMemories() {
  const text = memoryText.value.trim()
  if ((!text && !memoryFiles.value.length) || memoryBusy.value) return
  memoryBusy.value = true
  memoryError.value = ''
  memoryNotice.value = ''
  memoryProgress.value = '正在读取资料…'
  try {
    const blocks: string[] = []
    if (text) blocks.push(text)
    for (const file of memoryFiles.value) {
      const extracted = (await api.knowledgeExtractText(file)) as { text?: string } | undefined
      const content = String(extracted?.text || '').trim()
      if (content) blocks.push(`【资料：${file.name}】\n${content}`)
    }
    if (!blocks.length) throw new Error('没有读取到有效内容，请检查资料后重试')
    const cfg = (await api.llmResolveChatDefault()) as { provider?: string; model?: string } | undefined
    if (!cfg?.provider || !cfg?.model) {
      throw new Error('未配置可用的大模型，请先在「资金与记录 → 大模型 API」中完成配置')
    }
    let chunks = splitMaterial(blocks.join('\n\n'))
    const truncated = chunks.length > MEMORY_MAX_CHUNKS
    if (truncated) chunks = chunks.slice(0, MEMORY_MAX_CHUNKS)
    const collected: Array<{ title: string; category: string; content: string }> = []
    for (let i = 0; i < chunks.length; i += 1) {
      memoryProgress.value = `正在整理第 ${i + 1}/${chunks.length} 段…`
      const raw = (await api.llmChat(
        cfg.provider,
        cfg.model,
        [
          { role: 'system', content: MEMORY_EXTRACT_SYS },
          { role: 'user', content: chunks[i] },
        ],
        2000,
      )) as { content?: unknown } | undefined
      collected.push(...parseMemorySuggestions(String(raw?.content || '')))
    }
    let merged = dedupeMemories(collected)
    if (chunks.length > 1 && merged.length > 1) {
      memoryProgress.value = '正在合并去重…'
      try {
        const raw = (await api.llmChat(
          cfg.provider,
          cfg.model,
          [
            { role: 'system', content: MEMORY_MERGE_SYS },
            { role: 'user', content: JSON.stringify(merged) },
          ],
          2000,
        )) as { content?: unknown } | undefined
        const finalList = parseMemorySuggestions(String(raw?.content || ''))
        if (finalList.length) merged = dedupeMemories(finalList)
      } catch {
        // 合并失败时沿用已抽取并去重的结果
      }
    }
    if (!merged.length) throw new Error('AI 没有整理出可用的记忆条目，请补充材料后重试')
    const now = Date.now()
    const entries: MemoryEntry[] = merged.map((m, i) => ({
      id: `mem-${now.toString(36)}-${i}-${Math.random().toString(36).slice(2, 6)}`,
      title: m.title,
      category: m.category,
      content: m.content,
      enabled: true,
    }))
    emit('add-memories', entries)
    memoryNotice.value = `已自动整理并开启 ${entries.length} 条基础记忆${
      truncated ? `（内容较长，仅处理前 ${MEMORY_MAX_CHUNKS} 段）` : ''
    }，切回「试用员工」即可测试效果。`
    appendMessage({
      role: 'system',
      mode: mode.value,
      content: `已整理并开启 ${entries.length} 条基础记忆：\n${entries
        .map((m, i) => `${i + 1}. [${m.category}] ${m.title}：${m.content}`)
        .join('\n')}`,
    })
    memoryText.value = ''
    memoryFiles.value = []
  } catch (e: unknown) {
    memoryError.value = e instanceof Error ? e.message : String(e)
  } finally {
    memoryBusy.value = false
    memoryProgress.value = ''
  }
}

function switchMode(next: DebugMode) {
  if (sending.value || mode.value === next) return
  mode.value = next
  if (messages.value.length) {
    appendMessage({
      role: 'system',
      mode: next,
      content: next === 'employee' ? '已切换到「试用员工」' : '已切换到「让 AI 修改」',
    })
  }
}

function employeeName(): string {
  return (props.draft.name || 'AI 员工').trim() || 'AI 员工'
}

const PREVIEW_MODE_RULES = [
  '【当前是调试预览模式】你正在与用户进行纯文本对话，当前没有可调用的工具、文件系统或工作区，不能执行任何操作。',
  '请只用自然语言直接回答用户；严禁输出任何 JSON、工具调用参数、工具执行结果、命令记录或「工具执行完成」之类的系统日志。',
  '如果问题需要读取文件、执行工具或操作外部系统才能回答，请用自然语言说明需要用户提供哪些信息，并给出你能给出的初步建议。',
].join('\n')

function buildPreviewSystemPrompt(): string {
  const parts: string[] = []
  const base = String(props.draft.systemPrompt || '').trim()
  if (base) {
    parts.push(base)
  } else {
    parts.push(
      `你是「${employeeName()}」，职能：${props.draft.role || '通用助理'}。场景：${props.draft.scenario || '按用户需求提供帮助'}。`,
    )
  }
  const skills = (props.draft.skills || [])
    .map((s) => `${String(s.name || '').trim()}：${String(s.brief || '').trim()}`)
    .filter((line) => line !== '：')
  if (skills.length) {
    parts.push(`可用能力：\n${skills.map((s) => `- ${s}`).join('\n')}`)
  }
  const memories = (props.memories || [])
    .filter((m) => m.enabled !== false && String(m.content || '').trim())
    .map((m) => `- [${m.category || '事实'}] ${m.title || ''}：${String(m.content || '').trim()}`)
  if (memories.length) {
    parts.push(`【基础记忆】\n${memories.join('\n')}`)
  }
  parts.push(PREVIEW_MODE_RULES)
  return parts.join('\n\n')
}

function looksLikeToolPayload(text: string): boolean {
  const raw = text.trim().replace(/^```(?:json)?\s*/i, '').replace(/\s*```$/, '')
  if (!raw.startsWith('{') && !raw.startsWith('[')) return false
  try {
    const data = JSON.parse(raw)
    const items = Array.isArray(data) ? data : [data]
    return items.some((item) => {
      if (!item || typeof item !== 'object') return false
      const row = item as Record<string, unknown>
      return (
        ('name' in row && 'arguments' in row) ||
        ('tool' in row && ('arguments' in row || 'result' in row)) ||
        ('name' in row && 'status' in row && 'result' in row) ||
        ('tool_call' in row || 'tool_result' in row)
      )
    })
  } catch {
    return false
  }
}

async function askEmployee(): Promise<string> {
  const cfg = (await api.llmResolveChatDefault()) as { provider?: string; model?: string } | undefined
  if (!cfg?.provider || !cfg?.model) {
    throw new Error('未配置可用的大模型，请先在「资金与记录 → 大模型 API」中完成配置')
  }
  const history = messages.value
    .filter(
      (m) =>
        m.mode === 'employee' &&
        (m.role === 'user' || m.role === 'employee') &&
        !(m.role === 'employee' && looksLikeToolPayload(m.content)),
    )
    .slice(-20)
    .map((m) => ({ role: m.role === 'user' ? 'user' : 'assistant', content: m.content }))
  const systemPrompt = buildPreviewSystemPrompt()
  const readContent = (res: unknown): string =>
    String((res as { content?: unknown } | undefined)?.content || '').trim()
  let content = readContent(
    await api.llmChat(cfg.provider, cfg.model, [{ role: 'system', content: systemPrompt }, ...history], 1500),
  )
  if (looksLikeToolPayload(content)) {
    content = readContent(
      await api.llmChat(
        cfg.provider,
        cfg.model,
        [
          { role: 'system', content: systemPrompt },
          ...history,
          { role: 'assistant', content },
          {
            role: 'user',
            content: '请不要输出 JSON、工具调用或工具执行结果，直接用自然语言回答我上面的问题。',
          },
        ],
        1200,
      ),
    )
  }
  if (looksLikeToolPayload(content)) {
    return '当前是调试预览，员工不能调用工具或读取工作区文件。你可以直接描述问题，我会给出建议；正式上岗后员工才会执行工具操作。'
  }
  return content
}

async function refineEmployee(instruction: string): Promise<{ improved_prompt: string; diff_explanation?: string }> {
  const currentPrompt =
    String(props.draft.systemPrompt || '').trim() || buildPreviewSystemPrompt()
  const skills = (props.draft.skills || [])
    .map((s) => `${String(s.name || '').trim()}（${String(s.brief || '').trim()}）`)
    .filter((line) => line !== '（）')
    .join('、')
  const memories = (props.memories || [])
    .filter((m) => m.enabled !== false && String(m.content || '').trim())
    .map((m) => `${String(m.title || '').trim()}: ${String(m.content || '').trim()}`)
    .join('；')
  const roleContext = [
    `${employeeName()} / ${props.draft.role || ''} - ${props.draft.scenario || ''}`.trim(),
    props.draft.industry ? `行业：${props.draft.industry}` : '',
    skills ? `技能：${skills}` : '',
    memories ? `基础记忆：${memories}` : '',
  ]
    .filter(Boolean)
    .join('\n')
    .slice(0, 1500)
  const res = await fetch('/api/workbench/employee-ai/refine-prompt', {
    method: 'POST',
    headers: authJsonHeaders(),
    body: JSON.stringify({
      current_prompt: currentPrompt,
      instruction,
      role_context: roleContext,
    }),
  })
  if (!res.ok) {
    const body = (await res.json().catch(() => ({}))) as { detail?: string }
    throw new Error(body?.detail || `HTTP ${res.status}`)
  }
  const data = (await res.json()) as { improved_prompt?: unknown; diff_explanation?: unknown }
  const improved = String(data?.improved_prompt || '').trim()
  if (!improved) throw new Error('AI 没有返回可用的修改结果')
  return { improved_prompt: improved, diff_explanation: String(data?.diff_explanation || '').trim() }
}

function errText(e: unknown): string {
  return e instanceof Error ? e.message : String(e)
}

async function send() {
  const text = input.value.trim()
  if (!text || sending.value) return
  const currentMode = mode.value
  input.value = ''
  appendMessage({ role: 'user', mode: currentMode, content: text })
  sending.value = true
  try {
    if (currentMode === 'employee') {
      const reply = await askEmployee()
      appendMessage({
        role: 'employee',
        mode: 'employee',
        content: reply || '（员工没有返回内容，请再试一次）',
      })
    } else {
      const result = await refineEmployee(text)
      emit('update-system-prompt', result.improved_prompt)
      appendMessage({
        role: 'ai',
        mode: 'adjust',
        content: result.diff_explanation || '已按你的要求更新了员工的工作说明。',
        changed: true,
      })
      if (props.saveManifest) {
        const saved = await props.saveManifest().catch((e: unknown) => ({
          ok: false,
          error: errText(e),
          version: undefined as string | undefined,
        }))
        if (!saved.ok) {
          appendMessage({
            role: 'system',
            mode: 'adjust',
            content: `修改已生效，但保存草稿失败：${saved.error || '未知错误'}`,
          })
        } else {
          const versionText = saved.version ? `并保存草稿（v${saved.version}）` : ''
          appendMessage({
            role: 'system',
            mode: 'adjust',
            content: `已更新员工工作说明${versionText}，可切回「试用员工」看看效果。`,
          })
        }
      } else {
        appendMessage({
          role: 'system',
          mode: 'adjust',
          content: '已更新员工工作说明，可切回「试用员工」看看效果。',
        })
      }
    }
  } catch (e: unknown) {
    appendMessage({
      role: currentMode === 'employee' ? 'employee' : 'ai',
      mode: currentMode,
      content: `出错了：${errText(e)}`,
    })
  } finally {
    sending.value = false
    scrollToBottom()
  }
}

function onEnter(e: KeyboardEvent) {
  if (e.isComposing) return
  e.preventDefault()
  void send()
}

defineExpose({ mode, input, messages, sending, send, switchMode })
</script>

<template>
  <section class="emp-debug" aria-label="员工调试对话">
    <header class="emp-debug__head">
      <div class="emp-debug__title-row">
        <button type="button" class="emp-debug__back" @click="emit('back')">← 返回草稿</button>
        <div class="emp-debug__title">
          <strong>{{ employeeName() }}</strong>
          <span class="emp-debug__badge">调试中</span>
        </div>
        <button
          type="button"
          class="emp-debug__memory-toggle"
          :aria-expanded="memoryPanelOpen"
          @click="memoryPanelOpen = !memoryPanelOpen"
        >
          {{ memoryPanelOpen ? '收起记忆加载' : '记忆加载' }}
        </button>
      </div>
      <div v-if="memoryPanelOpen" class="emp-debug__memory-panel">
        <p class="emp-debug__memory-hint">
          粘贴业务资料或上传文件，AI 会自动整理成基础记忆并开启，随后切回「试用员工」即可测试。
        </p>
        <textarea
          v-model="memoryText"
          class="emp-debug__input emp-debug__memory-text"
          rows="4"
          placeholder="把资料内容粘贴到这里，例如退换货规则、FAQ、话术…"
          :disabled="memoryBusy"
        />
        <div
          class="emp-debug__upload"
          :class="{ 'emp-debug__upload--over': memoryDragOver, 'emp-debug__upload--busy': memoryBusy }"
          role="button"
          tabindex="0"
          aria-label="选择或拖拽文件上传"
          @click="!memoryBusy && memoryFileInput?.click()"
          @keydown.enter.prevent="!memoryBusy && memoryFileInput?.click()"
          @keydown.space.prevent="!memoryBusy && memoryFileInput?.click()"
          @dragover.prevent="memoryDragOver = true"
          @dragleave.prevent="memoryDragOver = false"
          @drop.prevent="onMemoryFileDrop"
        >
          <input
            ref="memoryFileInput"
            class="emp-debug__upload-input"
            type="file"
            multiple
            :accept="MEMORY_ACCEPT"
            @change="onMemoryFilePick"
          />
          <span class="emp-debug__upload-icon" aria-hidden="true">⬆</span>
          <span class="emp-debug__upload-title">
            {{
              memoryDragOver
                ? '松开即可添加文件'
                : memoryBusy
                  ? '正在整理资料…'
                  : '点击选择文件，或把资料拖拽到这里'
            }}
          </span>
          <span class="emp-debug__upload-sub">支持 txt / md / docx / pdf / xlsx / csv，可多选</span>
        </div>
        <ul v-if="memoryFiles.length" class="emp-debug__file-list">
          <li v-for="(file, idx) in memoryFiles" :key="`${file.name}-${idx}`" class="emp-debug__file">
            <span class="emp-debug__file-icon" aria-hidden="true">📄</span>
            <span class="emp-debug__file-name" :title="file.name">{{ file.name }}</span>
            <span class="emp-debug__file-size">{{ formatFileSize(file.size) }}</span>
            <button
              type="button"
              class="emp-debug__file-remove"
              :aria-label="`移除 ${file.name}`"
              :disabled="memoryBusy"
              @click.stop="removeMemoryFile(idx)"
            >
              ×
            </button>
          </li>
        </ul>
        <div v-if="enabledMemories.length" class="emp-debug__mem-saved">
          <div class="emp-debug__mem-saved-title">已开启记忆（{{ enabledMemories.length }}）</div>
          <ul class="emp-debug__mem-saved-list">
            <li v-for="(m, i) in enabledMemories" :key="i" class="emp-debug__mem-saved-item">
              <span class="emp-debug__mem-saved-cat">{{ m.category || '事实' }}</span>
              <strong class="emp-debug__mem-saved-name">{{ m.title || '基础记忆' }}</strong>
              <span class="emp-debug__mem-saved-content">{{ m.content }}</span>
            </li>
          </ul>
        </div>
        <div class="emp-debug__memory-actions">
          <button
            type="button"
            class="btn btn-primary emp-debug__memory-import"
            :disabled="memoryBusy || (!memoryText.trim() && !memoryFiles.length)"
            @click="importMemories"
          >
            {{ memoryBusy ? '整理中…' : '导入并整理记忆' }}
          </button>
          <span v-if="memoryProgress" class="emp-debug__memory-progress">{{ memoryProgress }}</span>
          <span v-if="memoryError" class="emp-debug__memory-error" role="alert">{{ memoryError }}</span>
          <span v-if="memoryNotice" class="emp-debug__memory-notice">{{ memoryNotice }}</span>
        </div>
      </div>
      <div class="emp-debug__modes" role="tablist" aria-label="调试模式">
        <button
          type="button"
          role="tab"
          class="emp-debug__mode"
          :class="{ 'emp-debug__mode--active': mode === 'employee' }"
          :aria-selected="mode === 'employee'"
          @click="switchMode('employee')"
        >
          试用员工
        </button>
        <button
          type="button"
          role="tab"
          class="emp-debug__mode"
          :class="{ 'emp-debug__mode--active': mode === 'adjust' }"
          :aria-selected="mode === 'adjust'"
          @click="switchMode('adjust')"
        >
          让 AI 修改
        </button>
      </div>
    </header>

    <div ref="threadRef" class="emp-debug__thread" aria-live="polite">
      <p v-if="!messages.length" class="emp-debug__hint">
        {{
          mode === 'employee'
            ? `直接用问题试试「${employeeName()}」的回复效果；不满意可切到「让 AI 修改」告诉它怎么改。`
            : '告诉 AI 想怎么改这位员工，例如“回答更简短”“超过 500 元的退款必须转人工”。'
        }}
      </p>
      <template v-for="m in messages" :key="m.id">
        <div v-if="m.role === 'system'" class="emp-debug__system">{{ m.content }}</div>
        <div
          v-else
          class="emp-debug__row"
          :class="m.role === 'user' ? 'emp-debug__row--user' : 'emp-debug__row--ai'"
        >
          <span v-if="m.role !== 'user'" class="emp-debug__avatar" aria-hidden="true">
            {{ m.mode === 'adjust' ? 'AI' : '员' }}
          </span>
          <div class="emp-debug__bubble" :class="`emp-debug__bubble--${m.role}`">
            <span v-if="m.role === 'user'" class="emp-debug__bubble-text">{{ m.content }}</span>
            <MessageBody v-else class="emp-debug__markdown" :content="m.content" />
            <span v-if="m.changed" class="emp-debug__changed">已更新工作说明</span>
          </div>
        </div>
      </template>
      <div v-if="sending" class="emp-debug__row emp-debug__row--ai">
        <span class="emp-debug__avatar" aria-hidden="true">{{ mode === 'adjust' ? 'AI' : '员' }}</span>
        <div class="emp-debug__bubble emp-debug__bubble--ai emp-debug__typing">
          {{ mode === 'adjust' ? 'AI 正在修改…' : '员工正在回复…' }}
        </div>
      </div>
    </div>

    <footer class="emp-debug__composer">
      <textarea
        v-model="input"
        class="emp-debug__input"
        rows="2"
        :placeholder="
          mode === 'employee'
            ? '输入你想问员工的问题…（Enter 发送，Shift+Enter 换行）'
            : '说说你想怎么改这位员工…（Enter 发送，Shift+Enter 换行）'
        "
        :disabled="sending"
        @keydown.enter.exact="onEnter"
      />
      <button
        type="button"
        class="btn btn-primary emp-debug__send"
        :disabled="sending || !input.trim()"
        @click="send"
      >
        {{ sending ? '发送中…' : '发送' }}
      </button>
    </footer>
  </section>
</template>

<style scoped>
.emp-debug {
  display: flex;
  flex-direction: column;
  height: min(64vh, 580px);
  min-height: 380px;
  border-radius: 12px;
  overflow: hidden;
  background: var(--wb-surface-elevated, #ffffff);
  border: 1px solid var(--wb-border-default, rgba(0, 0, 0, 0.1));
  color: var(--wb-text-primary, #1f2328);
}

.emp-debug__head {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 10px 14px 8px;
  border-bottom: 1px solid var(--wb-border-default, rgba(0, 0, 0, 0.08));
  background: var(--wb-surface-elevated, #ffffff);
}

.emp-debug__title-row {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

.emp-debug__markdown {
  display: block;
  font: inherit;
  line-height: 1.55;
  color: inherit;
  overflow-wrap: anywhere;
}

.emp-debug__markdown :deep(p) {
  margin: 0 0 0.55em;
}

.emp-debug__markdown :deep(p:last-child) {
  margin-bottom: 0;
}

.emp-debug__markdown :deep(strong) {
  font-weight: 700;
}

.emp-debug__markdown :deep(ul),
.emp-debug__markdown :deep(ol) {
  margin: 0.35em 0;
  padding-left: 1.3em;
}

.emp-debug__markdown :deep(code) {
  font-size: 0.92em;
}

.emp-debug__back {
  border: 1px solid var(--wb-border-default, rgba(0, 0, 0, 0.12));
  background: transparent;
  color: var(--wb-text-secondary, #4b5563);
  border-radius: 999px;
  padding: 4px 10px;
  font-size: 12px;
  cursor: pointer;
}

.emp-debug__back:hover {
  border-color: var(--wb-accent-primary, #6c63ff);
  color: var(--wb-text-primary, #1f2328);
}

.emp-debug__title {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  font-size: 14px;
  min-width: 0;
}

.emp-debug__title strong {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.emp-debug__badge {
  flex: 0 0 auto;
  font-size: 11px;
  padding: 1px 8px;
  border-radius: 999px;
  background: var(--wb-accent-soft, rgba(108, 99, 255, 0.12));
  color: var(--wb-accent-primary, #6c63ff);
}

.emp-debug__memory-toggle {
  margin-left: auto;
  border: 1px solid var(--wb-border-default, rgba(0, 0, 0, 0.12));
  background: transparent;
  color: var(--wb-text-secondary, #4b5563);
  border-radius: 999px;
  padding: 4px 10px;
  font-size: 12px;
  cursor: pointer;
}

.emp-debug__memory-toggle:hover {
  border-color: var(--wb-accent-primary, #6c63ff);
  color: var(--wb-text-primary, #1f2328);
}

.emp-debug__memory-panel {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 10px;
  border-radius: 10px;
  background: var(--wb-surface-sunken, #f7f8fa);
  border: 1px solid var(--wb-border-default, rgba(0, 0, 0, 0.08));
}

.emp-debug__memory-hint {
  margin: 0;
  font-size: 12px;
  line-height: 1.5;
  color: var(--wb-text-muted, #6b7280);
}

.emp-debug__memory-text {
  width: 100%;
  box-sizing: border-box;
}

.emp-debug__upload {
  position: relative;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 4px;
  padding: 16px 12px;
  border: 1.5px dashed var(--wb-border-default, rgba(0, 0, 0, 0.18));
  border-radius: 10px;
  background: var(--wb-surface-elevated, #ffffff);
  cursor: pointer;
  transition: border-color 0.15s ease, background 0.15s ease, transform 0.15s ease;
  text-align: center;
}

.emp-debug__upload:hover,
.emp-debug__upload:focus-visible {
  border-color: var(--wb-accent-primary, #6c63ff);
  background: var(--wb-accent-soft, rgba(108, 99, 255, 0.06));
  outline: none;
}

.emp-debug__upload--over {
  border-color: var(--wb-accent-primary, #6c63ff);
  background: var(--wb-accent-soft, rgba(108, 99, 255, 0.12));
  transform: scale(1.01);
}

.emp-debug__upload--busy {
  opacity: 0.6;
  cursor: progress;
}

.emp-debug__upload-input {
  position: absolute;
  width: 1px;
  height: 1px;
  opacity: 0;
  pointer-events: none;
}

.emp-debug__upload-icon {
  width: 32px;
  height: 32px;
  border-radius: 50%;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  background: var(--wb-accent-soft, rgba(108, 99, 255, 0.12));
  color: var(--wb-accent-primary, #4f46e5);
  font-size: 15px;
  line-height: 1;
}

.emp-debug__upload-title {
  font-size: 12px;
  font-weight: 600;
  color: var(--wb-text-primary, #1f2328);
}

.emp-debug__upload-sub {
  font-size: 11px;
  color: var(--wb-text-muted, #6b7280);
}

.emp-debug__file-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.emp-debug__file {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 6px 8px;
  border-radius: 8px;
  background: var(--wb-surface-elevated, #ffffff);
  border: 1px solid var(--wb-border-default, rgba(0, 0, 0, 0.08));
  font-size: 12px;
}

.emp-debug__file-name {
  flex: 1 1 auto;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--wb-text-primary, #1f2328);
}

.emp-debug__file-size {
  flex: 0 0 auto;
  color: var(--wb-text-muted, #6b7280);
  font-size: 11px;
}

.emp-debug__file-remove {
  flex: 0 0 auto;
  width: 20px;
  height: 20px;
  border: none;
  border-radius: 50%;
  background: rgba(0, 0, 0, 0.06);
  color: var(--wb-text-secondary, #4b5563);
  cursor: pointer;
  line-height: 1;
}

.emp-debug__file-remove:hover {
  background: var(--wb-status-danger, #dc2626);
  color: #ffffff;
}

.emp-debug__mem-saved {
  display: flex;
  flex-direction: column;
  gap: 6px;
  max-height: 180px;
  overflow-y: auto;
  padding: 8px;
  border-radius: 8px;
  background: var(--wb-surface-elevated, #ffffff);
  border: 1px solid var(--wb-border-default, rgba(0, 0, 0, 0.08));
}

.emp-debug__mem-saved-title {
  font-size: 12px;
  font-weight: 600;
  color: var(--wb-text-primary, #1f2328);
}

.emp-debug__mem-saved-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.emp-debug__mem-saved-item {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 4px 6px;
  font-size: 12px;
  line-height: 1.5;
  color: var(--wb-text-secondary, #4b5563);
}

.emp-debug__mem-saved-cat {
  flex: 0 0 auto;
  font-size: 11px;
  padding: 1px 6px;
  border-radius: 999px;
  background: var(--wb-accent-soft, rgba(108, 99, 255, 0.12));
  color: var(--wb-accent-primary, #4f46e5);
}

.emp-debug__mem-saved-name {
  color: var(--wb-text-primary, #1f2328);
}

.emp-debug__mem-saved-content {
  flex: 1 1 100%;
  overflow-wrap: anywhere;
}

.emp-debug__memory-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.emp-debug__memory-progress {
  font-size: 12px;
  color: var(--wb-text-secondary, #4b5563);
}

.emp-debug__memory-error {
  font-size: 12px;
  color: var(--wb-status-danger, #dc2626);
}

.emp-debug__memory-notice {
  font-size: 12px;
  color: var(--wb-accent-primary, #4f46e5);
}

.emp-debug__modes {
  display: inline-flex;
  gap: 4px;
  padding: 3px;
  border-radius: 999px;
  background: var(--wb-surface-sunken, #f0f1f4);
  align-self: flex-start;
}

.emp-debug__mode {
  border: none;
  background: transparent;
  color: var(--wb-text-secondary, #4b5563);
  font-size: 12px;
  padding: 4px 12px;
  border-radius: 999px;
  cursor: pointer;
}

.emp-debug__mode--active {
  background: var(--wb-surface-elevated, #ffffff);
  color: var(--wb-text-primary, #1f2328);
  font-weight: 600;
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.12);
}

.emp-debug__thread {
  flex: 1 1 auto;
  min-height: 0;
  overflow-y: auto;
  padding: 14px;
  display: flex;
  flex-direction: column;
  gap: 10px;
  background: var(--wb-surface-sunken, #ededed);
}

.emp-debug__hint {
  margin: auto 0;
  text-align: center;
  font-size: 12px;
  line-height: 1.6;
  color: var(--wb-text-muted, #6b7280);
  padding: 0 16px;
}

.emp-debug__system {
  align-self: center;
  font-size: 12px;
  line-height: 1.6;
  color: var(--wb-text-secondary, #4b5563);
  background: rgba(0, 0, 0, 0.05);
  padding: 8px 12px;
  border-radius: 10px;
  max-width: 92%;
  text-align: left;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.emp-debug__row {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  max-width: 88%;
}

.emp-debug__row--user {
  align-self: flex-end;
  flex-direction: row-reverse;
}

.emp-debug__row--ai {
  align-self: flex-start;
}

.emp-debug__avatar {
  flex: 0 0 auto;
  width: 28px;
  height: 28px;
  border-radius: 8px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-size: 11px;
  font-weight: 600;
  background: var(--wb-accent-soft, rgba(108, 99, 255, 0.14));
  color: var(--wb-accent-primary, #4f46e5);
}

.emp-debug__bubble {
  padding: 8px 11px;
  border-radius: 10px;
  font-size: 13px;
  line-height: 1.55;
  white-space: pre-wrap;
  word-break: break-word;
  max-width: 100%;
}

.emp-debug__bubble--user {
  background: #95ec69;
  color: #111827;
  border-top-right-radius: 3px;
}

.emp-debug__bubble--employee,
.emp-debug__bubble--ai {
  background: var(--wb-surface-elevated, #ffffff);
  color: var(--wb-text-primary, #1f2328);
  border-top-left-radius: 3px;
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.06);
}

.emp-debug__changed {
  display: inline-block;
  margin-top: 6px;
  font-size: 11px;
  padding: 1px 7px;
  border-radius: 999px;
  background: var(--wb-accent-soft, rgba(108, 99, 255, 0.12));
  color: var(--wb-accent-primary, #4f46e5);
}

.emp-debug__typing {
  color: var(--wb-text-muted, #6b7280);
  animation: emp-debug-pulse 1.2s ease-in-out infinite;
}

@keyframes emp-debug-pulse {
  0%,
  100% {
    opacity: 1;
  }
  50% {
    opacity: 0.55;
  }
}

.emp-debug__composer {
  display: flex;
  align-items: flex-end;
  gap: 8px;
  padding: 10px 12px;
  border-top: 1px solid var(--wb-border-default, rgba(0, 0, 0, 0.08));
  background: var(--wb-surface-elevated, #ffffff);
}

.emp-debug__input {
  flex: 1 1 auto;
  min-width: 0;
  resize: none;
  border: 1px solid var(--wb-border-default, rgba(0, 0, 0, 0.14));
  border-radius: 10px;
  background: var(--wb-surface-sunken, #f7f8fa);
  color: var(--wb-text-primary, #1f2328);
  font: inherit;
  font-size: 13px;
  line-height: 1.5;
  padding: 8px 10px;
}

.emp-debug__input:focus {
  outline: none;
  border-color: var(--wb-accent-primary, #6c63ff);
}

.emp-debug__send {
  flex: 0 0 auto;
  min-width: 64px;
}

@media (max-width: 640px) {
  .emp-debug {
    height: min(58vh, 500px);
    min-height: 340px;
  }
  .emp-debug__row {
    max-width: 94%;
  }
}
</style>
