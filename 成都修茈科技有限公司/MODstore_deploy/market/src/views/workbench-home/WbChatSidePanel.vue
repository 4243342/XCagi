<script setup lang="ts">
import { computed, ref } from 'vue'
import type { WorkbenchHomeCtx } from './assemble'

// 对齐桌面端「智能对话」右侧任务 / 会话面板
const props = defineProps<{ wb: WorkbenchHomeCtx }>()
const emit = defineEmits<{ close: [] }>()

const {
  conversations,
  activeConversationId,
  pickConversation,
  _pinConversation,
  _renameConversation,
  _removeConversation,
  persistConversations,
  onWbNewChat,
  wbNav,
  wbSidebar,
  orchestrationSession,
  orchPhase,
  convTimeFormat,
  formatHomeConvTime,
} = props.wb

const activeTab = ref<'task' | 'conversation'>('conversation')

const sortedConversations = computed(() => {
  const list = [...conversations.value]
  list.sort((a, b) => {
    if (Boolean(a.pinned) !== Boolean(b.pinned)) return a.pinned ? -1 : 1
    return Number(b.updatedAt || 0) - Number(a.updatedAt || 0)
  })
  return list
})

type TaskRow = { id: string; title: string; status: string; stepCount: number }

const activeTasks = computed<TaskRow[]>(() => {
  const raw = orchestrationSession.value as unknown
  if (!raw || typeof raw !== 'object') return []
  const s = raw as Record<string, unknown>
  const steps = Array.isArray(s.steps) ? s.steps : []
  const title = String(s.title || s.goal || s.description || '当前制作任务')
  const status = String(s.status || (typeof orchPhase.value === 'string' ? orchPhase.value : '') || '进行中')
  return [{
    id: String(s.session_id || s.id || s.sessionId || 'current'),
    title,
    status,
    stepCount: steps.length,
  }]
})

function syncSidebar() {
  persistConversations()
  try {
    wbSidebar.setConversations(conversations.value)
  } catch {
    /* ignore */
  }
}

function handlePick(id: string) {
  pickConversation(id)
  try {
    wbSidebar.pickConversation?.(id)
  } catch {
    /* ignore */
  }
  if (wbNav.isMobile) emit('close')
}

function handleNewChat() {
  onWbNewChat()
  if (wbNav.isMobile) emit('close')
}

function handlePin(id: string) {
  _pinConversation(id)
  syncSidebar()
}

function handleRename(id: string) {
  const current = conversations.value.find((c) => c.id === id)
  const next = typeof window !== 'undefined' ? window.prompt('重命名对话', current?.title || '新对话') : null
  if (next == null) return
  const trimmed = next.trim()
  if (!trimmed) return
  _renameConversation(id, trimmed)
  syncSidebar()
}

function handleRemove(id: string) {
  _removeConversation(id)
  syncSidebar()
}

function convTime(t: number | string | null | undefined): string {
  const formatted = convTimeFormat ? convTimeFormat(t) : ''
  if (formatted) return formatted
  const num = typeof t === 'number' ? t : Number(t)
  return formatHomeConvTime(Number.isFinite(num) ? num : undefined)
}
</script>

<template>
  <aside class="wb-smart-side-panel" aria-label="任务与会话">
    <header class="wb-smart-side-header">
      <div class="wb-smart-side-tabs" role="tablist" aria-label="任务与会话">
        <button
          type="button"
          role="tab"
          class="wb-smart-side-tab"
          :class="{ 'wb-smart-side-tab--active': activeTab === 'task' }"
          :aria-selected="activeTab === 'task'"
          @click="activeTab = 'task'"
        >
          任务
        </button>
        <button
          type="button"
          role="tab"
          class="wb-smart-side-tab"
          :class="{ 'wb-smart-side-tab--active': activeTab === 'conversation' }"
          :aria-selected="activeTab === 'conversation'"
          @click="activeTab = 'conversation'"
        >
          会话
        </button>
      </div>
      <button type="button" class="wb-smart-side-close" aria-label="收起任务与会话面板" @click="emit('close')">
        收起
      </button>
    </header>

    <div v-if="activeTab === 'task'" class="wb-smart-side-body">
      <ul v-if="activeTasks.length" class="wb-smart-task-list">
        <li v-for="task in activeTasks" :key="task.id" class="wb-smart-task-item">
          <span class="wb-smart-task-title">{{ task.title }}</span>
          <span class="wb-smart-task-meta">{{ task.status }} · {{ task.stepCount }} 步</span>
        </li>
      </ul>
      <p v-else class="wb-smart-side-empty">暂无进行中的任务</p>
    </div>

    <div v-else class="wb-smart-side-body">
      <button type="button" class="wb-smart-side-new" @click="handleNewChat">＋ 新对话</button>
      <ul v-if="sortedConversations.length" class="wb-smart-conv-list">
        <li
          v-for="conv in sortedConversations"
          :key="conv.id"
          class="wb-smart-conv-item"
          :class="{ 'wb-smart-conv-item--active': conv.id === activeConversationId }"
        >
          <button
            type="button"
            class="wb-smart-conv-main"
            :title="conv.title || '新对话'"
            @click="handlePick(conv.id)"
          >
            <span class="wb-smart-conv-title">
              <span v-if="conv.pinned" class="wb-smart-conv-pin" aria-label="已置顶">📌</span>
              {{ conv.title || '新对话' }}
            </span>
            <span class="wb-smart-conv-time">{{ convTime(conv.updatedAt) }}</span>
          </button>
          <div class="wb-smart-conv-actions">
            <button type="button" class="wb-smart-conv-action" :title="conv.pinned ? '取消置顶' : '置顶'" @click.stop="handlePin(conv.id)">
              {{ conv.pinned ? '取消置顶' : '置顶' }}
            </button>
            <button type="button" class="wb-smart-conv-action" title="重命名" @click.stop="handleRename(conv.id)">
              重命名
            </button>
            <button type="button" class="wb-smart-conv-action wb-smart-conv-action--danger" title="删除" @click.stop="handleRemove(conv.id)">
              删除
            </button>
          </div>
        </li>
      </ul>
      <p v-else class="wb-smart-side-empty">暂无历史会话</p>
    </div>
  </aside>
</template>
