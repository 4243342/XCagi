<template>
  <section class="simple-maker" aria-label="制作 AI 员工">
    <header class="simple-maker__top" :class="{ 'simple-maker__top--wide': activeTab === 'memory' }">
      <h1 class="simple-maker__title">制作 AI 员工</h1>
      <nav class="simple-maker__tabs" role="tablist" aria-label="员工制作步骤">
        <button
          v-for="tab in tabs"
          :key="tab.key"
          type="button"
          role="tab"
          class="maker-tab"
          :class="{ 'maker-tab--active': activeTab === tab.key }"
          :aria-selected="activeTab === tab.key"
          @click="switchTab(tab.key)"
        >
          {{ tab.label }}
          <span v-if="tab.key === 'memory' && baseMemories.length" class="maker-tab__badge">{{ baseMemories.length }}</span>
          <span v-else-if="tab.key === 'draft' && draftPhaseLabel" class="maker-tab__badge">{{ draftPhaseLabel }}</span>
          <span v-else-if="tab.key === 'history' && historyItems.length" class="maker-tab__badge">{{ historyItems.length }}</span>
        </button>
      </nav>
    </header>

    <!-- 需求与文件 -->
    <div v-show="activeTab === 'requirement'" class="simple-maker__body">
      <div class="maker-card maker-card--narrow">
        <div class="maker-templates" role="group" aria-label="常见员工模板">
          <button
            v-for="tpl in QUICK_TEMPLATES"
            :key="tpl.label"
            type="button"
            class="maker-chip"
            :disabled="busy"
            @click="applyTemplate(tpl.prompt)"
          >
            {{ tpl.label }}
          </button>
        </div>

        <label class="sr-only" for="maker-requirement">描述这个员工要做什么</label>
        <textarea
          id="maker-requirement"
          v-model="requirement"
          class="field-textarea maker-requirement"
          rows="5"
          :disabled="busy"
          placeholder="描述这个员工要做什么，例如：查订单、答退换货，退款转人工…"
        />

        <div class="maker-utility-row">
          <div class="maker-upload">
            <input
              ref="fileInputRef"
              type="file"
              class="maker-file-input"
              data-testid="maker-file-input"
              :accept="DIRECT_AND_VISION_ACCEPT"
              multiple
              :disabled="busy"
              @change="onFilesChange"
            />
            <button
              type="button"
              class="btn maker-upload__btn"
              :disabled="busy"
              title="支持 PDF / Word / Excel / 图片 / TXT，单个 ≤ 100MB"
              @click="openFilePicker"
            >
              ＋ 上传资料
            </button>
            <span class="maker-hint">≤ 100MB</span>
          </div>

          <details class="maker-more">
            <summary class="maker-more__summary">更多设置</summary>
            <div class="maker-handoff">
              <label class="field-label" for="maker-handoff">转人工通知</label>
              <input
                id="maker-handoff"
                v-model="handoffWebhook"
                class="field-input"
                type="url"
                :disabled="busy"
                placeholder="企业微信群机器人 Webhook URL"
              />
            </div>
          </details>
        </div>

        <ul v-if="files.length" class="maker-files" aria-label="已选文件">
          <li v-for="f in files" :key="f.id" class="maker-file">
            <span class="maker-file__name" :title="f.name">{{ f.name }}</span>
            <span class="maker-file__size">{{ f.size }}</span>
            <span v-if="f.status === 'extracting'" class="maker-file__status">读取中…</span>
            <span v-else-if="f.status === 'error'" class="maker-file__status maker-file__status--err" :title="f.error">读取失败</span>
            <button type="button" class="maker-icon-btn" :disabled="busy" aria-label="移除文件" @click="removeFile(f.id)">✕</button>
          </li>
        </ul>

        <p v-if="baseMemories.length" class="maker-memory-hint">
          已添加 {{ baseMemories.length }} 条记忆
          <button type="button" class="maker-link" @click="activeTab = 'memory'">查看</button>
        </p>
        <p v-if="errorText" class="maker-error" role="alert">{{ errorText }}</p>
        <p v-if="busy" class="maker-busy-hint">生成通常需要数分钟，请保持页面在前台；断线后会自动续接进度。</p>

        <div class="maker-actions">
          <button type="button" class="btn btn-primary maker-submit" :disabled="busy || !requirement.trim()" @click="submit">
            {{ busy ? '生成中…' : '生成员工' }}
          </button>
        </div>
      </div>
    </div>

    <!-- 基础记忆 -->
    <div v-show="activeTab === 'memory'" class="simple-maker__body">
      <div class="memory-layout">
        <div class="maker-card memory-chat">
          <div class="maker-card__head">
            <h2 class="maker-card__title">AI 整理</h2>
          </div>

          <BubbleList
            class="memory-bubbles"
            :list="bubbleList"
            max-height="260px"
            auto-scroll
            show-back-button
          />

          <div class="memory-files">
            <Attachments
              :items="memoryAttachmentItems"
              :auto-upload="false"
              overflow="wrap"
              :limit="MAX_MEMORY_FILES"
              @upload-change="onMemoryAttachUpload"
              @delete-card="onMemoryAttachDelete"
            />
            <span class="maker-hint">≤ 100MB · 最多 6 个</span>
          </div>

          <div class="memory-compose">
            <XSender
              ref="memorySenderRef"
              class="memory-sender"
              placeholder="输入业务规则或话术…"
              :loading="memoryThinking"
              :disabled="memoryBusy"
              :clearable="true"
              @submit="onSenderSubmit"
              @paste-file="onSenderPasteFile"
            />
            <div class="memory-actions-row">
              <button type="button" class="btn btn-primary" :disabled="memoryBusy" @click="summarizeMemories">
                {{ memoryThinking ? '总结中…' : '总结成基础记忆' }}
              </button>
            </div>
          </div>
          <p v-if="memoryError" class="maker-error" role="alert">{{ memoryError }}</p>
        </div>

        <div class="maker-card memory-side">
          <div class="maker-card__head maker-card__head--row">
            <h2 class="maker-card__title">规则列表</h2>
            <button type="button" class="btn maker-secondary-btn maker-btn-sm" :disabled="memoryBusy" @click="addManualMemoryDraft">
              ＋ 手动添加
            </button>
          </div>

          <div class="memory-quick-rules" role="group" aria-label="常见规则一键添加">
            <button
              v-for="rule in QUICK_RULES"
              :key="rule.title"
              type="button"
              class="maker-chip"
              :disabled="memoryBusy"
              @click="addQuickRule(rule)"
            >
              {{ rule.title }}
            </button>
          </div>

          <div v-if="memoryDrafts.length" class="memory-drafts">
            <div v-for="m in memoryDrafts" :key="m.id" class="memory-draft">
              <label class="memory-draft__check">
                <input v-model="m.enabled" type="checkbox" />
                <input v-model="m.title" class="field-input memory-draft__title" placeholder="规则标题" />
                <select v-model="m.category" class="field-select memory-draft__cat">
                  <option v-for="c in MEMORY_CATEGORIES" :key="c" :value="c">{{ c }}</option>
                </select>
                <button type="button" class="maker-icon-btn" aria-label="删除记忆" @click="removeDraft(m.id)">✕</button>
              </label>
              <textarea v-model="m.content" class="field-textarea" rows="2" placeholder="具体内容" />
            </div>
            <div class="maker-actions">
              <button type="button" class="btn btn-primary" :disabled="memoryBusy || !enabledDrafts.length" @click="confirmMemories">
                {{ memoryBusy ? '写入中…' : `确认写入 (${enabledDrafts.length})` }}
              </button>
            </div>
          </div>
          <Welcome
            v-else
            title="暂无规则"
            description=""
            variant="borderless"
            class="memory-welcome"
          />

          <div v-if="baseMemories.length" class="memory-saved">
            <h3 class="memory-saved__title">已记住（{{ baseMemories.length }}）</h3>
            <div v-for="m in baseMemories" :key="m.id" class="memory-saved__item">
              <div class="memory-saved__item-head">
                <ElTag size="small" effect="plain" round>{{ m.category }}</ElTag>
                <strong>{{ m.title }}</strong>
                <button type="button" class="maker-icon-btn" aria-label="删除基础记忆" @click="removeBaseMemory(m.id)">✕</button>
              </div>
              <p class="memory-saved__content">{{ m.content }}</p>
            </div>
          </div>
          <p v-if="memoryNotice" class="memory-notice">{{ memoryNotice }}</p>
        </div>
      </div>
      <div v-if="requirement.trim()" class="maker-memory-footer">
        <button type="button" class="btn btn-primary" :disabled="busy" @click="submit">
          {{ busy ? '生成中…' : '生成员工' }}
        </button>
      </div>
    </div>

    <!-- 生成结果 -->
    <div v-show="activeTab === 'draft'" class="simple-maker__body">
      <div v-if="!hasDraft" class="maker-card maker-card--narrow maker-empty-draft">
        <p>还没有生成员工</p>
        <button type="button" class="btn btn-primary" @click="activeTab = 'requirement'">去填写需求</button>
      </div>
      <EmployeeAiDraftReview
        v-else
        embedded
        class="simple-maker__review"
        :handoff-webhook="handoffWebhook"
        :memories="baseMemories"
        @add-memories="onDebugAddMemories"
        @retry="retry"
        @cancel="cancelGeneration"
        @published="onPublished"
      />
      <div v-if="onboardSteps.length" class="maker-onboard" aria-live="polite">
        <div class="maker-onboard__head">
          <strong>上岗进度</strong>
          <span v-if="onboardSummary" class="maker-onboard__summary">{{ onboardSummary }}</span>
        </div>
        <ol class="maker-onboard__steps">
          <li
            v-for="step in onboardSteps"
            :key="step.key"
            class="maker-onboard__step"
            :class="`maker-onboard__step--${step.status}`"
          >
            <span class="maker-onboard__dot" aria-hidden="true" />
            <span class="maker-onboard__label">{{ step.label }}</span>
            <span v-if="step.detail" class="maker-onboard__detail">{{ step.detail }}</span>
            <template v-if="step.key === 'bench'">
              <button
                type="button"
                class="btn maker-secondary-btn maker-btn-sm maker-onboard__bench-retry"
                :disabled="benchRunning || !onboardEmployeeId"
                @click="retryBenchmark"
              >
                {{ benchRunning ? '评测中…' : '重试基准测试' }}
              </button>
              <button
                type="button"
                class="btn maker-secondary-btn maker-btn-sm maker-onboard__bench-view"
                @click="activeTab = 'bench'"
              >
                查看报告
              </button>
            </template>
          </li>
        </ol>
      </div>
    </div>

    <!-- 基准测试 -->
    <div v-show="activeTab === 'bench'" class="simple-maker__body">
      <div class="maker-card maker-card--narrow maker-bench">
        <div class="maker-card__head maker-card__head--row">
          <h2 class="maker-card__title">基准测试</h2>
          <div class="maker-bench__head-actions">
            <button
              type="button"
              class="btn btn-primary maker-bench__run"
              :disabled="benchRunning || !onboardEmployeeId"
              @click="retryBenchmark"
            >
              {{ benchRunning ? `评测中 ${benchElapsed}s` : benchTested ? '重新测试' : '开始基准测试' }}
            </button>
            <button
              type="button"
              class="btn maker-secondary-btn maker-bench__auto"
              :disabled="benchRunning || autoFixRunning || Boolean(benchOptimizingKey) || !onboardEmployeeId"
              @click="runAutoOptimizeAndBench"
            >
              {{ autoFixRunning ? `一键优化中 ${benchElapsed}s` : '一键优化并重新测' }}
            </button>
          </div>
        </div>
        <p v-if="!onboardEmployeeId" class="maker-hint">
          请先在「员工草稿」保存并发布一次员工，系统会自动执行基准测试。
        </p>
        <template v-else>
          <div v-if="benchRunning" class="maker-bench__running" role="status" aria-live="polite">
            <span class="maker-bench__spinner" aria-hidden="true" />
            <div class="maker-bench__running-body">
              <strong>基准测试进行中 · 已耗时 {{ benchElapsed }}s</strong>
              <p class="maker-hint">
                正在依次执行：生成测试任务 → 执行测试任务并评分 → 六维质量评估。通常需要 30 秒到 3 分钟，请保持页面打开，完成后会自动展示报告。
              </p>
            </div>
          </div>
          <p v-else class="maker-bench__status">{{ benchStatusText }}</p>
          <p v-if="benchError" class="maker-error" role="alert">{{ benchError }}</p>
          <p v-if="benchOptimizeNotice" class="maker-bench__optimize-notice">{{ benchOptimizeNotice }}</p>
          <p v-if="benchOptimizeError" class="maker-error" role="alert">{{ benchOptimizeError }}</p>
          <div v-if="autoFixRunning || autoFixRounds.length || autoFixSummary" class="maker-bench__autofix">
            <p class="maker-hint">目标：六维总分 ≥70 且每维 ≥60。每轮只修改工作说明/配置，并用同一组考题真实重测，不修改分数。</p>
            <ul v-if="autoFixRounds.length" class="maker-bench__autofix-list">
              <li v-for="r in autoFixRounds" :key="r.round">
                第 {{ r.round }} 轮：{{ r.summary }} → 重测总分 {{ r.overall.toFixed(1) }}、最低维 {{ r.minScore }} 分（{{ r.passed ? '已通关' : '未通关' }}）
              </li>
            </ul>
            <p v-if="autoFixSummary" class="maker-bench__optimize-notice">{{ autoFixSummary }}</p>
          </div>
          <div v-if="benchReport" class="maker-bench__report">
            <EmployeeSixDimPanel
              :report="benchReport"
              title=""
              :show-grade-scale="true"
              :show-optimize="true"
              :optimize-disabled="benchRunning || Boolean(benchOptimizingKey)"
              @optimize="optimizeDimension"
            />
          </div>
          <p v-else-if="benchTested && !benchRunning" class="maker-hint">
            本次基准测试未返回六维评估报告{{ benchLlmError ? `（${benchLlmError}）` : '' }}。
          </p>
        </template>
        <div class="maker-bench__local">
          <strong class="maker-bench__local-title">本机自用（不上架市场）</strong>
          <p class="maker-hint">
            草稿默认只在你的账号草稿库与桌面宿主内使用，不会出现在公开市场；基准分数仅供参考，不阻挡本机自用。
          </p>
          <label class="maker-bench__local-label" for="maker-host-base-url">桌面宿主地址</label>
          <input
            id="maker-host-base-url"
            v-model="hostBaseUrl"
            type="text"
            class="maker-bench__host-input"
            placeholder="如 http://电脑IP:端口（留空则使用服务端 FHD_BASE_URL）"
          >
          <div class="maker-bench__local-actions">
            <button
              type="button"
              class="btn btn-primary maker-bench__push"
              :disabled="pushingHost || !onboardEmployeeId"
              @click="pushToHost"
            >
              {{ pushingHost ? '正在推送…' : '保存并推送到本机宿主' }}
            </button>
            <button
              type="button"
              class="btn maker-secondary-btn maker-bench__export"
              :disabled="exportingPack"
              @click="downloadPack"
            >
              {{ exportingPack ? '打包下载中…' : '下载员工包 (.xcemp)' }}
            </button>
          </div>
          <p v-if="localUseNotice" class="maker-bench__optimize-notice">{{ localUseNotice }}</p>
          <p v-if="localUseError" class="maker-error" role="alert">{{ localUseError }}</p>
        </div>
      </div>
    </div>

    <!-- 历史生成 -->
    <div v-show="activeTab === 'history'" class="simple-maker__body">
      <div class="maker-card maker-card--narrow maker-history">
        <div class="maker-card__head maker-card__head--row">
          <h2 class="maker-card__title">历史生成</h2>
          <button type="button" class="btn maker-secondary-btn maker-btn-sm" :disabled="historyLoading" @click="loadHistory">
            {{ historyLoading ? '加载中…' : '刷新' }}
          </button>
        </div>
        <p v-if="historyError" class="maker-error" role="alert">{{ historyError }}</p>
        <p v-else-if="historyLoading && !historyItems.length" class="maker-hint">加载中…</p>
        <p v-else-if="!historyItems.length" class="maker-hint">还没有历史生成记录，生成一个员工后会记录在这里。</p>
        <ul v-else class="maker-history-list">
          <li v-for="item in historyItems" :key="item.id" class="maker-history-item">
            <div class="maker-history-item__main">
              <div class="maker-history-item__top">
                <strong class="maker-history-item__name">{{ item.name || item.role || 'AI 员工' }}</strong>
                <span v-if="item.role && item.role !== item.name" class="maker-history-item__role">{{ item.role }}</span>
                <span v-if="item.version" class="maker-history-item__version">v{{ item.version }}</span>
                <span class="maker-history-item__time">{{ formatHistoryTime(item.created_at) }}</span>
              </div>
              <p class="maker-history-item__brief" :title="item.brief">{{ item.brief || '（无需求描述）' }}</p>
            </div>
            <button
              type="button"
              class="btn maker-secondary-btn maker-btn-sm maker-history-item__open"
              :disabled="busy || historyOpeningId === item.id"
              @click="openHistoryItem(item)"
            >
              {{ historyOpeningId === item.id ? '打开中…' : '打开草稿' }}
            </button>
          </li>
        </ul>
      </div>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { Attachments, BubbleList, Welcome, XSender } from 'vue-element-plus-x'
