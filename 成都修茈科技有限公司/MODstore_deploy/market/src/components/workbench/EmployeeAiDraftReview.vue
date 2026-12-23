<template>
  <section
    class="emp-draft-review"
    :class="{ 'emp-draft-review--embedded': embedded, 'emp-draft-review--debug': debugOpen }"
    role="region"
    aria-label="AI 制作草稿审核"
  >
    <!-- 调试对话空间 -->
    <EmployeeDebugChat
      v-if="debugOpen"
      :draft="draft"
      :memories="memories"
      :save-manifest="saveManifest"
      @back="debugOpen = false"
      @update-system-prompt="onUpdateSystemPrompt"
      @add-memories="onAddMemories"
    />

    <template v-else>
      <!-- 顶部标题栏 -->
      <header class="emp-draft-head">
        <div class="emp-draft-title-row">
          <h2 class="emp-draft-title">AI 制作草稿</h2>
          <button
            v-if="!embedded"
            type="button"
            class="emp-draft-close"
            aria-label="关闭"
            @click="$emit('close')"
          >
            ×
          </button>
        </div>
        <p class="emp-draft-sub muted small">
          {{ statusLabel }}
          <button
            v-if="status.phase === 'running'"
            type="button"
            class="btn btn-sm btn-ghost emp-draft-stop"
            @click="$emit('cancel')"
          >
            停止
          </button>
        </p>
      </header>

      <!-- 流水线进度条 -->
      <div class="emp-draft-progress-track" role="progressbar" :aria-valuenow="doneCount" :aria-valuemax="STAGE_KEYS.length">
        <div
          v-for="k in STAGE_KEYS"
          :key="k"
          class="emp-draft-pip"
          :class="{
            'emp-draft-pip--done': stages[k].status === 'done',
            'emp-draft-pip--running': stages[k].status === 'running',
            'emp-draft-pip--error': stages[k].status === 'error',
          }"
          :title="STAGE_LABELS[k]"
        />
      </div>

      <!-- 进行中的子提示 -->
      <p v-if="progressMessages.length" class="emp-draft-progress-msg muted small">
        {{ progressMessages[progressMessages.length - 1] }}
      </p>

      <!-- 致命错误 -->
      <div v-if="status.phase === 'error' && status.fatalError" class="emp-draft-fatal" role="alert">
        <strong>生成失败：</strong>{{ status.fatalError }}
        <button type="button" class="btn btn-sm btn-primary emp-draft-retry" @click="$emit('retry')">重新生成</button>
      </div>

      <!-- 8 张模块卡片（仅在有数据时显示） -->
      <DraftStageCards
        v-if="status.phase !== 'idle'"
        :stages="stages"
        :progress-messages="progressMessages"
        :workflow-needs-sandbox="workflowNeedsSandbox"
        :sandbox-workflow-id="sandboxWorkflowId"
        :refine-loading="refineLoading"
        :refine-error="refineError"
        :refine-diff="refineDiff"
        @edit-json="editV2Json"
        @refine="openRefinePrompt"
      />

      <!-- JSON 编辑器弹窗 -->
      <div v-if="jsonEditTarget" class="emp-json-modal" @click.self="jsonEditTarget = null">
        <div class="emp-json-modal-inner">
          <h3 class="emp-json-modal-title">编辑 {{ jsonEditTarget }}</h3>
          <textarea v-model="jsonEditContent" class="emp-json-editor" rows="16" spellcheck="false" />
          <p v-if="jsonEditError" class="emp-card-err">{{ jsonEditError }}</p>
          <div class="emp-json-modal-actions">
            <button type="button" class="btn btn-primary" @click="applyJsonEdit">应用</button>
            <button type="button" class="btn" @click="jsonEditTarget = null">取消</button>
          </div>
        </div>
      </div>

      <!-- 底部操作栏 -->
      <footer class="emp-draft-footer">
        <div v-if="publishError" class="emp-card-err">{{ publishError }}</div>
        <div class="emp-draft-footer-actions">
          <button
            type="button"
            class="btn btn-primary emp-publish-btn"
            :disabled="!canPublish || publishLoading"
            @click="enterDebug"
          >
            {{ publishLoading ? '保存中…' : '进入调试' }}
          </button>
          <button v-if="!embedded" type="button" class="btn btn-ghost" @click="$emit('close')">关闭</button>
        </div>
      </footer>
    </template>
  </section>
</template>

