<template>
  <div ref="scrollEl" class="chat-history" :class="{ 'chat-history--corp': corpMode }" role="log" aria-label="对话历史" aria-live="polite" @scroll.passive="onScroll">
    <CorpWelcomeBoard
      v-if="!reception && showCorpWelcome"
      :title="welcomeTitle"
      :subtitle="emptyDesc"
      :tasks="quickTips"
      :is-contact-page="isContactPage"
      :is-mobile-contact="isMobileContact"
      @task="onTask"
    />
    <div v-else-if="!reception && !messages.length && quickTips.length" class="chat-empty">
      <p class="chat-empty-title">需要我做什么？</p>
      <p class="chat-empty-desc">{{ emptyDesc }}</p>
      <p class="chat-empty-sub">
        <button v-for="(tip, i) in quickTips" :key="i" type="button" class="quick-tip" @click="onQuickTip(tip)">
          {{ tip.label }}
        </button>
      </p>
    </div>

    <AgentMessageBubble v-for="msg in messages" :key="msg.id" :msg="msg" />

    <div v-if="reception && !messages.some(message => message.role === 'user')" class="reception-choices" role="group" aria-label="选择咨询内容">
      <button v-for="choice in CORP_RECEPTION_ACTIONS" :key="choice.label" type="button"
        :disabled="agentStore.isLoading" @click="onQuickTip(choice)">{{ choice.label }}</button>
    </div>

    <button v-if="!followingLatest && messages.length" type="button" class="chat-follow-latest" aria-label="查看最新消息" @click="jumpToLatest">查看最新消息</button>

    <Teleport :to="actionTarget ?? 'body'" :disabled="!actionTarget">
      <AgentActionPreview
        v-if="pendingAction"
        :key="pendingAction.id"
        :action="pendingAction"
        @confirm="resolveAction($event, true)"
        @cancel="resolveAction($event, false)"
      />
    </Teleport>
  </div>
</template>

<script setup lang="ts">
import { ref, watch, nextTick, computed, onMounted } from 'vue'
import { storeToRefs } from 'pinia'
import { useRoute } from 'vue-router'
import { useAgentStore } from '../../stores/agent'
import {
  CORP_RECEPTION_ACTIONS,
  getCorpQuickActions,
  getCorpWelcomeDesc,
  getCorpWelcomeTitle,
  getMarketQuickActions,
  getMarketWelcomeDesc,
  isContactPagePath,
  type QuickAction,
} from '../../content/siteKnowledge'
import { useCorpMobileViewport } from '../../corp-butler/corpViewport'
import AgentMessageBubble from './AgentMessageBubble.vue'
import AgentActionPreview from './AgentActionPreview.vue'
import CorpWelcomeBoard from './CorpWelcomeBoard.vue'

const props = withDefaults(defineProps<{ corpMode?: boolean; reception?: boolean; actionTarget?: HTMLElement | null }>(), { corpMode: false })

const emit = defineEmits<{
  (e: 'quick', text: string): void
  (e: 'task', action: QuickAction): void
}>()

const agentStore = useAgentStore()
const { messages, pendingAction } = storeToRefs(agentStore)
const route = useRoute()

function resolveAction(id: string, confirmed: boolean) {
  if (pendingAction.value?.id === id) pendingAction.value.resolve(confirmed)
}

/** 仅工作台内嵌 market-about 落地页；官网独立 bundle 恒为 false */
const isMarketPublicLanding = computed(() => !props.corpMode && String(route.name || '') === 'about')

const corpPathname = computed(() => (typeof window !== 'undefined' ? window.location.pathname : '/'))

const isContactPage = computed(() => isContactPagePath(corpPathname.value))

const isMobileViewport = useCorpMobileViewport()

const isMobileContact = computed(() => props.corpMode && isContactPage.value && isMobileViewport.value)

const showCorpWelcome = computed(() => {
  if (!props.corpMode || isMarketPublicLanding.value) return false
  if (isMobileContact.value) return true
  return quickTips.value.length > 0 && !messages.value.length
})

const welcomeTitle = computed(() => {
  if (!props.corpMode || isMarketPublicLanding.value) return undefined
  if (isMobileContact.value) return 'Hi，我来帮您填需求问卷'
  return getCorpWelcomeTitle(corpPathname.value)
})

const emptyDesc = computed(() => {
  if (props.corpMode) {
    if (isMarketPublicLanding.value) return getMarketWelcomeDesc('market-about')
    if (isMobileContact.value) {
      return '您可以用 AI 一键填表：填写公司名称和行业/业务类型后，我会自动写好下方整份问卷。'
    }
    return getCorpWelcomeDesc(corpPathname.value)
  }
  return getMarketWelcomeDesc(String(route.name || ''))
})