import 'vue-element-plus-x/styles/index.css'
import { ElTag } from 'element-plus/es/components/tag/index'
import 'element-plus/theme-chalk/el-tag.css'
import { api } from '../../api'
import { loadPendingEmployeeDraft, useAgentLoop } from '../../composables/useAgentLoop'
import { useWorkbenchStore } from '../../stores/workbench'
import { DIRECT_AND_VISION_ACCEPT, formatDirectFileSize } from '../../utils/directAttachments'
import EmployeeAiDraftReview from './EmployeeAiDraftReview.vue'
import EmployeeSixDimPanel from './EmployeeSixDimPanel.vue'
import type { SixDimensionReport } from '../../types/sixDimension'
import { buildEmployeeBrief, parseMemorySuggestions } from './simpleEmployeeMakerHelpers'
import type { MemoryEntry } from './simpleEmployeeMakerHelpers'

interface PickedFile {
  id: string
  file: File
  name: string
  size: string
  status: 'pending' | 'extracting' | 'done' | 'uploaded' | 'error'
  extracted: string
  error: string
}

interface ChatMessage {
  id: string
  role: 'assistant' | 'user'
  content: string
}

interface EmployeeDraftHistoryItem {
  id: string
  brief: string
  suggested_id: string
  name: string
  role: string
  version?: string
  created_at: number
}

const MAX_MEMORY_FILES = 6
const MAX_FILE_BYTES = 100 * 1024 * 1024
const MAX_FILE_MB = MAX_FILE_BYTES / 1024 / 1024
const MAX_CHAT_FILE_CHARS = 6000
const MEMORY_CATEGORIES = ['事实', '规则', '话术', 'FAQ', '禁用项', '其他']

const QUICK_TEMPLATES = [
  {
    label: '电商售后客服',
    prompt: '做一个电商售后客服员工，负责查询订单物流、解释七天无理由退换货政策；遇到退款、赔偿或情绪激动的投诉直接转人工处理。',
  },
  {
    label: '销售跟进助手',
    prompt: '做一个销售跟进助手，根据客户询盘整理需求要点、生成跟进话术草稿和回访提醒；不擅自承诺折扣或交期。',
  },
  {
    label: '考勤人事助理',
    prompt: '做一个考勤人事助理，协助整理每日考勤记录、标记迟到/缺卡/请假异常并汇总月度报表草稿，确认后由人事导出。',
  },
  {
    label: '单据核对专员',
    prompt: '做一个单据核对专员，从上传的订单、出货单或 Excel 报表中提取关键字段，核对数量与金额差异并列出待人工复核项。',
  },
] as const

const QUICK_RULES = [
  { title: '退款转人工', category: '规则', content: '涉及退款、赔付或重大投诉时，必须说明已记录并转人工客服处理，不得擅自承诺。' },
  { title: '不编造报价交期', category: '禁用项', content: '未在资料或系统中核实的价格、库存与交付日期，一律明确告知“需核实后再回复”，禁止猜测。' },
  { title: '语气简洁礼貌', category: '话术', content: '回复控制在 3 句话以内重点先行，先给结论再补充步骤，保持礼貌专业。' },
] as const

const tabs = computed(() => [
  { key: 'requirement' as const, label: '需求与文件' },
  { key: 'memory' as const, label: '基础记忆' },
  { key: 'draft' as const, label: hasDraft.value ? '员工草稿' : '生成结果' },
  { key: 'bench' as const, label: '基准测试' },
  { key: 'history' as const, label: '历史生成' },
])

type MakerTab = 'requirement' | 'memory' | 'draft' | 'bench' | 'history'
const activeTab = ref<MakerTab>('requirement')

// ── 需求与生成 ─────────────────────────────────────────
const fileInputRef = ref<HTMLInputElement | null>(null)
const requirement = ref('')
const files = ref<PickedFile[]>([])
const busy = ref(false)
const errorText = ref('')
const handoffWebhook = ref('')

type WakeLockSentinelLike = { release?: () => Promise<void> }
let wakeLock: WakeLockSentinelLike | null = null

