<template>
  <section class="market-chat" data-tour="store-shell" aria-label="AI 市场智能对话">
    <header class="mc-top">
      <div class="mc-top__left">
        <slot name="top-left" />
        <h1 class="mc-title">AI 市场</h1>
        <div class="mc-type-switch" role="radiogroup" aria-label="市场类型">
          <button
            type="button"
            class="mc-type-btn"
            :class="{ active: marketType === 'employee' }"
            :aria-pressed="marketType === 'employee'"
            @click="$emit('select-type', 'employee')"
          >
            员工
          </button>
          <button
            type="button"
            class="mc-type-btn"
            :class="{ active: marketType === 'module' }"
            :aria-pressed="marketType === 'module'"
            @click="$emit('select-type', 'module')"
          >
            模块
          </button>
        </div>
      </div>
      <div class="mc-top__right">
        <button type="button" class="mc-ghost-btn" @click="browseAll">
          <i class="fa fa-th-large" aria-hidden="true"></i>
          <span>全部目录</span>
        </button>
        <slot name="top-right" />
      </div>
    </header>

    <slot name="banner" />

    <div ref="threadRef" class="mc-thread" role="log" aria-live="polite">
      <div v-if="!turns.length" class="mc-empty">
        <div class="mc-empty__hero">
          <div class="mc-avatar mc-avatar--hero" aria-hidden="true">小C</div>
          <h2 class="mc-empty__title">你想找什么 AI 员工，或想做什么？</h2>
          <p v-if="loadError && !items.length" class="mc-empty__sub mc-empty__sub--error" role="alert">
            {{ loadError }}
          </p>
          <p v-else class="mc-empty__sub">
            {{
              loading && !items.length
                ? '正在同步 AI 市场目录…'
                : `已接入 ${items.length} 个公开${marketType === 'module' ? '模块' : '员工'}${refreshing ? '（同步中…）' : ''}；没有现成的，也可以直接按需求生成草稿。`
            }}
          </p>
        </div>

        <div class="mc-starters" role="group" aria-label="快速开始">
          <button
            v-for="starter in MARKET_CHAT_STARTERS"
            :key="starter.label"
            type="button"
            class="mc-starter"
            :class="{ 'mc-starter--make': starter.intent === 'make' }"
            @click="submitPrompt(starter.prompt)"
          >
            {{ starter.label }}
          </button>
        </div>

        <div v-if="featuredPacks.length && marketType === 'employee'" class="mc-packs">
          <button
            v-for="pack in featuredPacks"
            :key="pack.tab"
            type="button"
            class="mc-pack"
            :data-tour="`store-nav-${pack.tab}`"
            @click="openPack(pack)"
          >
            <strong>{{ pack.label }}</strong>
            <span>{{ pack.description }}</span>
            <small v-if="pack.total !== undefined">{{ pack.total }} 个员工 →</small>
          </button>
        </div>

        <button type="button" class="mc-browse-link" @click="browseAll">
          {{
            items.length
              ? `查看全部 ${items.length} 个${marketType === 'module' ? '模块' : '员工'} →`
              : '查看全部目录 →'
          }}
        </button>
      </div>

      <div v-else class="mc-messages">
        <div v-for="turn in turns" :key="turn.id" class="mc-turn">
          <div class="mc-bubble mc-bubble--user">{{ turn.userText }}</div>

          <div class="mc-reply">
            <span class="mc-avatar" aria-hidden="true">小C</span>
            <div class="mc-reply__body">
              <p class="mc-reply__text">{{ turn.replyText }}</p>

              <p v-if="turn.streaming" class="mc-status-line">
                {{ turn.statusText || '正在思考…' }}
                <button type="button" class="mc-stop-link" @click="stopActiveStream">停止</button>
              </p>
              <p v-else-if="turn.assistantReply" class="mc-assistant-prose">{{ turn.assistantReply }}</p>

              <div v-if="turn.matches.length" class="mc-cards">
                <article
                  v-for="item in turn.matches"
                  :key="String(item.pkg_id || item.id)"
                  class="mc-card"
                >
                  <header class="mc-card__head" @click="$emit('card-open', item)">
                    <div class="mc-card__avatar">
                      <img
                        v-if="marketType === 'employee' && avatarFor(item) && !failedAvatars[avatarKey(item)]"
                        :src="avatarFor(item)"
                        alt=""
                        loading="lazy"
                        @error="failedAvatars[avatarKey(item)] = true"
                      />
                      <i v-else :class="modIconClass(item)" aria-hidden="true"></i>
                    </div>
                    <div class="mc-card__titles">
                      <h3 class="mc-card__name">{{ item.name }}</h3>
                      <p class="mc-card__meta">
                        <span>{{ collectionLabel(item) || 'AI 员工' }}</span>
                        <span v-if="item.price !== undefined" class="mc-card__price">
                          {{ Number(item.price) <= 0 ? '免费' : `¥${Number(item.price).toFixed(2)}` }}
                        </span>
                      </p>
                    </div>
                  </header>
                  <p class="mc-card__desc" @click="$emit('card-open', item)">
                    {{ item.description || '暂无描述' }}
                  </p>
                  <div class="mc-card__actions">
                    <slot name="card-actions" :item="item">
                      <button
                        type="button"
                        class="mc-card-btn mc-card-btn--primary"
                        @click="$emit('primary-action', item)"
                      >
                        查看
                      </button>
                      <button
                        type="button"
                        class="mc-card-btn"
                        @click="$emit('card-open', item)"
                      >
                        详情
                      </button>
                    </slot>
                  </div>
                </article>
              </div>

              <div v-if="turn.totalMatches > turn.matches.length" class="mc-reply__more">
                <button
                  type="button"
                  class="mc-browse-link"
                  @click="expandTurnMatches(turn)"
                >
                  查看全部 {{ turn.totalMatches }} 个匹配 →
                </button>
              </div>

              <div v-if="turn.suggestMake" class="mc-make-card">
                <div class="mc-make-card__copy">
                  <strong>制作专属 AI 员工（草稿不上架）</strong>
                  <p>
                    {{
                      turn.makeBrief
                        ? `将带上你的需求：「${turn.makeBrief.slice(0, 80)}${turn.makeBrief.length > 80 ? '…' : ''}」`
                        : '描述岗位职责，上传参考资料，一键生成草稿并保存在你的员工库。'
                    }}
                  </p>
                </div>
                <slot name="make-action" :brief="turn.makeBrief">
                  <button
                    type="button"
                    class="mc-primary-btn"
                    @click="$emit('make-employee', turn.makeBrief)"
                  >
                    去制作 AI 员工
                  </button>
                </slot>
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>

    <footer class="mc-composer-wrap">
      <form class="mc-composer" @submit.prevent="submitDraft">
        <label class="sr-only" for="mc-input">描述需求或搜索员工</label>
        <textarea
          id="mc-input"
          v-model="draft"
          class="mc-input"
          rows="1"
          placeholder="想找什么员工，或直接描述要做什么？（Enter 发送）"
          @keydown.enter.exact.prevent="submitDraft"
        />
        <button
          v-if="turns.length"
          type="button"
          class="mc-ghost-btn mc-ghost-btn--sm"
          @click="resetTurns"
        >
          清空
        </button>
        <button
          v-if="activeCtrl"
          type="button"
          class="mc-send-btn mc-send-btn--stop"
          aria-label="停止回复"
          @click="stopActiveStream"
        >
          <i class="fa fa-stop" aria-hidden="true"></i>
        </button>
        <button
          v-else
          type="submit"
          class="mc-send-btn"
          :disabled="!draft.trim()"
          aria-label="发送"
        >
          <i class="fa fa-arrow-up" aria-hidden="true"></i>
        </button>
      </form>
      <p class="mc-footnote">
        基于真实公开目录匹配，问答走统一小 C 通道；没有现成员工时可一键生成草稿（不上架市场）。
      </p>
    </footer>

    <slot name="after" />
  </section>