const quickTips = computed(() => {
  if (props.corpMode) {
    if (isMarketPublicLanding.value) return getMarketQuickActions('market-about')
    if (isMobileContact.value) return []
    return getCorpQuickActions(corpPathname.value)
  }
  return getMarketQuickActions(String(route.name || ''))
})

function onQuickTip(tip: QuickAction) {
  if (tip.task) {
    emit('task', tip)
    return
  }
  emit('quick', tip.message || tip.label)
}

function onTask(action: QuickAction) {
  emit('task', action)
}

const scrollEl = ref<HTMLDivElement | null>(null)
const followingLatest = ref(true)

function onScroll() {
  const host = scrollEl.value
  if (host) followingLatest.value = host.scrollHeight - host.scrollTop - host.clientHeight <= 48
}

function pinToLatest() {
  const host = scrollEl.value
  if (!host || !followingLatest.value) return
  // A smooth scroll emits intermediate scroll events far from the new bottom.
  // Those events used to disable followingLatest during a growing streamed reply.
  host.scrollTo({ top: host.scrollHeight, behavior: 'instant' })
}

function jumpToLatest() {
  followingLatest.value = true
  // Wait for the sticky "latest" button to disappear before measuring.
  void nextTick(pinToLatest)
}

onMounted(jumpToLatest)

// Reading older turns must not force a jump to the bottom on every streamed token.
watch(
  () => [messages.value.length, messages.value.at(-1)?.content, messages.value.at(-1)?.isLoading, messages.value.at(-1)?.progressText, Boolean(pendingAction.value)] as const,
  ([length], previous) => {
    const previousLength = previous?.[0] ?? 0
    if (length > previousLength && messages.value.slice(previousLength).some(message => message.role === 'user')) {
      jumpToLatest()
      return
    }
    // The post-flush watcher runs after the rendered message has grown.
    pinToLatest()
  },
  { flush: 'post' },
)
</script>

<script lang="ts">
export default { name: 'AgentChatHistory' }
</script>

<style scoped>
.chat-history {
  flex: 1 1 0%;
  overflow-y: auto;
  padding: 12px;
  display: flex;
  flex-direction: column;
  gap: 0;
  min-height: 0;
  scroll-behavior: auto;
}

.chat-follow-latest { position: sticky; bottom: 10px; align-self: flex-end; z-index: 1; margin: 4px 0 0; padding: 8px 12px; min-height: 36px; border: 1px solid var(--xc-color-border, rgba(148,163,184,.3)); border-radius: 999px; background: var(--xc-color-surface, #202b3d); color: var(--xc-color-text, #fff); cursor: pointer; box-shadow: 0 2px 8px rgba(0,0,0,.08); }
.chat-follow-latest:focus-visible { outline: 2px solid currentColor; outline-offset: 2px; }
.reception-choices {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 6px;
  margin: 4px 0 10px;
}
.reception-choices button {
  min-height: 40px;
  padding: 6px 8px;
  border: 1px solid #d9e1eb;
  border-radius: 8px;
  background: #fff;
  color: #29435b;
  font: inherit;
  font-size: 13px;
  cursor: pointer;
}
.reception-choices button:hover { background: #f3f6fa; }
.reception-choices button:focus-visible { outline: 2px solid #3366a1; outline-offset: 1px; }
.chat-history--corp {
  flex: 1 1 auto;
  min-height: 120px;
}

.chat-empty {
  flex: 1;
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  justify-content: flex-start;
  gap: 6px;
  color: rgba(255, 255, 255, 0.55);
  font-size: 0.88rem;
  text-align: left;
  padding: 18px;
  border: 1px dashed rgba(255, 255, 255, 0.08);
  border-radius: 12px;
  background: rgba(255, 255, 255, 0.025);
}

.chat-empty-title {
  margin: 0;
  color: rgba(255, 255, 255, 0.82);
  font-weight: 750;
}

.chat-empty-desc {
  margin: 0 0 6px;
  color: rgba(255, 255, 255, 0.42);
  font-size: 0.78rem;
  line-height: 1.5;
}

.chat-empty-sub {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  justify-content: flex-start;
  margin: 0;
}

.quick-tip {
  padding: 4px 9px;
  border-radius: 7px;
  font-size: 0.78rem;
  background: rgba(255, 255, 255, 0.045);
  border: 1px solid rgba(255, 255, 255, 0.09);
  color: rgba(226, 232, 240, 0.82);
  cursor: pointer;
  transition: all 0.15s;
}

.quick-tip:hover {
  background: rgba(255, 255, 255, 0.08);
  color: #fff;
}
</style>