async function acquireWakeLock() {
  if (typeof navigator === 'undefined' || wakeLock) return
  const lockApi = (navigator as Navigator & {
    wakeLock?: { request: (type: 'screen') => Promise<WakeLockSentinelLike> }
  }).wakeLock
  if (!lockApi) return
  try {
    wakeLock = await lockApi.request('screen')
  } catch {
    wakeLock = null
  }
}

function releaseWakeLock() {
  const lock = wakeLock
  wakeLock = null
  if (lock?.release) void lock.release().catch(() => {})
}

function onVisibilityChange() {
  if (!document.hidden && busy.value) void acquireWakeLock()
}

onMounted(() => {
  document.addEventListener('visibilitychange', onVisibilityChange)
  if (typeof window !== 'undefined' && !requirement.value.trim()) {
    const prefill = (new URLSearchParams(window.location.search).get('brief') || '').trim()
    if (prefill) requirement.value = prefill.slice(0, 2000)
  }
  void resumePendingDraft()
  void loadHistory()
})

onBeforeUnmount(() => {
  document.removeEventListener('visibilitychange', onVisibilityChange)
  releaseWakeLock()
  stopBenchTimer()
})

const agentLoop = useAgentLoop()
const store = useWorkbenchStore()
const hasDraft = computed(() => store.employeeDraftStatus.phase !== 'idle')
const draftPhaseLabel = computed(() => {
  const phase = store.employeeDraftStatus.phase
  if (phase === 'running') return '生成中'
  if (phase === 'error') return '失败'
  if (phase === 'done') return '已生成'
  return ''
})

// ── 历史生成 ───────────────────────────────────────────
const historyItems = ref<EmployeeDraftHistoryItem[]>([])
const historyLoading = ref(false)
const historyError = ref('')
const historyOpeningId = ref('')

function switchTab(key: MakerTab) {
  activeTab.value = key
  if (key === 'history') void loadHistory()
  if (key === 'bench' && !onboardEmployeeId.value) {
    const mf = store.employeeDraftStatus.manifest as Record<string, unknown> | null
    const id = String(mf?.id || '').trim()
    if (id) {
      onboardEmployeeId.value = id
      void loadBenchRecord(id)
    }
  }
}

async function loadBenchRecord(employeeId: string) {
  if (!employeeId) return
  try {
    const res = (await api.employeeBenchReport(employeeId)) as
      | {
          bench?: {
            passed?: boolean
            overall_score?: number
            six_dimension?: SixDimensionReport | null
            six_dimension_llm_meta?: { llm_error?: string } | null
          } | null
        }
      | undefined
    const bench = res?.bench
    if (!bench || typeof bench !== 'object') return
    benchTested.value = true
    if (bench.six_dimension) benchReport.value = bench.six_dimension
    benchLlmError.value = String(bench.six_dimension_llm_meta?.llm_error || '')
    if (bench.passed === false) {
      benchError.value = `基准测试未通过（得分 ${Number(bench.overall_score ?? 0).toFixed(1)}）`
    }
  } catch {
    // 读取历史记录失败不阻塞页面
  }
}

async function loadHistory() {
  if (historyLoading.value) return
  historyLoading.value = true
  historyError.value = ''
  try {
    const res = await api.employeeAiDraftHistory(30)
    historyItems.value = Array.isArray(res?.items) ? res.items : []
  } catch (e: unknown) {
    historyError.value = `加载历史失败：${e instanceof Error ? e.message : String(e)}`
  } finally {
    historyLoading.value = false
  }
}

function formatHistoryTime(ts: number): string {
  if (!Number.isFinite(ts) || ts <= 0) return ''
  const d = new Date(ts * 1000)
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${d.getMonth() + 1}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`
}

async function openHistoryItem(item: EmployeeDraftHistoryItem) {
  if (busy.value || historyOpeningId.value) return
  historyError.value = ''
  historyOpeningId.value = item.id
  try {
    const detail = await api.employeeAiDraftHistoryItem(item.id)
    store.resetEmployeeDraftPipeline()
    resetOnboarding()
    const events = Array.isArray(detail?.events) ? detail.events : []
    for (const ev of events) {
      store.applyEmployeeDraftSseEvent(ev as Record<string, unknown>)
    }
    if (store.employeeDraftStatus.phase !== 'done' && detail?.manifest) {
      store.employeeDraftStatus.phase = 'done'
      store.employeeDraftStatus.manifest = detail.manifest
    }
    if (!store.employeeDraftStatus.manifest) {
      store.employeeDraftStatus.phase = 'error'
      store.employeeDraftStatus.fatalError = '历史记录缺少草稿数据，请重新生成'
    }
    if (detail?.brief || item.brief) requirement.value = detail?.brief || item.brief
    restoreMemoriesFromManifest(store.employeeDraftStatus.manifest)
    const mf = store.employeeDraftStatus.manifest as Record<string, unknown> | null
    const empId = String(mf?.id || '').trim()
    if (empId) {
      onboardEmployeeId.value = empId
      void loadBenchRecord(empId)
    }
    activeTab.value = 'draft'
  } catch (e: unknown) {
    historyError.value = `打开历史草稿失败：${e instanceof Error ? e.message : String(e)}`
  } finally {
    historyOpeningId.value = ''
  }
}

function applyTemplate(prompt: string) {
  requirement.value = prompt
  errorText.value = ''
}

function openFilePicker() {
  fileInputRef.value?.click()
}

function onFilesChange(event: Event) {
  const input = event.target as HTMLInputElement | null
  if (!input?.files) return
  const picked = Array.from(input.files)
  input.value = ''
  const accepted: PickedFile[] = []
  for (const file of picked) {
    if (file.size > MAX_FILE_BYTES) {
      errorText.value = `文件「${file.name}」超过 ${MAX_FILE_MB}MB，已跳过`
      continue
    }
    accepted.push({
      id: `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
      file,
      name: file.name,
      size: formatDirectFileSize(file.size),
      status: 'pending',
      extracted: '',
      error: '',
    })
  }
  if (accepted.length) files.value = [...files.value, ...accepted]
}

function removeFile(id: string) {
  files.value = files.value.filter((f) => f.id !== id)
}

async function extractFiles(list: PickedFile[]) {
  for (const item of list) {
    if (item.status === 'done' || item.status === 'uploaded' || item.status === 'error') continue
    item.status = 'extracting'
    try {
      const res = await api.knowledgeExtractText(item.file)
      item.extracted = String(res?.text || '').trim()
      item.status = 'done'
      item.error = ''
    } catch (e: unknown) {
      item.status = 'error'
      item.error = e instanceof Error ? e.message : String(e)
    }
  }
}

function buildCurrentBrief(): string {
  return buildEmployeeBrief(
    requirement.value,
    files.value
      .filter((f) => f.status !== 'error' && f.extracted)
      .map((f) => ({ name: f.name, text: f.extracted })),
    baseMemories.value,
  )
}

let activeDraftCtrl: AbortController | null = null

function cancelGeneration() {
  if (!activeDraftCtrl) return
  activeDraftCtrl.abort()
  activeDraftCtrl = null
  busy.value = false
}

async function submit() {
  const text = requirement.value.trim()
  if (!text || busy.value) return
  errorText.value = ''
  busy.value = true
  activeTab.value = 'draft'
  resetOnboarding()
  activeDraftCtrl?.abort()
  const ctrl = new AbortController()
  activeDraftCtrl = ctrl
  try {
    await acquireWakeLock()
    await extractFiles(files.value)
    if (ctrl.signal.aborted) return
    const brief = buildCurrentBrief()
    if (!brief) {
      errorText.value = '请填写员工需求'
      activeTab.value = 'requirement'
      return
    }
    store.employeeDraftStatus.elapsedS = 0
    await agentLoop.runEmployeeDraft(brief, { signal: ctrl.signal })
  } catch (e: unknown) {
    errorText.value = e instanceof Error ? e.message : String(e)
    activeTab.value = 'requirement'
  } finally {
    if (activeDraftCtrl === ctrl) activeDraftCtrl = null
    busy.value = false
    releaseWakeLock()
  }
}

async function retry() {
  if (busy.value) return
  const brief = store.currentRun?.brief?.trim()
  if (!brief) return
  errorText.value = ''
  busy.value = true
  activeTab.value = 'draft'
  resetOnboarding()
  activeDraftCtrl?.abort()
  const ctrl = new AbortController()
  activeDraftCtrl = ctrl
  try {
    await acquireWakeLock()
    store.employeeDraftStatus.elapsedS = 0
    await agentLoop.runEmployeeDraft(brief, { signal: ctrl.signal })
  } catch (e: unknown) {
    errorText.value = e instanceof Error ? e.message : String(e)
  } finally {
    if (activeDraftCtrl === ctrl) activeDraftCtrl = null
    busy.value = false
    releaseWakeLock()
  }
}

async function resumePendingDraft() {
  if (busy.value) return
  const pending = loadPendingEmployeeDraft()
  if (!pending?.jobId) return
  errorText.value = ''
  busy.value = true
  activeTab.value = 'draft'
  resetOnboarding()
  activeDraftCtrl?.abort()
  const ctrl = new AbortController()
  activeDraftCtrl = ctrl
  try {
    await acquireWakeLock()
    await agentLoop.resumeEmployeeDraft({ signal: ctrl.signal })
  } catch (e: unknown) {
    errorText.value = e instanceof Error ? e.message : String(e)
  } finally {
    if (activeDraftCtrl === ctrl) activeDraftCtrl = null
    busy.value = false
    releaseWakeLock()
  }
}

// ── 一键上岗流水线：保存 → 绑定知识 → 基准测试 → 发布 → 安装宿主 ──
type OnboardStatus = 'pending' | 'running' | 'done' | 'error' | 'skipped'

interface OnboardStep {
  key: string
  label: string
  status: OnboardStatus
  detail: string
}

const onboardSteps = ref<OnboardStep[]>([])
const onboardRunning = ref(false)
const onboardSummary = ref('')
const onboardEmployeeId = ref('')
const benchRunning = ref(false)
const benchTested = ref(false)
const benchError = ref('')
const benchLlmError = ref('')
const benchReport = ref<SixDimensionReport | null>(null)
const benchOptimizingKey = ref('')
const benchOptimizeNotice = ref('')
const benchOptimizeError = ref('')
const hostBaseUrl = ref('')
const pushingHost = ref(false)
const exportingPack = ref(false)
const localUseNotice = ref('')
const localUseError = ref('')
const autoFixRunning = ref(false)
const autoFixStage = ref('')
const autoFixSummary = ref('')
const autoFixRounds = ref<Array<{ round: number; summary: string; overall: number; minScore: number; passed: boolean }>>([])
const benchTasksResult = ref<Array<Record<string, unknown>>>([])
const benchElapsed = ref(0)
let benchTimer: ReturnType<typeof setInterval> | null = null