</template>

<script setup lang="ts" generic="T extends { id?: string | number; pkg_id?: string; name?: string; description?: string; industry?: string; price?: number }">
import { nextTick, onBeforeUnmount, reactive, ref, watch } from 'vue'
import type { MarketType } from '../../constants/marketCatalogClassification'
import type { MarketFeaturedPack } from '../../constants/modStoreNavigation'
import {
  MARKET_CHAT_STARTERS,
  buildMakeEmployeeBrief,
  detectMarketChatIntent,
  rankMarketCatalogMatches,
  shouldAskAssistant,
} from './marketChatHelpers'

export interface MarketChatTurn<Item> {
  id: string
  userText: string
  query: string
  replyText: string
  assistantReply: string
  statusText: string
  streaming: boolean
  matches: Item[]
  allMatches: Item[]
  totalMatches: number
  suggestMake: boolean
  makeBrief: string
}

export interface MarketAssistantRequest<Item> {
  userText: string
  history: Array<{ role: 'user' | 'assistant'; content: string }>
  matches: Item[]
  onProgress: (message: string) => void
  onDelta: (text: string) => void
  signal: AbortSignal
}

const props = defineProps<{
  marketType: MarketType
  items: T[]
  loading: boolean
  refreshing?: boolean
  loadError?: string
  initialQuery?: string
  featuredPacks: Array<MarketFeaturedPack & { total?: number }>
  avatarFor: (item: T) => string
  modIconClass: (item: T) => string
  collectionLabel: (item: T) => string
  resolvePackItems?: (pack: MarketFeaturedPack) => T[]
  askAssistant?: (req: MarketAssistantRequest<T>) => Promise<string>
}>()