<script setup lang="ts">
// 拆分后本文件为组装入口（façade）：8 张模块卡片在 ./employee-ai-draft-review/DraftStageCards.vue，
// 草稿表单 / JSON 编辑 / AI 优化 / 保存调试 composables 在 ./employee-ai-draft-review/，样式在 ./employee-ai-draft-review/employeeAiDraftReview.css。
import { computed, provide, ref } from 'vue'
import { useWorkbenchStore } from '../../stores/workbench'
import type { PipelineStages } from '../../composables/useEmployeeAiDraft'
import DraftStageCards from './employee-ai-draft-review/DraftStageCards.vue'
import EmployeeDebugChat from './employee-ai-draft-review/EmployeeDebugChat.vue'
import {
  badgeClassFor,
  badgeTextFor,
  cardClassFor,
  EMP_DRAFT_FORM_KEY,
  fmtJson as fmtJsonHelper,
  STAGE_KEYS,
  STAGE_LABELS,
} from './employee-ai-draft-review/employeeDraftReviewHelpers'
import { useDraftForm } from './employee-ai-draft-review/useDraftForm'
import { useV2JsonEditor } from './employee-ai-draft-review/useV2JsonEditor'
import { usePromptRefine } from './employee-ai-draft-review/usePromptRefine'
import { useDraftPublish } from './employee-ai-draft-review/useDraftPublish'

const props = withDefaults(
  defineProps<{
    /** 嵌入侧栏时收紧布局并隐藏关闭按钮 */
    embedded?: boolean
    /** 可选：转人工通知的企业微信群机器人 Webhook URL，写入 manifest.actions.wechat_notify */
    handoffWebhook?: string
    /** 可选：基础记忆，调试对话时作为员工背景知识 */
    memories?: Array<{ title?: string; category?: string; content?: string; enabled?: boolean }>
  }>(),
  { embedded: false, handoffWebhook: '', memories: () => [] },
)

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'retry'): void
  (e: 'cancel'): void
  (e: 'published', modId: string): void
  (e: 'add-memories', memories: Array<{ id: string; title: string; category: string; content: string; enabled: boolean }>): void
}>()

const wb = useWorkbenchStore()

const stages = wb.employeeDraftStages
const status = wb.employeeDraftStatus
const progressMessages = wb.employeeDraftProgressMessages

const debugOpen = ref(false)

// ── draft (editable copy of pipeline output) ─────────────────────────────────

const { draft } = useDraftForm(stages)
provide(EMP_DRAFT_FORM_KEY, draft.value)

// ── stage metadata & card helpers（测试兼容面：既有测试经 setupState 访问） ──

const cardClass = (stage: keyof PipelineStages) => cardClassFor(stages, stage)
const badgeClass = (stage: keyof PipelineStages) => badgeClassFor(stages, stage)
const badgeText = (stage: keyof PipelineStages) => badgeTextFor(stages, stage)
const fmtJson = fmtJsonHelper

const doneCount = computed(() => STAGE_KEYS.filter((k) => stages[k].status === 'done').length)

const statusLabel = computed(() => {
  if (status.phase === 'idle') return '等待开始'
  if (status.phase === 'running') {
    const label = STAGE_LABELS[status.current] || status.current || '准备中'
    const elapsed = status.elapsedS && status.elapsedS > 0 ? ` · ${status.elapsedS}s` : ''
    return `正在处理：${label}…${elapsed}`
  }
  if (status.phase === 'done') return '草稿已就绪，可进入调试看看效果'
  return `失败：${status.fatalError}`
})

const canPublish = computed(() => status.phase === 'done' && !!status.manifest)

const workflowNeedsSandbox = computed(() => {
  const meta = (status.manifest as Record<string, unknown> | null)?.employee_config_v2 as
    | Record<string, unknown>
    | undefined
  return !!(meta?.metadata as Record<string, unknown> | undefined)?.workflow_needs_sandbox
})

const sandboxWorkflowId = computed(() => {
  const wfData = stages.resolve_workflow.data
  return wfData?.workflow_id ?? null
})

// ── JSON inline editor / AI refine / publish ─────────────────────────────────

const { jsonEditTarget, jsonEditContent, jsonEditError, v2Override, editV2Json, applyJsonEdit } = useV2JsonEditor(stages)

const { refineLoading, refineError, refineDiff, openRefinePrompt } = usePromptRefine(draft)

const { publishLoading, publishError, publish, saveManifest } = useDraftPublish({
  status,
  draft,
  v2Override,
  canPublish,
  emitPublished: (modId: string) => emit('published', modId),
  handoffWebhook: computed(() => props.handoffWebhook || ''),
  memories: computed(() => props.memories || []),
})

async function enterDebug() {
  const ok = await publish()
  if (ok) debugOpen.value = true
}

function onUpdateSystemPrompt(prompt: string) {
  draft.value.systemPrompt = prompt
}

function onAddMemories(
  memories: Array<{ id: string; title: string; category: string; content: string; enabled: boolean }>,
) {
  emit('add-memories', memories)
}
</script>

<style scoped src="./employee-ai-draft-review/employeeAiDraftReview.css"></style>