function stopBenchTimer() {
  if (benchTimer) {
    clearInterval(benchTimer)
    benchTimer = null
  }
}

function startBenchTimer() {
  stopBenchTimer()
  benchElapsed.value = 0
  benchTimer = setInterval(() => {
    benchElapsed.value += 1
    if (benchRunning.value) {
      patchOnboardStep('bench', {
        status: 'running',
        detail: `正在评测（生成测试任务 → 执行评分 → 六维评估），已耗时 ${benchElapsed.value}s，完成后自动展示报告…`,
      })
    }
  }, 1000)
}

const benchStatusText = computed(() => {
  if (autoFixRunning.value && autoFixStage.value) {
    return `${autoFixStage.value}（已耗时 ${benchElapsed.value}s）`
  }
  if (benchOptimizingKey.value) {
    return `AI 正在根据评测问题优化「${benchOptimizingKey.value}」维度的工作说明，随后自动重新评测…`
  }
  if (benchRunning.value) {
    return `正在生成测试任务、执行评分并进行六维评估（通常 30 秒–3 分钟），已耗时 ${benchElapsed.value}s，请保持页面打开，完成后自动展示报告…`
  }
  if (benchError.value) return `基准测试未通过：${benchError.value}`
  if (benchReport.value) {
    return `总分 ${benchReport.value.overall_score} · ${benchReport.value.overall_grade_label || benchReport.value.overall_grade || ''}${benchReport.value.passed ? '（通过）' : '（未通过）'}`
  }
  if (benchTested.value) return '基准测试已完成，但没有返回六维评估报告。'
  return '尚未执行基准测试。'
})

function resetBenchmark() {
  stopBenchTimer()
  benchRunning.value = false
  benchTested.value = false
  benchError.value = ''
  benchLlmError.value = ''
  benchReport.value = null
  benchElapsed.value = 0
  benchOptimizingKey.value = ''
  benchOptimizeNotice.value = ''
  benchOptimizeError.value = ''
}

function resetOnboarding() {
  onboardSteps.value = []
  onboardRunning.value = false
  onboardSummary.value = ''
  onboardEmployeeId.value = ''
  resetBenchmark()
}

function patchOnboardStep(key: string, patch: Partial<OnboardStep>) {
  const row = onboardSteps.value.find((s) => s.key === key)
  if (row) Object.assign(row, patch)
}

function errTextOf(e: unknown): string {
  return e instanceof Error ? e.message : String(e)
}

async function bindKnowledgeStep(id: string) {
  const memories = baseMemories.value.filter((m) => m.enabled && m.content.trim())
  const memFiles = memoryFiles.value.filter((f) => f.status !== 'error')
  if (!memories.length && !memFiles.length) return
  patchOnboardStep('knowledge', { status: 'running', detail: '' })
  try {
    const res = (await api.employeeBindKnowledge(
      id,
      memories.map((m) => ({ title: m.title, category: m.category, content: m.content })),
      memFiles.map((f) => f.file),
    )) as
      | {
          ok?: boolean
          written?: { memories?: number; files?: number }
          failed?: Array<{ name?: string; error?: string }>
          warnings?: Array<{ name?: string; error?: string }>
        }
      | undefined
    const failed = res?.failed || []
    const warnings = res?.warnings || []
    const writtenMemories = res?.written?.memories ?? (failed.length ? 0 : memories.length)
    const writtenFiles = res?.written?.files ?? (failed.length ? 0 : memFiles.length)
    if (failed.length) {
      const reason = String(failed.find((x) => x.error)?.error || '未知原因')
      const names = failed
        .map((x) => x.name || '条目')
        .slice(0, 3)
        .join('、')
      const more = failed.length > 3 ? ` 等 ${failed.length} 项` : ''
      patchOnboardStep('knowledge', {
        status: res?.ok === false ? 'error' : 'done',
        detail: `已写入 记忆 ${writtenMemories} 条 · 资料 ${writtenFiles} 个；${failed.length} 项未写入（${names}${more}）：${reason}`,
      })
    } else {
      const warnText = warnings.length
        ? `；向量索引未建立（${String(warnings.find((x) => x.error)?.error || '向量服务不可用')}），基础记忆已随员工配置写入并在回答时注入`
        : ''
      patchOnboardStep('knowledge', {
        status: res?.ok === false ? 'error' : 'done',
        detail: `记忆 ${writtenMemories} 条 · 资料 ${writtenFiles} 个${warnText}`,
      })
    }
  } catch (e: unknown) {
    patchOnboardStep('knowledge', { status: 'error', detail: errTextOf(e) })
  }
}

async function runOnboarding(employeeId: string) {
  const id = (employeeId || '').trim()
  if (!id || onboardRunning.value) return
  onboardRunning.value = true
  onboardSummary.value = ''
  onboardEmployeeId.value = id
  const memories = baseMemories.value.filter((m) => m.enabled && m.content.trim())
  const memFiles = memoryFiles.value.filter((f) => f.status !== 'error')
  const hasKnowledge = memories.length > 0 || memFiles.length > 0
  onboardSteps.value = [
    { key: 'saved', label: '保存到员工库', status: 'done', detail: id },
    {
      key: 'knowledge',
      label: '写入基础记忆与知识库',
      status: hasKnowledge ? 'pending' : 'skipped',
      detail: hasKnowledge ? '' : '未提供基础记忆或资料',
    },
    { key: 'bench', label: '基准测试', status: 'pending', detail: '' },
    { key: 'publish', label: '保存到草稿库（未上架）', status: 'pending', detail: '' },
    { key: 'install', label: '安装到宿主', status: 'pending', detail: '' },
  ]
  try {
    if (hasKnowledge) {
      await bindKnowledgeStep(id)
    }

    await runBenchmarkStep(id)
  } finally {
    onboardRunning.value = false
  }
}

async function runBenchmarkStep(id: string, opts?: { fromAuto?: boolean; fixedTasks?: Array<Record<string, unknown>> }) {
  if (!id || (benchRunning.value && !opts?.fromAuto)) return
  benchRunning.value = true
  benchError.value = ''
  if (!opts?.fromAuto) benchReport.value = null
  benchLlmError.value = ''
  if (!opts?.fromAuto) startBenchTimer()
  patchOnboardStep('bench', {
    status: 'running',
    detail: opts?.fixedTasks
      ? '正在使用同一组固定考题真实重测（执行评分 → 六维评估）…'
      : '正在评测（生成测试任务 → 执行评分 → 六维评估）…',
  })
  patchOnboardStep('publish', { status: 'pending', detail: '' })
  patchOnboardStep('install', { status: 'pending', detail: '' })
  try {
    const res = (opts?.fixedTasks
      ? await api.employeeSyncTest(id, hostBaseUrl.value.trim(), undefined, undefined, opts.fixedTasks)
      : await api.employeeSyncTest(id, hostBaseUrl.value.trim())) as
      | {
          ok?: boolean
          stage?: string
          reason?: string
          pkg_id?: string
          version?: string
          bench?: {
            passed?: boolean
            overall_score?: number
            six_dimension?: SixDimensionReport | null
            six_dimension_llm_meta?: { llm_error?: string } | null
            tasks_result?: Array<Record<string, unknown>>
          }
          fhd_install?: { ok?: boolean; skipped?: boolean; reason?: string; error?: string }
        }
      | undefined
    const bench = res?.bench
    if (Array.isArray(bench?.tasks_result) && bench.tasks_result.length) {
      benchTasksResult.value = bench.tasks_result
    }
    if (bench?.six_dimension) benchReport.value = bench.six_dimension
    benchLlmError.value = String(bench?.six_dimension_llm_meta?.llm_error || '')
    if (res?.ok === false) {
      benchError.value = res?.reason || '基准测试未通过'
      patchOnboardStep('bench', { status: 'error', detail: benchError.value })
    } else {
      const passed = bench?.passed !== false
      patchOnboardStep('bench', {
        status: 'done',
        detail: passed
          ? `通过${typeof bench?.overall_score === 'number' ? ` · ${bench.overall_score.toFixed(1)} 分` : ''}`
          : `未达参考线 · ${typeof bench?.overall_score === 'number' ? bench.overall_score.toFixed(1) : '-'} 分（仅参考，不阻挡自用）`,
      })
      patchOnboardStep('publish', {
        status: 'done',
        detail: res?.version ? `${res?.pkg_id || id} v${res.version}（草稿）` : `${res?.pkg_id || id}（草稿）`,
      })
      const install = res?.fhd_install
      if (install?.skipped) {
        patchOnboardStep('install', { status: 'skipped', detail: install.reason || '未配置宿主地址' })
      } else if (install?.ok) {
        patchOnboardStep('install', { status: 'done', detail: '已安装并激活' })
      } else {
        patchOnboardStep('install', {
          status: 'error',
          detail: install?.error || '宿主安装失败',
        })
      }
      onboardSummary.value = install?.ok
        ? '草稿已保存并完成测试（未上架市场）。'
        : `草稿已保存${passed ? '并通过测试' : '（基准分未达参考线，仅作提示）'}（未上架市场，宿主安装待处理）。`
    }
    benchTested.value = true
  } catch (e: unknown) {
    const msg = errTextOf(e)
    benchError.value = msg
    patchOnboardStep('bench', { status: 'error', detail: msg })
    onboardSummary.value = `自动上岗未完成：${msg}`
    benchTested.value = true
    if (opts?.fromAuto) throw e
  } finally {
    if (!opts?.fromAuto) {
      benchRunning.value = false
      stopBenchTimer()
    }
  }
}

function isSixPassing(report: SixDimensionReport | null | undefined): boolean {
  const dims = report?.dimensions || {}
  const entries = Object.values(dims)
  if (!report || entries.length < 6) return false
  const minScore = Math.min(...entries.map((d) => Number(d?.score ?? 0)))
  return Number(report.overall_score ?? 0) >= 70 && minScore >= 60
}

function lowestSixDim(report: SixDimensionReport | null | undefined): { label: string; score: number } {
  const entries = Object.values(report?.dimensions || {})
  let best = { label: '-', score: 0 }
  for (const d of entries) {
    const sc = Number(d?.score ?? 0)
    if (best.label === '-' || sc < best.score) best = { label: String(d?.label || '-'), score: sc }
  }
  return best
}