const emit = defineEmits<{
  (e: 'select-type', type: MarketType): void
  (e: 'open-pack', tab: string): void
  (e: 'card-open', item: T): void
  (e: 'primary-action', item: T): void
  (e: 'make-employee', brief: string): void
}>()

const draft = ref('')
const turns = ref<Array<MarketChatTurn<T>>>([])
const threadRef = ref<HTMLElement | null>(null)
const activeCtrl = ref<AbortController | null>(null)
const appliedInitialQuery = ref('')
const failedAvatars = ref<Record<string, boolean>>({})

function avatarKey(item: T): string {
  return String(item.pkg_id || item.id || item.name || '')
}

function stopActiveStream() {
  if (!activeCtrl.value) return
  activeCtrl.value.abort()
  activeCtrl.value = null
}

onBeforeUnmount(stopActiveStream)

async function scrollToBottom() {
  await nextTick()
  if (threadRef.value) {
    threadRef.value.scrollTop = threadRef.value.scrollHeight
  }
}

function buildHistory(limit = 8): Array<{ role: 'user' | 'assistant'; content: string }> {
  const out: Array<{ role: 'user' | 'assistant'; content: string }> = []
  for (const t of turns.value.slice(-limit)) {
    out.push({ role: 'user', content: t.userText })
    const ans = (t.assistantReply || t.replyText).trim()
    if (ans) out.push({ role: 'assistant', content: ans })
  }
  return out
}

async function runAssistantForTurn(turn: MarketChatTurn<T>, userText: string) {
  if (!props.askAssistant) return
  stopActiveStream()
  const ctrl = new AbortController()
  activeCtrl.value = ctrl
  turn.streaming = true
  turn.statusText = '正在连接小 C…'
  const history = buildHistory(8)
  try {
    const finalText = await props.askAssistant({
      userText,
      history,
      matches: turn.matches,
      onProgress: (msg) => {
        if (!ctrl.signal.aborted && msg) turn.statusText = msg
      },
      onDelta: (text) => {
        if (!ctrl.signal.aborted && text) {
          turn.assistantReply = text
          void scrollToBottom()
        }
      },
      signal: ctrl.signal,
    })
    if (!ctrl.signal.aborted && finalText) {
      turn.assistantReply = finalText
    }
  } catch {
    if (ctrl.signal.aborted) {
      if (!turn.assistantReply) turn.statusText = '已停止回复'
    } else if (!turn.matches.length) {
      turn.suggestMake = true
      turn.makeBrief = turn.makeBrief || userText.slice(0, 2000)
    }
  } finally {
    turn.streaming = false
    if (activeCtrl.value === ctrl) activeCtrl.value = null
    void scrollToBottom()
  }
}

function makeTurnId() {
  return `${Date.now()}-${Math.random().toString(36).slice(2, 7)}`
}