function toFixedTaskGroups(rows: Array<Record<string, unknown>>): Array<Record<string, unknown>> {
  const groups: Record<number, Array<Record<string, string>>> = {}
  for (const row of rows) {
    const lv = Number(row.level || 0)
    if (lv < 1 || lv > 5) continue
    const desc = String(row.task_desc || '').trim()
    if (!desc) continue
    ;(groups[lv] ||= []).push({ id: String(row.task_id || `${lv}-${groups[lv]?.length || 0}`), task_desc: desc })
  }
  return Object.keys(groups)
    .map(Number)
    .sort((a, b) => a - b)
    .map((lv) => ({ level: lv, tasks: groups[lv] }))
}

async function runAutoOptimizeAndBench() {
  const id = onboardEmployeeId.value
  if (!id || benchRunning.value || autoFixRunning.value || benchOptimizingKey.value) return
  autoFixRunning.value = true
  benchRunning.value = true
  benchError.value = ''
  benchOptimizeError.value = ''
  benchOptimizeNotice.value = ''
  autoFixSummary.value = ''
  autoFixRounds.value = []
  startBenchTimer()
  try {
    if (!benchReport.value || !benchTasksResult.value.length) {
      autoFixStage.value = '首次运行基准评测以建立对比基准与固定考题集…'
      await runBenchmarkStep(id, { fromAuto: true })
    }
    const fixedTasks = toFixedTaskGroups(benchTasksResult.value)
    if (!fixedTasks.length) {
      throw new Error('未拿到可用于复测的测试任务列表，请先手动重试一次基准测试')
    }
    const maxRounds = 3
    for (let round = 1; round <= maxRounds; round++) {
      if (isSixPassing(benchReport.value)) {
        autoFixSummary.value = `当前已达通关标准（总分 ${benchReport.value?.overall_score}、各维均 ≥60），无需继续修改。`
        break
      }
      autoFixStage.value = `第 ${round}/${maxRounds} 轮：模型诊断未达标维度并修改工作说明…`
      const fixRes = (await api.employeeBenchAutoFix(id)) as
        | { change_summary?: string; version?: string }
        | undefined
      const changeSummary = String(fixRes?.change_summary || '已更新工作说明与配置').trim()
      autoFixStage.value = `第 ${round}/${maxRounds} 轮：使用同一组固定考题真实重测中（不修改分数）…`
      await runBenchmarkStep(id, { fromAuto: true, fixedTasks })
      const low = lowestSixDim(benchReport.value)
      const passedNow = isSixPassing(benchReport.value)
      autoFixRounds.value.push({
        round,
        summary: `${changeSummary}${fixRes?.version ? `（v${fixRes.version}）` : ''}`,
        overall: Number(benchReport.value?.overall_score ?? 0),
        minScore: low.score,
        passed: passedNow,
      })
      if (passedNow) {
        autoFixSummary.value = `第 ${round} 轮同一套考题真实重测后已达通关标准（总分 ${benchReport.value?.overall_score}、各维均 ≥60）。`
        break
      }
      if (round === maxRounds) {
        autoFixSummary.value = `已完成 ${maxRounds} 轮模型修复与同一套考题重测，仍未全部达到每维 ≥60（当前最低：${low.label} ${low.score} 分，总分 ${benchReport.value?.overall_score ?? '-'}）。以上为真实重测结果，不会修改分数凑通过，可稍后再试或查看各维原因。`
      }
    }
  } catch (e: unknown) {
    autoFixSummary.value = `一键优化中止：${errTextOf(e)}（已保留最后一次真实重测分数）`
  } finally {
    benchRunning.value = false
    autoFixRunning.value = false
    autoFixStage.value = ''
    stopBenchTimer()
  }
}

function retryBenchmark() {
  const id = onboardEmployeeId.value
  if (!id || benchRunning.value) return
  void runBenchmarkStep(id)
}

async function pushToHost() {
  const id = onboardEmployeeId.value
  if (!id || pushingHost.value) return
  pushingHost.value = true
  localUseNotice.value = ''
  localUseError.value = ''
  try {
    const res = (await api.employeePushHost(id, hostBaseUrl.value.trim())) as
      | {
          pkg_id?: string
          version?: string
          host_install?: { ok?: boolean; skipped?: boolean; reason?: string; error?: string }
        }
      | undefined
    const install = res?.host_install
    patchOnboardStep('publish', {
      status: 'done',
      detail: `${res?.pkg_id || id}${res?.version ? ` v${res.version}` : ''}（自用草稿，未上架）`,
    })
    if (install?.ok) {
      localUseNotice.value = `已推送到本机宿主并激活（草稿${res?.version ? ` v${res.version}` : ''}，未上架市场）。`
      patchOnboardStep('install', { status: 'done', detail: '已安装并激活' })
    } else {
      localUseError.value = `草稿已保存（未上架），但宿主安装失败：${install?.reason || install?.error || '未知错误'}`
      patchOnboardStep('install', { status: 'error', detail: localUseError.value })
    }
  } catch (e: unknown) {
    localUseError.value = `推送到宿主失败：${errTextOf(e)}`
  } finally {
    pushingHost.value = false
  }
}

async function downloadPack() {
  const mf = store.employeeDraftStatus.manifest as Record<string, unknown> | null
  const id = onboardEmployeeId.value
  if (!mf) {
    localUseError.value = '未找到当前员工草稿 manifest，请先打开员工草稿再导出。'
    return
  }
  if (exportingPack.value) return
  exportingPack.value = true
  localUseNotice.value = ''
  localUseError.value = ''
  try {
    const blob = await api.employeeExportZip(mf, id || undefined, { standalone: false })
    const ver = String(mf.version || '1.0.0')
    const filename = `${id || String(mf.id || 'employee')}-v${ver}.xcemp`
    const url = URL.createObjectURL(blob)
    const link = document.createElement('a')
    link.href = url
    link.download = filename
    document.body.appendChild(link)
    link.click()
    document.body.removeChild(link)
    URL.revokeObjectURL(url)
    localUseNotice.value = `已下载 ${filename}，可在桌面端本地导入使用（无需上架市场）。`
  } catch (e: unknown) {
    localUseError.value = `导出员工包失败：${errTextOf(e)}`
  } finally {
    exportingPack.value = false
  }
}

async function optimizeDimension(dimensionKey: string) {
  const id = onboardEmployeeId.value
  if (!id || benchRunning.value || benchOptimizingKey.value) return
  benchOptimizingKey.value = dimensionKey
  benchOptimizeError.value = ''
  benchOptimizeNotice.value = ''
  try {
    const res = (await api.employeeBenchOptimize(id, dimensionKey)) as
      | { label?: string; diff_explanation?: string; version?: string }
      | undefined
    const label = String(res?.label || dimensionKey)
    const diff = String(res?.diff_explanation || '').trim()
    benchOptimizeNotice.value = `已按「${label}」维度优化员工工作说明${diff ? `：${diff}` : ''}${res?.version ? `（v${res.version}）` : ''}，正在重新评测…`
    await runBenchmarkStep(id)
  } catch (e: unknown) {
    benchOptimizeError.value = `AI 优化失败：${errTextOf(e)}`
  } finally {
    benchOptimizingKey.value = ''
  }
}

function onPublished(modId: string) {
  void runOnboarding(modId)
}

// ── 基础记忆 ───────────────────────────────────────────
interface SenderInstance {
  getModelValue?: () => unknown
  clear?: () => void
}

const memorySenderRef = ref<SenderInstance | null>(null)
const memoryFiles = ref<PickedFile[]>([])
const memoryMessages = ref<ChatMessage[]>([
  {
    id: 'welcome',
    role: 'assistant',
    content: '你好，我是员工制作助手。告诉我这个员工要记住哪些业务知识、规则和话术，或者上传资料，我来帮你总结成基础记忆。',
  },
])
const memoryDrafts = ref<MemoryEntry[]>([])
const baseMemories = ref<MemoryEntry[]>([])

function restoreMemoriesFromManifest(manifest: unknown) {
  const v2 = (manifest as { employee_config_v2?: Record<string, unknown> } | null)
    ?.employee_config_v2
  const mem = v2 && typeof v2 === 'object' ? (v2.memory as Record<string, unknown> | undefined) : undefined
  const list = mem && Array.isArray(mem.base_memories) ? mem.base_memories : []
  const restored: MemoryEntry[] = []
  for (const item of list) {
    if (!item || typeof item !== 'object') continue
    const row = item as Record<string, unknown>
    const content = String(row.content || '').trim()
    if (!content) continue
    restored.push({
      id: `mem-${Date.now()}-${restored.length}-${Math.random().toString(36).slice(2, 6)}`,
      title: String(row.title || '基础记忆').trim() || '基础记忆',
      category: String(row.category || '事实').trim() || '事实',
      content,
      enabled: true,
    })
  }
  if (restored.length) baseMemories.value = restored
}
const memoryBusy = ref(false)
const memoryThinking = ref(false)
const memoryError = ref('')
const memoryNotice = ref('')

const enabledDrafts = computed(() => memoryDrafts.value.filter((m) => m.enabled && m.content.trim()))

interface BubbleViewItem {
  id: string
  content: string
  placement: 'start' | 'end'
  variant: 'filled'
  shape: 'corner'
  maxWidth: string
  loading?: boolean
}

const bubbleList = computed<BubbleViewItem[]>(() => {
  const items: BubbleViewItem[] = memoryMessages.value.map((m) => ({
    id: m.id,
    content: m.content,
    placement: m.role === 'user' ? 'end' : 'start',
    variant: 'filled',
    shape: 'corner',
    maxWidth: '88%',
  }))
  if (memoryThinking.value) {
    items.push({
      id: `thinking-${memoryMessages.value.length}`,
      content: 'AI 正在整理…',
      placement: 'start',
      variant: 'filled',
      shape: 'corner',
      maxWidth: '88%',
      loading: true,
    })
  }
  return items
})

function guessFileType(name: string): string {
  const ext = name.split('.').pop()?.toLowerCase() || ''
  if (['png', 'jpg', 'jpeg', 'gif', 'webp', 'bmp', 'svg'].includes(ext)) return 'image'
  if (ext === 'pdf') return 'pdf'
  if (['doc', 'docx'].includes(ext)) return 'word'
  if (['xls', 'xlsx', 'csv'].includes(ext)) return 'excel'
  if (['ppt', 'pptx'].includes(ext)) return 'ppt'
  if (['txt', 'md', 'markdown'].includes(ext)) return 'txt'
  if (['zip', 'rar', '7z'].includes(ext)) return 'zip'
  return 'file'
}