function submitPrompt(raw: string) {
  const text = raw.trim()
  if (!text) return
  draft.value = ''

  const intent = detectMarketChatIntent(text)
  if (intent === 'make') {
    const brief = buildMakeEmployeeBrief(text)
    const turn = reactive<MarketChatTurn<T>>({
      id: makeTurnId(),
      userText: text,
      query: text,
      replyText: '好的，直接帮你转到员工制作页生成专属草稿（不会自动上架市场）。',
      assistantReply: '',
      statusText: '',
      streaming: false,
      matches: [],
      allMatches: [],
      totalMatches: 0,
      suggestMake: true,
      makeBrief: brief,
    })
    turns.value.push(turn)
    void scrollToBottom()
    return
  }

  const rankedAll = rankMarketCatalogMatches(text, props.items, props.items.length || 6)
  const matches = rankedAll.matches.slice(0, 6)
  const total = rankedAll.total
  const wantAssistant = Boolean(props.askAssistant) && shouldAskAssistant(text, matches.length)
  const kindLabel = props.marketType === 'module' ? '模块' : '员工'
  const replyText = matches.length
    ? `在公开目录里找到 ${total} 个相关${kindLabel}，先给你看最匹配的 ${matches.length} 个：`
    : props.loadError && !props.items.length
      ? `${props.loadError}，暂时无法完成目录匹配。`
      : props.loading && !props.items.length
        ? '目录还在同步中，你可以稍后再发一次，或直接按这个需求制作专属员工：'
        : wantAssistant
          ? '目录里暂未找到直接同名匹配，我先让小 C 帮你解答，也可以直接按需求制作草稿：'
          : '公开目录里暂未找到现成匹配，可以直接按这个需求生成草稿（不上架市场）：'

  const turn = reactive<MarketChatTurn<T>>({
    id: makeTurnId(),
    userText: text,
    query: text,
    replyText,
    assistantReply: '',
    statusText: '',
    streaming: false,
    matches,
    allMatches: rankedAll.matches,
    totalMatches: total,
    suggestMake: matches.length === 0,
    makeBrief: matches.length === 0 ? text.slice(0, 2000) : '',
  })
  turns.value.push(turn)
  void scrollToBottom()
  if (wantAssistant) {
    void runAssistantForTurn(turn, text)
  }
}

function browseAll() {
  const kindLabel = props.marketType === 'module' ? '模块' : '员工'
  const list = [...props.items]
  const turn = reactive<MarketChatTurn<T>>({
    id: makeTurnId(),
    userText: `查看全部${kindLabel}`,
    query: '',
    replyText: list.length
      ? `当前公开目录共有 ${list.length} 个${kindLabel}：`
      : props.loadError
        ? `${props.loadError}`
        : props.loading
          ? `正在同步公开${kindLabel}目录…`
          : `当前公开目录暂无可展示${kindLabel}。`,
    assistantReply: '',
    statusText: '',
    streaming: false,
    matches: list,
    allMatches: list,
    totalMatches: list.length,
    suggestMake: false,
    makeBrief: '',
  })
  turns.value.push(turn)
  void scrollToBottom()
}

function openPack(pack: MarketFeaturedPack) {
  emit('open-pack', pack.tab)
  const resolved = props.resolvePackItems
    ? props.resolvePackItems(pack)
    : rankMarketCatalogMatches(pack.label, props.items, props.items.length || 6).matches
  const turn = reactive<MarketChatTurn<T>>({
    id: makeTurnId(),
    userText: `查看「${pack.label}」`,
    query: pack.label,
    replyText: resolved.length
      ? `「${pack.label}」共找到 ${resolved.length} 个成员：`
      : `正在为你切换「${pack.label}」…若目录暂无匹配，也可以直接按需求生成草稿。`,
    assistantReply: '',
    statusText: '',
    streaming: false,
    matches: resolved,
    allMatches: resolved,
    totalMatches: resolved.length,
    suggestMake: resolved.length === 0,
    makeBrief: resolved.length === 0 ? `${pack.label}：${pack.description}` : '',
  })
  turns.value.push(turn)
  void scrollToBottom()
}

function expandTurnMatches(turn: MarketChatTurn<T>) {
  if (turn.allMatches.length > turn.matches.length) {
    turn.matches = [...turn.allMatches]
  }
}