const memoryAttachmentItems = computed(() =>
  memoryFiles.value.map((f) => ({
    uid: f.id,
    name: f.name,
    fileSize: f.file.size,
    fileType: guessFileType(f.name) as
      | 'word'
      | 'excel'
      | 'ppt'
      | 'pdf'
      | 'txt'
      | 'image'
      | 'zip'
      | 'file'
      | 'unknown',
    status: (f.status === 'error' ? 'error' : f.status === 'done' || f.status === 'uploaded' ? 'done' : 'uploading') as
      | 'error'
      | 'done'
      | 'uploading',
    description:
      f.status === 'extracting'
        ? '读取中…'
        : f.status === 'uploaded'
          ? '已写入知识库'
          : f.status === 'error'
            ? f.error || '读取失败'
            : '生成员工时写入知识库',
    showDelIcon: true,
  })),
)

function addMemoryFile(file: File) {
  if (memoryFiles.value.length >= MAX_MEMORY_FILES) {
    memoryError.value = `最多上传 ${MAX_MEMORY_FILES} 个资料`
    return
  }
  if (file.size > MAX_FILE_BYTES) {
    memoryError.value = `文件「${file.name}」超过 ${MAX_FILE_MB}MB，已跳过`
    return
  }
  const item: PickedFile = {
    id: `mem-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
    file,
    name: file.name,
    size: formatDirectFileSize(file.size),
    status: 'pending',
    extracted: '',
    error: '',
  }
  memoryFiles.value = [...memoryFiles.value, item]
  void extractFiles([item])
}

function onMemoryAttachUpload(file: File) {
  // el-upload 在文件状态变化（ready → fail/success）时会重复触发 change，这里只接收首次就绪事件并解包原始 File
  const candidate = file as File & { status?: string; raw?: File }
  if (candidate.status && candidate.status !== 'ready') return
  const raw = candidate.raw || candidate
  if (raw) addMemoryFile(raw)
}

function onMemoryAttachDelete(item: { uid?: string | number }) {
  if (item.uid == null) return
  memoryFiles.value = memoryFiles.value.filter((f) => f.id !== String(item.uid))
}

function onSenderSubmit() {
  if (memoryBusy.value) return
  const mv = memorySenderRef.value?.getModelValue?.()
  const text =
    typeof mv === 'string'
      ? mv
      : String((mv as { text?: unknown; html?: unknown } | undefined)?.text ?? '').trim()
  if (!text) return
  memorySenderRef.value?.clear?.()
  void sendMemoryMessage(text)
}

function onSenderPasteFile(firstFile: File) {
  addMemoryFile(firstFile)
}

async function resolveChatModel(): Promise<{ provider: string; model: string }> {
  const cfg = (await api.llmResolveChatDefault()) as { provider?: string; model?: string } | undefined
  if (!cfg?.provider || !cfg?.model) {
    throw new Error('未配置可用的大模型，请先在「资金与记录 → 大模型 API」中完成配置')
  }
  return { provider: cfg.provider, model: cfg.model }
}

async function askAi(messages: Array<{ role: string; content: string }>, maxTokens = 1200): Promise<string> {
  const { provider, model } = await resolveChatModel()
  const res = (await api.llmChat(provider, model, messages, maxTokens)) as { content?: unknown } | undefined
  return String(res?.content || '').trim()
}

function memoryFileExcerpts(): string {
  return memoryFiles.value
    .filter((f) => f.status !== 'error' && f.extracted)
    .map((f) => `【资料：${f.name}】\n${f.extracted.slice(0, MAX_CHAT_FILE_CHARS)}`)
    .join('\n\n')
}

async function sendMemoryMessage(explicitText?: string) {
  const text = (explicitText || '').trim()
  if (!text || memoryBusy.value) return
  memoryError.value = ''
  memoryNotice.value = ''
  memoryMessages.value = [
    ...memoryMessages.value,
    { id: `u-${Date.now()}`, role: 'user', content: text },
  ]
  memoryThinking.value = true
  memoryBusy.value = true
  try {
    await extractFiles(memoryFiles.value.filter((f) => f.status === 'pending'))
    const excerpts = memoryFileExcerpts()
    const history = memoryMessages.value
      .filter((m) => m.id !== 'welcome')
      .map((m) => ({ role: m.role, content: m.content }))
    const sys =
      '你是企业 AI 员工制作助手，正在帮用户整理某个 AI 员工的基础记忆（长期事实、规则、FAQ、话术、禁用项）。回答要简洁、专业。根据对话继续追问关键细节；不要编造制度或承诺。若用户提供资料摘录，请据此提问和归纳。'
    const userContent = excerpts
      ? `${text}\n\n以下是用户上传的资料摘录，可作为整理记忆的参考：\n${excerpts}`
      : text
    const reply = await askAi([
      { role: 'system', content: sys },
      ...history.slice(0, -1),
      { role: 'user', content: userContent },
    ])
    memoryMessages.value = [
      ...memoryMessages.value,
      { id: `a-${Date.now()}`, role: 'assistant', content: reply || '我没有拿到有效回复，请再描述一下员工需要记住什么。' },
    ]
  } catch (e: unknown) {
    memoryError.value = e instanceof Error ? e.message : String(e)
  } finally {
    memoryThinking.value = false
    memoryBusy.value = false
  }
}

async function summarizeMemories() {
  if (memoryBusy.value) return
  memoryError.value = ''
  memoryNotice.value = ''
  memoryBusy.value = true
  memoryThinking.value = true
  try {
    await extractFiles(memoryFiles.value)
    const excerpts = memoryFileExcerpts()
    const transcript = memoryMessages.value
      .filter((m) => m.id !== 'welcome')
      .map((m) => `${m.role === 'assistant' ? '助手' : '用户'}：${m.content}`)
      .join('\n')
    if (!transcript && !excerpts) {
      throw new Error('请先和 AI 描述记忆内容，或上传资料')
    }
    const sys =
      '你是企业 AI 员工的基础记忆整理助手。请把用户对话和资料整理成该员工的基础记忆条目，每条是员工应当长期记住的事实、规则、话术或 FAQ。只输出 JSON 数组，不要输出其它内容，格式：[{"title":"标题","category":"事实|规则|话术|FAQ|禁用项","content":"一条具体、可直接使用的记忆内容"}]。不要编造对话和资料里没有的信息。'
    const userContent = [
      transcript ? `对话记录：\n${transcript}` : '',
      excerpts ? `资料摘录：\n${excerpts}` : '',
    ]
      .filter(Boolean)
      .join('\n\n')
    const raw = await askAi(
      [
        { role: 'system', content: sys },
        { role: 'user', content: userContent },
      ],
      2000,
    )
    const parsed = parseMemorySuggestions(raw)
    if (!parsed.length) throw new Error('AI 没有返回可用的记忆条目，请补充信息后重试')
    memoryDrafts.value = parsed.map((m, i) => ({
      id: `draft-${Date.now()}-${i}`,
      title: m.title,
      category: m.category,
      content: m.content,
      enabled: true,
    }))
    memoryMessages.value = [
      ...memoryMessages.value,
      { id: `a-${Date.now()}`, role: 'assistant', content: `我整理出 ${parsed.length} 条基础记忆，请在右侧确认或修改后写入。` },
    ]
  } catch (e: unknown) {
    memoryError.value = e instanceof Error ? e.message : String(e)
  } finally {
    memoryThinking.value = false
    memoryBusy.value = false
  }
}

function addManualMemoryDraft() {
  memoryError.value = ''
  memoryDrafts.value = [
    ...memoryDrafts.value,
    {
      id: `draft-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`,
      title: '',
      category: '规则',
      content: '',
      enabled: true,
    },
  ]
}

function addQuickRule(rule: { title: string; category: string; content: string }) {
  memoryError.value = ''
  const exists =
    memoryDrafts.value.some((m) => m.title === rule.title && m.content === rule.content) ||
    baseMemories.value.some((m) => m.title === rule.title && m.content === rule.content)
  if (exists) {
    memoryNotice.value = `「${rule.title}」已在规则列表中`
    return
  }
  memoryDrafts.value = [
    ...memoryDrafts.value,
    {
      id: `draft-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`,
      title: rule.title,
      category: rule.category,
      content: rule.content,
      enabled: true,
    },
  ]
}

function removeDraft(id: string) {
  memoryDrafts.value = memoryDrafts.value.filter((m) => m.id !== id)
}

function removeBaseMemory(id: string) {
  baseMemories.value = baseMemories.value.filter((m) => m.id !== id)
}

function onDebugAddMemories(items: MemoryEntry[]) {
  const existing = new Set(baseMemories.value.map((m) => `${m.title.trim()}::${m.content.trim()}`))
  const fresh = items.filter((m) => !existing.has(`${m.title.trim()}::${m.content.trim()}`))
  if (!fresh.length) return
  baseMemories.value = [...baseMemories.value, ...fresh.map((m) => ({ ...m, enabled: true }))]
  const id = onboardEmployeeId.value
  if (id && onboardSteps.value.some((s) => s.key === 'knowledge')) {
    void bindKnowledgeStep(id)
  }
}

async function confirmMemories() {
  if (memoryBusy.value) return
  memoryError.value = ''
  memoryNotice.value = ''
  memoryBusy.value = true
  try {
    const items = enabledDrafts.value
    if (!items.length) return
    const saved = items.map((m) => ({
      id: `mem-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
      title: m.title.trim() || '基础记忆',
      category: m.category || '事实',
      content: m.content.trim(),
      enabled: true,
    }))
    baseMemories.value = [...baseMemories.value, ...saved]
    memoryDrafts.value = []
    const readyFiles = memoryFiles.value.filter((f) => f.status !== 'error').length
    const failed = memoryFiles.value.filter((f) => f.status === 'error').length
    memoryNotice.value = `已写入 ${saved.length} 条基础记忆${
      readyFiles ? `，${readyFiles} 个资料将在生成员工时写入员工专属知识库` : ''
    }${failed ? `；${failed} 个文件读取失败，不会写入知识库` : ''}。`
  } finally {
    memoryBusy.value = false
  }
}
</script>

<style scoped>
.maker-busy-hint {
  margin: 8px 0 0;
  font-size: 12px;
  color: #86868b;
  line-height: 1.5;
}
.simple-maker {
  --maker-card-bg: var(--wb-card-bg, var(--wb-surface-elevated, #141416));
  --maker-card-border: var(--wb-card-border, var(--wb-border-default, rgba(255, 255, 255, 0.1)));
  --maker-input-bg: var(--wb-input-bg, var(--wb-dialog-input-bg, #0f0f11));
  --maker-input-border: var(--wb-input-border, var(--wb-dialog-input-border, rgba(255, 255, 255, 0.14)));
  --maker-text: var(--wb-text-primary, #f0f0f5);
  --maker-text-2: var(--wb-text-secondary, rgba(240, 240, 245, 0.72));
  --maker-muted: var(--wb-text-muted, rgba(240, 240, 245, 0.45));
  --maker-accent: var(--wb-accent-primary, #818cf8);
  --maker-accent-soft: var(--wb-accent-soft, rgba(129, 140, 248, 0.12));
  --maker-danger: var(--wb-status-danger, #f87171);
  --maker-radius: var(--wb-card-radius, 12px);
  --elx-color-primary: var(--maker-accent);
  --elx-text-color-primary: var(--maker-text);
  --elx-text-color-regular: var(--maker-text-2);
  --elx-text-color-secondary: var(--maker-muted);
  --elx-text-color-placeholder: var(--maker-muted);
  --elx-bg-surface: var(--maker-card-bg);
  --elx-fill-color: var(--maker-input-bg);
  --elx-fill-color-light: var(--maker-input-bg);
  --elx-border-color: var(--maker-input-border);
  display: flex;
  flex-direction: column;
  min-height: 0;
  height: 100%;
  overflow: hidden;
  color: var(--maker-text);
}

.simple-maker__top {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.75rem 1rem;
  width: 100%;
  max-width: 720px;
  margin: 0 auto;
  padding: 1.1rem 1rem 0.4rem;
  box-sizing: border-box;
}

.simple-maker__top--wide {
  max-width: 1100px;
}

.simple-maker__title {
  margin: 0;
  font-size: 1.125rem;
  font-weight: 600;
  letter-spacing: -0.01em;
  color: var(--maker-text);
}

.simple-maker__tabs {
  display: inline-flex;
  gap: 4px;
  flex-wrap: wrap;
}

.maker-tab {
  border: 1px solid transparent;
  border-radius: 999px;
  background: transparent;
  color: var(--maker-muted);
  padding: 6px 12px;
  font-size: 13px;
  font-weight: 500;
  cursor: pointer;
  transition: background 180ms ease, color 180ms ease, border-color 180ms ease;
  display: inline-flex;
  align-items: center;
  gap: 6px;
}

.maker-tab:hover {
  background: var(--maker-accent-soft);
  color: var(--maker-text-2);
}

.maker-tab--active {
  background: var(--maker-accent-soft);
  border-color: var(--maker-accent);
  color: var(--maker-text);
}

.maker-tab__badge {
  font-size: 11px;
  padding: 0 5px;
  border-radius: 999px;
  background: var(--maker-accent-soft);
  color: var(--maker-accent);
}

.simple-maker__body {
  flex: 1 1 auto;
  min-height: 0;
  overflow-y: auto;
  padding: 0.75rem 1rem 1.75rem;
}

.maker-card {
  max-width: 920px;
  margin: 0 auto;
  padding: 1.15rem 1.25rem;
  border-radius: var(--maker-radius);
  background: var(--maker-card-bg);
  border: 1px solid var(--maker-card-border);
}

.maker-card--narrow {
  max-width: 720px;
  padding: 1.4rem 1.5rem;
}

.sr-only {
  position: absolute;
  width: 1px;
  height: 1px;
  padding: 0;
  margin: -1px;
  overflow: hidden;
  clip: rect(0, 0, 0, 0);
  white-space: nowrap;
  border: 0;
}

.maker-card__head {
  margin-bottom: 0.6rem;
}

.maker-card__title {
  margin: 0 0 0.2rem;
  font-size: 0.95rem;
  font-weight: 600;
  color: var(--maker-text);
}

.maker-card__sub {
  margin: 0;
  font-size: 12px;
  color: var(--maker-muted);
}

.field-label {
  display: block;
  margin-bottom: 0.45rem;
  font-size: 12px;
  color: var(--maker-text-2);
}

.field-input,
.field-textarea,
.field-select {
  box-sizing: border-box;
  width: 100%;
  border-radius: 10px;
  border: 1px solid var(--maker-input-border);
  background: var(--maker-input-bg);
  color: var(--maker-text);
  padding: 0.55rem 0.7rem;
  font: inherit;
  font-size: 13px;
  line-height: 1.55;
}

.field-textarea {
  resize: vertical;
}

.field-input:focus,
.field-textarea:focus,
.field-select:focus {
  outline: none;
  border-color: var(--maker-accent);
  box-shadow: 0 0 0 3px var(--maker-accent-soft);
}

.maker-requirement {
  min-height: 140px;
}

.maker-utility-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.6rem 1rem;
  margin-top: 0.85rem;
}

.maker-upload {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.5rem;
}

.maker-more {
  margin-left: auto;
}

.maker-more[open] {
  flex: 1 0 100%;
  margin-left: 0;
  padding-top: 0.5rem;
  border-top: 1px solid var(--maker-card-border);
}

.maker-more__summary {
  list-style: none;
  cursor: pointer;
  font-size: 12px;
  color: var(--maker-muted);
  user-select: none;
}

.maker-more__summary::-webkit-details-marker {
  display: none;
}

.maker-more__summary:hover {
  color: var(--maker-text-2);
}

.maker-more[open] .maker-more__summary {
  margin-bottom: 0.5rem;
  color: var(--maker-text-2);
}

.maker-file-input {
  display: none;
}

.maker-upload__btn {
  background: transparent;
  border: 1px dashed var(--maker-input-border);
  color: var(--maker-text-2);
}

.maker-hint {
  font-size: 12px;
  color: var(--maker-muted);
}

.maker-files {
  list-style: none;
  margin: 0.7rem 0 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 0.35rem;
}

.maker-file {
  display: flex;
  align-items: center;
  gap: 0.55rem;
  padding: 0.4rem 0.6rem;
  border-radius: 8px;
  background: var(--maker-input-bg);
  border: 1px solid var(--maker-card-border);
  font-size: 12px;
}

.maker-file__name {
  flex: 1 1 auto;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--maker-text-2);
}

.maker-file__size,
.maker-file__status {
  flex: 0 0 auto;
  color: var(--maker-muted);
}

.maker-file__status--err {
  color: var(--maker-danger);
}

.maker-icon-btn {
  flex: 0 0 auto;
  border: none;
  background: transparent;
  color: var(--maker-muted);
  cursor: pointer;
  padding: 0.1rem 0.25rem;
}

.maker-icon-btn:hover {
  color: var(--maker-danger);
}

.maker-error {
  margin: 0.6rem 0 0;
  color: var(--maker-danger);
  font-size: 12px;
}

.maker-memory-hint {
  margin: 0.65rem 0 0;
  font-size: 12px;
  color: var(--maker-text-2);
}

.maker-link {
  border: none;
  background: transparent;
  color: var(--maker-accent);
  cursor: pointer;
  font-size: 12px;
  padding: 0 0.2rem;
}

.maker-actions {
  margin-top: 0.85rem;
  display: flex;
  justify-content: flex-end;
  gap: 0.5rem;
}

.maker-empty-draft {
  color: var(--maker-muted);
  font-size: 13px;
  text-align: center;
}

.memory-layout {
  display: grid;
  grid-template-columns: minmax(0, 1.35fr) minmax(0, 1fr);
  gap: 0.85rem;
  max-width: 1100px;
  margin: 0 auto;
  align-items: start;
}

.memory-chat,
.memory-side {
  max-width: none;
  margin: 0;
}

.memory-bubbles {
  height: 260px;
  padding: 0.5rem;
  border-radius: 10px;
  background: var(--maker-input-bg);
  border: 1px solid var(--maker-card-border);
}

.memory-bubbles :deep(.elx-bubble) {
  color: var(--maker-text);
  background: var(--wb-msg-ai-bg, rgba(255, 255, 255, 0.06));
}

.memory-bubbles :deep(.el-bubble-content) {
  color: var(--maker-text);
}

.memory-sender {
  flex: 1 1 auto;
  min-width: 0;
}

.memory-actions-row {
  display: flex;
  align-items: flex-end;
  gap: 0.5rem;
  flex: 0 0 auto;
}

.memory-welcome {
  background: transparent;
  color: var(--maker-text);
}

.memory-welcome :deep(.elx-welcome-title) {
  color: var(--maker-text);
}

.memory-welcome :deep(.elx-welcome-description) {
  color: var(--maker-muted);
}

.memory-files {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.6rem;
  margin-top: 0.65rem;
}

.memory-compose {
  display: flex;
  gap: 0.5rem;
  margin-top: 0.65rem;
}

.memory-compose .field-input {
  flex: 1 1 auto;
  min-width: 0;
}

.memory-drafts {
  display: flex;
  flex-direction: column;
  gap: 0.6rem;
}

.memory-draft {
  display: flex;
  flex-direction: column;
  gap: 0.4rem;
  padding: 0.55rem;
  border-radius: 10px;
  background: var(--maker-input-bg);
  border: 1px solid var(--maker-card-border);
}

.memory-draft__check {
  display: flex;
  align-items: center;
  gap: 0.45rem;
}

.memory-draft__title {
  flex: 1 1 auto;
  min-width: 0;
}

.memory-draft__cat {
  flex: 0 0 auto;
  width: auto;
}

.memory-welcome {
  padding: 0.25rem 0;
}

.memory-saved {
  margin-top: 0.9rem;
}

.memory-saved__title {
  margin: 0 0 0.45rem;
  font-size: 12px;
  font-weight: 600;
  color: var(--maker-text-2);
}

.memory-saved__item {
  padding: 0.5rem 0.6rem;
  margin-bottom: 0.45rem;
  border-radius: 8px;
  background: var(--maker-input-bg);
  border: 1px solid var(--maker-card-border);
}

.memory-saved__item-head {
  display: flex;
  align-items: center;
  gap: 0.45rem;
  font-size: 12px;
  color: var(--maker-text);
}

.memory-saved__tag {
  font-size: 11px;
  padding: 0 5px;
  border-radius: 999px;
  background: var(--maker-accent-soft);
  color: var(--maker-accent);
}

.memory-saved__content {
  margin: 0.35rem 0 0;
  font-size: 12px;
  line-height: 1.5;
  color: var(--maker-text-2);
  white-space: pre-wrap;
  word-break: break-word;
}

.memory-notice {
  margin: 0.7rem 0 0;
  font-size: 12px;
  color: var(--maker-text-2);
}

.simple-maker__review {
  width: 100%;
  max-width: 920px;
  margin: 0 auto;
  max-height: none;
  overflow: visible;
}

.maker-templates,
.memory-quick-rules {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.45rem;
  margin-bottom: 0.75rem;
}

.maker-chip {
  border: 1px solid var(--maker-input-border);
  border-radius: 999px;
  background: var(--maker-input-bg);
  color: var(--maker-text-2);
  padding: 4px 10px;
  font-size: 12px;
  cursor: pointer;
  transition: border-color 150ms ease, background 150ms ease, color 150ms ease;
}

.maker-chip:hover:not(:disabled) {
  border-color: var(--maker-accent);
  background: var(--maker-accent-soft);
  color: var(--maker-text);
}

.maker-chip:disabled {
  opacity: 0.55;
  cursor: not-allowed;
}

.maker-secondary-btn {
  background: transparent;
  border: 1px solid var(--maker-input-border);
  color: var(--maker-text-2);
}

.maker-secondary-btn:hover:not(:disabled) {
  border-color: var(--maker-accent);
  background: var(--maker-accent-soft);
  color: var(--maker-text);
}

.maker-btn-sm {
  padding: 4px 10px;
  font-size: 12px;
  white-space: nowrap;
}

.maker-card__head--row {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 0.75rem;
}

.maker-memory-footer {
  max-width: 1100px;
  margin: 0.85rem auto 0;
  display: flex;
  justify-content: flex-end;
  align-items: center;
  gap: 0.75rem;
}

.maker-empty-draft p {
  margin: 0 0 0.75rem;
}

.maker-handoff {
  display: flex;
  flex-direction: column;
  gap: 0.3rem;
}

.maker-onboard {
  max-width: 920px;
  margin: 0.75rem auto 0;
  padding: 0.75rem 0.9rem;
  border-radius: 12px;
  background: var(--maker-card-bg);
  border: 1px solid var(--maker-card-border);
}

.maker-onboard__head {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  justify-content: space-between;
  gap: 0.4rem 0.75rem;
  font-size: 13px;
  color: var(--maker-text);
}

.maker-onboard__summary {
  font-size: 12px;
  color: var(--maker-text-2);
}

.maker-onboard__steps {
  list-style: none;
  margin: 0.55rem 0 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 0.4rem;
}

.maker-onboard__step {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 0.45rem;
  font-size: 12px;
  color: var(--maker-text-2);
}

.maker-onboard__dot {
  flex: 0 0 auto;
  width: 8px;
  height: 8px;
  border-radius: 999px;
  background: var(--maker-muted);
}

.maker-onboard__step--running .maker-onboard__dot,
.maker-onboard__step--done .maker-onboard__dot {
  background: var(--maker-accent);
}

.maker-onboard__step--error .maker-onboard__dot {
  background: var(--maker-danger);
}

.maker-onboard__step--skipped .maker-onboard__dot {
  opacity: 0.4;
}

.maker-onboard__step--error .maker-onboard__label {
  color: var(--maker-danger);
}

.maker-onboard__label {
  color: var(--maker-text);
  font-weight: 500;
}

.maker-onboard__detail {
  color: var(--maker-text-2);
  word-break: break-word;
}

.maker-onboard__bench-retry,
.maker-onboard__bench-view {
  margin-left: 0.25rem;
}

.maker-bench__status {
  margin: 0.55rem 0 0;
  font-size: 13px;
  color: var(--maker-text-2);
  line-height: 1.5;
}

.maker-bench__head-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 0.5rem;
}

.maker-bench__autofix {
  margin-top: 0.6rem;
  padding: 0.65rem 0.85rem;
  border: 1px solid var(--maker-card-border, #e5e7eb);
  border-radius: 10px;
}

.maker-bench__autofix-list {
  margin: 0.4rem 0;
  padding-left: 1.1rem;
  font-size: 12px;
  line-height: 1.7;
  color: var(--maker-text, #111827);
}

.maker-bench__local {
  margin-top: 1rem;
  padding: 0.85rem 1rem;
  border: 1px solid var(--maker-card-border, #e5e7eb);
  border-radius: 12px;
  background: var(--maker-card-bg, #fff);
}

.maker-bench__local-title {
  font-size: 14px;
  color: var(--maker-text, #111827);
}

.maker-bench__local-label {
  display: block;
  margin: 0.5rem 0 0.3rem;
  font-size: 12px;
  color: var(--maker-text-2, #6b7280);
}

.maker-bench__host-input {
  width: 100%;
  padding: 0.5rem 0.65rem;
  border: 1px solid var(--maker-card-border, #d1d5db);
  border-radius: 8px;
  font-size: 13px;
  box-sizing: border-box;
}

.maker-bench__local-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 0.6rem;
  margin-top: 0.65rem;
}

.maker-bench__report {
  margin-top: 0.65rem;
}

.maker-bench__report :deep(.wb-six-dim-panel) {
  color: var(--maker-text);
}

.maker-bench__report :deep(.wb-six-dim-item),
.maker-bench__report :deep(.wb-six-dim-chip) {
  background: var(--maker-card-bg);
  border-color: var(--maker-card-border);
}

.maker-bench__report :deep(.wb-six-dim-item--low),
.maker-bench__report :deep(.wb-six-dim-chip--low) {
  border-color: rgba(220, 38, 38, 0.35);
}

.maker-bench__report :deep(.wb-six-dim-chip-label) {
  color: var(--maker-text);
}

.maker-bench__report :deep(.wb-six-dim-grid),
.maker-bench__report :deep(.wb-six-dim-axis) {
  stroke: rgba(0, 0, 0, 0.14);
}

.maker-bench__report :deep(.wb-six-dim-fill) {
  fill: rgba(108, 99, 255, 0.2);
}

.maker-bench__report :deep(.wb-six-dim-stroke) {
  stroke: #6c63ff;
}

.maker-bench__report :deep(.wb-six-dim-vertex) {
  fill: #6c63ff;
}

.maker-bench__report :deep(.wb-six-dim-label) {
  fill: var(--maker-text-2, #4b5563);
}

.maker-bench__report :deep(.wb-six-dim-score) {
  fill: #6c63ff;
}

.maker-bench__report :deep(.wb-six-dim-item-score),
.maker-bench__report :deep(.wb-six-dim-chip-score) {
  color: #6c63ff;
}

.maker-bench__report :deep(.wb-six-dim-item-desc),
.maker-bench__report :deep(.wb-six-dim-reasons),
.maker-bench__report :deep(.wb-six-dim-pipe),
.maker-bench__report :deep(.wb-six-dim-scale) {
  opacity: 1;
  color: var(--maker-text-2, #4b5563);
}

.maker-bench__report :deep(.wb-six-dim-panel-foot) {
  border-top-color: var(--maker-card-border);
}

.maker-bench__report :deep(.wb-six-dim-optimize-btn) {
  color: var(--maker-accent, #4f46e5);
}

.maker-bench__report :deep(.wb-six-dim-grade--a) {
  background: rgba(34, 197, 94, 0.15);
  color: #15803d;
  border-color: rgba(34, 197, 94, 0.4);
}

.maker-bench__report :deep(.wb-six-dim-grade--b) {
  background: rgba(59, 130, 246, 0.14);
  color: #1d4ed8;
  border-color: rgba(59, 130, 246, 0.38);
}

.maker-bench__report :deep(.wb-six-dim-grade--p) {
  background: rgba(20, 184, 166, 0.14);
  color: #0f766e;
  border-color: rgba(20, 184, 166, 0.36);
}

.maker-bench__report :deep(.wb-six-dim-grade--c) {
  background: rgba(234, 179, 8, 0.16);
  color: #a16207;
  border-color: rgba(234, 179, 8, 0.4);
}

.maker-bench__report :deep(.wb-six-dim-grade--d) {
  background: rgba(249, 115, 22, 0.14);
  color: #c2410c;
  border-color: rgba(249, 115, 22, 0.38);
}

.maker-bench__report :deep(.wb-six-dim-grade--f),
.maker-bench__report :deep(.wb-six-dim-grade--g) {
  background: rgba(239, 68, 68, 0.14);
  color: #b91c1c;
  border-color: rgba(239, 68, 68, 0.4);
}

.maker-bench__report :deep(.wb-six-dim-pass) {
  color: #15803d;
}

.maker-bench__report :deep(.wb-six-dim-fail) {
  color: #b91c1c;
}

.maker-bench__optimize-notice {
  margin: 8px 0 0;
  font-size: 12px;
  color: var(--maker-accent, #4f46e5);
}

.maker-bench__running {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  margin-top: 0.65rem;
  padding: 10px 12px;
  border-radius: 10px;
  background: var(--maker-accent-soft);
}

.maker-bench__running-body strong {
  font-size: 13px;
  color: var(--maker-text);
}

.maker-bench__running-body .maker-hint {
  margin: 4px 0 0;
  line-height: 1.5;
}

.maker-bench__spinner {
  flex: 0 0 auto;
  width: 16px;
  height: 16px;
  margin-top: 2px;
  border-radius: 50%;
  border: 2px solid var(--maker-accent-soft);
  border-top-color: var(--maker-accent);
  animation: maker-bench-spin 0.8s linear infinite;
}

@keyframes maker-bench-spin {
  to {
    transform: rotate(360deg);
  }
}

.maker-history-list {
  list-style: none;
  margin: 0.6rem 0 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 0.55rem;
}

.maker-history-item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 0.75rem;
  padding: 0.7rem 0.8rem;
  border: 1px solid var(--maker-border, rgba(0, 0, 0, 0.1));
  border-radius: 10px;
  background: var(--maker-card-bg, rgba(255, 255, 255, 0.72));
}

.maker-history-item__main {
  min-width: 0;
  flex: 1 1 auto;
  display: flex;
  flex-direction: column;
  gap: 0.2rem;
}

.maker-history-item__top {
  display: flex;
  align-items: baseline;
  gap: 0.4rem;
  flex-wrap: wrap;
}

.maker-history-item__name {
  color: var(--maker-text, #1f2328);
  font-size: 0.88rem;
}

.maker-history-item__role {
  color: var(--maker-text-2, #6b7280);
  font-size: 0.75rem;
}

.maker-history-item__version {
  color: var(--maker-text-2, #6b7280);
  font-size: 0.7rem;
  padding: 0.05rem 0.35rem;
  border: 1px solid var(--maker-border, rgba(0, 0, 0, 0.1));
  border-radius: 999px;
}

.maker-history-item__time {
  margin-left: auto;
  color: var(--maker-text-2, #6b7280);
  font-size: 0.72rem;
  white-space: nowrap;
}

.maker-history-item__brief {
  margin: 0;
  color: var(--maker-text-2, #4b5563);
  font-size: 0.78rem;
  line-height: 1.45;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
  word-break: break-word;
}

.maker-history-item__open {
  flex: 0 0 auto;
}

@media (max-width: 640px) {
  .maker-history-item {
    align-items: flex-start;
    flex-direction: column;
  }
  .maker-history-item__open {
    align-self: flex-end;
  }
}

@media (max-width: 900px) {
  .memory-layout {
    grid-template-columns: 1fr;
  }
  .memory-compose {
    flex-wrap: wrap;
  }
}

@media (max-width: 640px) {
  .simple-maker__top {
    padding: 0.5rem 0.6rem 0.2rem;
  }
  .simple-maker__body {
    padding: 0.5rem 0.6rem 1rem;
  }
  .maker-card {
    padding: 0.85rem;
  }
}
</style>