watch(
  () => [props.initialQuery, props.loading, props.items.length] as const,
  ([rawQuery, isLoading]) => {
    const q = String(rawQuery || '').trim()
    if (!q || q === appliedInitialQuery.value || isLoading) return
    appliedInitialQuery.value = q
    submitPrompt(q)
  },
  { immediate: true },
)

function submitDraft() {
  submitPrompt(draft.value)
}

function resetTurns() {
  stopActiveStream()
  turns.value = []
}
</script>

<style scoped>
.market-chat {
  --mc-blue: var(--site-blue, var(--boss, #0b63f6));
  --mc-blue-dark: #084fc4;
  --mc-blue-soft: var(--boss-soft, #eef4ff);
  --mc-bg: #f8fafc;
  --mc-surface: #ffffff;
  --mc-border: #e2e8f0;
  --mc-text: #0f172a;
  --mc-muted: #64748b;
  display: flex;
  flex-direction: column;
  height: 100%;
  min-height: 0;
  background: var(--mc-bg);
  color: var(--mc-text);
}

.mc-top {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px 16px;
  padding: 12px 20px;
  background: var(--mc-surface);
  border-bottom: 1px solid var(--mc-border);
  flex-shrink: 0;
}

.mc-top__left,
.mc-top__right {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 12px;
}

.mc-title {
  margin: 0;
  font-size: 17px;
  font-weight: 700;
  letter-spacing: -0.02em;
}

.mc-type-switch {
  display: inline-flex;
  padding: 3px;
  border-radius: 999px;
  background: #f1f5f9;
  border: 1px solid var(--mc-border);
}

.mc-type-btn {
  border: 0;
  background: transparent;
  color: var(--mc-muted);
  font-size: 12px;
  font-weight: 500;
  padding: 4px 12px;
  border-radius: 999px;
  cursor: pointer;
}

.mc-type-btn.active {
  background: var(--mc-surface);
  color: var(--mc-text);
  font-weight: 600;
  box-shadow: 0 1px 2px rgba(15, 23, 42, 0.08);
}

.mc-ghost-btn,
.mc-primary-btn,
:slotted(.mc-ghost-btn),
:slotted(.mc-primary-btn) {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  box-sizing: border-box;
  min-height: 34px;
  padding: 6px 12px;
  border-radius: 8px;
  font-size: 13px;
  font-weight: 500;
  text-decoration: none;
  cursor: pointer;
  white-space: nowrap;
}

.mc-ghost-btn,
:slotted(.mc-ghost-btn) {
  border: 1px solid var(--mc-border, #e2e8f0);
  background: var(--mc-surface, #fff);
  color: #334155;
}

.mc-ghost-btn:hover,
:slotted(.mc-ghost-btn:hover) {
  border-color: #cbd5e1;
  background: #f8fafc;
}

.mc-primary-btn,
:slotted(.mc-primary-btn) {
  border: 1px solid var(--mc-blue, #0b63f6);
  background: var(--mc-blue, #0b63f6);
  color: #fff;
  font-weight: 600;
}

.mc-primary-btn:hover,
:slotted(.mc-primary-btn:hover) {
  background: var(--mc-blue-dark, #084fc4);
}

:slotted(.mc-link) {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 13px;
  font-weight: 600;
  color: var(--mc-blue, #0b63f6);
  text-decoration: none;
  padding: 6px 8px;
  border-radius: 8px;
}

:slotted(.mc-link:hover) {
  background: var(--mc-blue-soft, #eef4ff);
}

:slotted(.mc-banner) {
  max-width: 820px;
  width: calc(100% - 32px);
  margin: 12px auto 0;
  padding: 10px 14px;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  border-radius: 10px;
  background: var(--mc-blue-soft, #eef4ff);
  border: 1px solid #bfdbfe;
  color: #1e3a8a;
  font-size: 13px;
}

:slotted(.mc-card-btn) {
  flex: 1;
  border: 1px solid var(--mc-border, #e2e8f0);
  background: var(--mc-surface, #fff);
  color: #334155;
  border-radius: 8px;
  padding: 6px 10px;
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
}

:slotted(.mc-card-btn--primary) {
  border-color: var(--mc-blue, #0b63f6);
  background: var(--mc-blue, #0b63f6);
  color: #fff;
  font-weight: 600;
}

.mc-ghost-btn--sm {
  min-height: 28px;
  padding: 4px 10px;
  font-size: 12px;
}

.mc-thread {
  flex: 1 1 auto;
  min-height: 0;
  overflow-y: auto;
  padding: 24px 16px 20px;
}

.mc-empty,
.mc-messages {
  max-width: 820px;
  margin: 0 auto;
}

.mc-empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  text-align: center;
  padding: 28px 0 12px;
  gap: 20px;
}

.mc-empty__hero {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 10px;
}

.mc-avatar {
  flex: 0 0 auto;
  width: 32px;
  height: 32px;
  border-radius: 50%;
  display: inline-grid;
  place-items: center;
  background: linear-gradient(135deg, #2563eb, #0b63f6);
  color: #fff;
  font-size: 11px;
  font-weight: 700;
}

.mc-avatar--hero {
  width: 44px;
  height: 44px;
  font-size: 14px;
  box-shadow: 0 6px 18px rgba(11, 99, 246, 0.22);
}

.mc-empty__title {
  margin: 0;
  font-size: clamp(22px, 3vw, 28px);
  font-weight: 700;
  letter-spacing: -0.02em;
}

.mc-empty__sub {
  margin: 0;
  font-size: 14px;
  color: var(--mc-muted);
  max-width: 540px;
}

.mc-empty__sub--error {
  color: #b91c1c;
}

.mc-starters {
  display: flex;
  flex-wrap: wrap;
  justify-content: center;
  gap: 8px;
}

.mc-starter {
  border: 1px solid var(--mc-border);
  background: var(--mc-surface);
  color: #334155;
  padding: 8px 14px;
  border-radius: 999px;
  font-size: 13px;
  cursor: pointer;
}

.mc-starter:hover {
  border-color: #93c5fd;
  color: var(--mc-blue-dark);
}

.mc-starter--make {
  border-color: #bfdbfe;
  background: var(--mc-blue-soft);
  color: var(--mc-blue-dark);
  font-weight: 600;
}

.mc-packs {
  width: 100%;
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
  gap: 12px;
  margin-top: 4px;
}

.mc-pack {
  border: 1px solid var(--mc-border);
  background: var(--mc-surface);
  border-radius: 14px;
  padding: 16px;
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 6px;
  text-align: left;
  cursor: pointer;
}

.mc-pack:hover {
  border-color: #93c5fd;
  box-shadow: 0 8px 20px rgba(15, 23, 42, 0.06);
}

.mc-pack strong {
  font-size: 15px;
  color: var(--mc-text);
}

.mc-pack span {
  font-size: 12px;
  line-height: 1.5;
  color: var(--mc-muted);
}

.mc-pack small {
  margin-top: auto;
  font-size: 12px;
  font-weight: 600;
  color: var(--mc-blue);
}

.mc-browse-link {
  border: 0;
  background: transparent;
  color: var(--mc-blue);
  font-size: 13px;
  font-weight: 600;
  cursor: pointer;
  padding: 4px 8px;
}

.mc-browse-link:hover {
  color: var(--mc-blue-dark);
  text-decoration: underline;
}

.mc-messages {
  display: flex;
  flex-direction: column;
  gap: 20px;
}

.mc-turn {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.mc-bubble--user {
  align-self: flex-end;
  max-width: min(82%, 560px);
  padding: 10px 14px;
  border-radius: 16px 16px 4px 16px;
  background: var(--mc-blue);
  color: #fff;
  font-size: 14px;
  line-height: 1.5;
  word-break: break-word;
}

.mc-reply {
  display: flex;
  align-items: flex-start;
  gap: 10px;
}

.mc-reply__body {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.mc-reply__text {
  margin: 4px 0 0;
  font-size: 14px;
  line-height: 1.6;
  color: var(--mc-text);
}

.mc-status-line {
  margin: 0;
  font-size: 12px;
  color: var(--mc-muted);
  display: inline-flex;
  align-items: center;
  gap: 8px;
}

.mc-stop-link {
  border: 0;
  background: transparent;
  color: var(--mc-blue);
  font-size: 12px;
  cursor: pointer;
  padding: 0;
}

.mc-assistant-prose {
  margin: 0;
  padding: 12px 14px;
  border-radius: 12px;
  border: 1px solid var(--mc-border);
  background: var(--mc-surface);
  font-size: 14px;
  line-height: 1.65;
  white-space: pre-wrap;
  word-break: break-word;
}

.mc-cards {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(230px, 1fr));
  gap: 10px;
}

.mc-card {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 14px;
  border-radius: 12px;
  border: 1px solid var(--mc-border);
  background: var(--mc-surface);
}

.mc-card__head {
  display: flex;
  align-items: center;
  gap: 10px;
  cursor: pointer;
}

.mc-card__avatar {
  flex: 0 0 auto;
  width: 38px;
  height: 38px;
  border-radius: 10px;
  background: var(--mc-blue-soft);
  color: var(--mc-blue);
  display: grid;
  place-items: center;
  overflow: hidden;
  font-size: 16px;
}

.mc-card__avatar img {
  width: 100%;
  height: 100%;
  object-fit: cover;
}

.mc-card__titles {
  min-width: 0;
}

.mc-card__name {
  margin: 0;
  font-size: 14px;
  font-weight: 600;
  color: var(--mc-text);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.mc-card__meta {
  margin: 2px 0 0;
  font-size: 12px;
  color: var(--mc-muted);
  display: flex;
  align-items: center;
  gap: 8px;
}

.mc-card__price {
  color: #047857;
  font-weight: 600;
}

.mc-card__desc {
  margin: 0;
  font-size: 12px;
  line-height: 1.5;
  color: #475569;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
  cursor: pointer;
}

.mc-card__actions {
  margin-top: auto;
  display: flex;
  gap: 8px;
}

.mc-card-btn {
  flex: 1;
  border: 1px solid var(--mc-border);
  background: var(--mc-surface);
  color: #334155;
  border-radius: 8px;
  padding: 6px 10px;
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
}

.mc-card-btn--primary {
  border-color: var(--mc-blue);
  background: var(--mc-blue);
  color: #fff;
  font-weight: 600;
}

.mc-make-card {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 14px 16px;
  border-radius: 12px;
  border: 1px solid #bfdbfe;
  background: var(--mc-blue-soft);
}

.mc-make-card__copy strong {
  display: block;
  font-size: 14px;
  color: #1e3a8a;
}

.mc-make-card__copy p {
  margin: 4px 0 0;
  font-size: 12px;
  color: #334155;
}

.mc-composer-wrap {
  flex-shrink: 0;
  padding: 10px 16px 16px;
  background: linear-gradient(180deg, rgba(248, 250, 252, 0.85) 0%, var(--mc-bg) 35%);
  border-top: 1px solid rgba(226, 232, 240, 0.7);
}

.mc-composer {
  max-width: 820px;
  margin: 0 auto;
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 10px 8px 16px;
  border-radius: 16px;
  border: 1.5px solid #cbd5e1;
  background: var(--mc-surface);
  box-shadow: 0 4px 18px rgba(15, 23, 42, 0.05);
}

.mc-composer:focus-within {
  border-color: var(--mc-blue);
  box-shadow: 0 4px 20px rgba(11, 99, 246, 0.12);
}

.mc-input {
  flex: 1;
  min-width: 0;
  border: 0;
  outline: none;
  resize: none;
  background: transparent;
  font-family: inherit;
  font-size: 14px;
  line-height: 1.5;
  color: var(--mc-text);
  max-height: 120px;
}

.mc-send-btn {
  flex: 0 0 auto;
  width: 34px;
  height: 34px;
  border: 0;
  border-radius: 50%;
  background: var(--mc-blue);
  color: #fff;
  cursor: pointer;
  display: inline-grid;
  place-items: center;
}

.mc-send-btn--stop {
  background: #475569;
}

.mc-send-btn:disabled {
  background: #cbd5e1;
  cursor: default;
}

.mc-footnote {
  max-width: 820px;
  margin: 8px auto 0;
  text-align: center;
  font-size: 11px;
  color: #94a3b8;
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

@media (max-width: 640px) {
  .mc-top {
    padding: 10px 12px;
  }

  .mc-empty {
    padding-top: 12px;
  }

  .mc-packs,
  .mc-cards {
    grid-template-columns: 1fr;
  }
}
</style>
