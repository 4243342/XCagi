<template>
  <Teleport to="body">
    <div
      class="butler-float-root butler-float-root--corp"
      :class="{
        'butler-float-root--contact-page': isContactPage,
        'butler-float-root--speaking': introSpeaking,
      }"
    >
      <FloatingAgentBall v-if="!isAdvisorPage" v-show="!homeEndVisible" :is-speaking="introSpeaking" force-light corp-mode :reception="reception" />
      <div v-if="showWelcome && !isOpen && !homeEndVisible && !isAdvisorPage"
        class="corp-reception-welcome" :style="welcomeStyle" role="group" aria-label="小C迎宾">
        <button type="button" class="corp-reception-welcome__invite" @click="openWelcome">
          你好，我是小C。哪块重复表格最耗时间？点我聊聊。
        </button>
        <button type="button" class="corp-reception-welcome__close" aria-label="关闭迎宾提示" @click="dismissWelcome">×</button>
      </div>
      <Transition name="panel-pop">
        <FloatingAgentPanel
          v-if="isOpen && !isAdvisorPage"
          corp-mode
          :reception="reception"
          :read-aloud="readAloud"
          :handle-input="handleInput"
          :run-intake-task="runIntakeTask"
          @toggle-read-aloud="toggleReadAloud"
        />
      </Transition>

      <CorpContactIntakeModal v-if="showMobileContactIntake" />
      <!-- 中文字幕仅官网小C；软件工作台/桌面不挂 -->
      <TtsSubtitleOverlay />
    </div>
  </Teleport>
  <Teleport v-if="isAdvisorPage" to="#xc-career-advisor">
    <section v-show="activeRole === 'x' || !hasMarketToken" class="career-advisor-chat" v-bind="{ 'data-pane': advisorPane }" aria-label="咨询与客服工作台">
      <div class="career-advisor-pane-switch" role="group" aria-label="咨询工作台视图">
        <button type="button" :aria-pressed="advisorPane === 'chat'" @click="advisorPane = 'chat'">{{ publicRole === 'x' ? '在线咨询' : '客服咨询' }}</button>
        <button type="button" :aria-pressed="advisorPane === 'plan'" @click="advisorPane = 'plan'">{{ publicRole === 'x' ? '企业解决方案' : '我的工单' }}</button>
      </div>
      <div class="career-advisor-conversation">
        <header class="career-advisor-header">
          <span class="career-advisor-avatar" aria-hidden="true"><img v-if="!advisorAvatarFailed" :src="advisorAvatarUrl" alt="" @error="advisorAvatarFailed = true" /><template v-else>{{ publicRole.toUpperCase() }}</template></span>
          <div class="career-advisor-identity">
            <button type="button" class="career-role-switch" v-bind="roleSwitchMarker"
              :disabled="agentStore.isLoading" :aria-label="publicRole === 'x' ? '小X，切换小C客服' : '小C，切换小X咨询'"
              @click="selectRole(publicRole === 'x' ? 'c' : 'x')">{{ publicRole === 'x' ? '小X' : '小C' }} <svg width="12" height="12" viewBox="0 0 12 12" fill="none" aria-hidden="true" focusable="false"><path d="M3 4.5L6 7.5L9 4.5" stroke="currentColor" stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round" /></svg></button>
            <span>{{ publicRole === 'x' ? 'AI 企业解决方案架构师' : 'AI 客服 · 公开产品咨询' }}</span>
          </div>
          <button v-if="advisorMessages.length" type="button" class="career-advisor-text-action" :disabled="agentStore.isLoading" @click="clearAdvisor">{{ publicRole === 'x' ? '清空咨询和业务草稿' : '清空咨询' }}</button>
          <span class="career-advisor-status" role="status">{{ advisorStatus }}</span>
        </header>

        <div ref="advisorLog" class="career-advisor-messages" role="log" aria-label="咨询记录" aria-live="polite" aria-relevant="additions text">
          <p class="career-advisor-divider">咨询开始</p>
          <article class="career-advisor-message career-advisor-message--assistant">
            <span class="career-advisor-message-avatar" aria-hidden="true"><img v-if="!advisorAvatarFailed" :src="advisorAvatarUrl" alt="" @error="advisorAvatarFailed = true" /><template v-else>{{ publicRole.toUpperCase() }}</template></span>
            <div class="career-advisor-bubble">
              <strong>{{ publicRole === 'x' ? '小X' : '小C' }}</strong>
              <p v-if="publicRole === 'x'">你好，我是小X。无论你是从小C转来，还是刚开始了解 XCAGI，都可以告诉我你的行业和最想解决的一项工作。我会为你设计业务方案、匹配模块和 AI 员工、核算费用。技术选型和核验由我负责。</p>
              <p v-else>你好，我是小C。可以直接问产品、使用方法和售后政策。登录后可以查看自己的工单、订单并提交需要跟进的问题。</p>
              <div v-if="!advisorMessages.length" class="career-advisor-quick" aria-label="快捷咨询">
                <button v-for="prompt in advisorPrompts" :key="prompt" type="button" @click="chooseAdvisorPrompt(prompt)">{{ prompt }} <span aria-hidden="true">↗</span></button>
              </div>
            </div>
          </article>
          <article v-for="msg in advisorMessages" :key="msg.id"
            :class="['career-advisor-message', 'career-advisor-message--' + msg.role, { 'career-advisor-message--error': msg.isError }]">
            <span v-if="msg.role === 'assistant'" class="career-advisor-message-avatar" aria-hidden="true"><img v-if="!advisorAvatarFailed" :src="advisorAvatarUrl" alt="" @error="advisorAvatarFailed = true" /><template v-else>{{ publicRole.toUpperCase() }}</template></span>
            <div class="career-advisor-bubble">
              <strong>{{ msg.role === 'user' ? '你' : publicRole === 'x' ? '小X' : '小C' }} <time>{{ advisorTime(msg.timestamp) }}</time></strong>
              <div v-if="msg.isLoading && msg.progressText && msg.content" class="career-advisor-markdown career-advisor-streaming" aria-live="off" v-html="renderMarkdown(streamingMarkdownSource(msg.content))" />
              <p v-else-if="msg.isLoading" class="career-advisor-typing" role="status">{{ msg.progressText || '正在连接咨询服务…' }}<span aria-hidden="true"> •••</span></p>
              <div v-else-if="msg.role === 'assistant'" class="career-advisor-markdown" v-html="renderAdvisorMarkdown(msg.content, msg.manifestRequirements)" />
              <p v-else>{{ msg.content }}</p>
              <p v-if="msg.publicHistoryUnverified" class="career-advisor-note">旧版咨询记录，回复可能不完整。可重新咨询以获取完整答复。</p>
              <div v-if="publicRole === 'x' && msg.role === 'assistant' && !msg.isLoading && !msg.isError && !msg.publicHistoryUnverified && msg.content" class="career-advisor-message-actions" role="group" aria-label="咨询操作">
                <button v-if="configurationFor(msg)" type="button" class="career-advisor-text-action career-configuration-open"
                  @click="openSystemConfiguration(msg)">查看系统配置</button>
                <QuoteImage v-if="configurationFor(msg)" :content="msg.content" />
                <button type="button" class="career-advisor-text-action" @click="reviewAdvisorPlan(msg)">{{ msg.manifestRequirements ? '查看方案与报价' : '整理业务需求' }}</button>
              </div>
              <div v-if="msg.isError && msg.id === failedAdvisorTurn?.reply.id" class="career-advisor-recovery">
                <button type="button" class="career-advisor-text-action" :disabled="agentStore.isLoading" @click="retryAdvisorTurn">重新发送</button>
                <button type="button" class="career-advisor-text-action" :disabled="agentStore.isLoading" @click="editAdvisorQuestion">编辑问题</button>
              </div>
            </div>
          </article>
          <SolutionIntakeFollowup v-if="receiptId && hasMarketToken && publicRole === 'x'" :receipt-id="receiptId" />
        </div>

        <div class="career-advisor-composer">
          <form class="career-advisor-form" @submit.prevent="submitAdvisor">
            <label for="career-advisor-input" class="career-advisor-sr-only">输入你的咨询问题</label>
            <textarea id="career-advisor-input" ref="advisorInput" v-model="advisorDraft" maxlength="2000" rows="2"
              placeholder="输入你的问题，或聊聊现在的业务…" :disabled="agentStore.isLoading" @keydown="onAdvisorKeydown"></textarea>
            <div class="career-advisor-compose-actions">
              <button class="career-advisor-voice" type="button" :aria-pressed="advisorVoiceState !== 'idle'"
                :disabled="agentStore.isLoading || advisorVoiceState === 'stopping'" @click="toggleAdvisorVoice">
                <svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true"><rect x="9" y="3" width="6" height="12" rx="3"/><path d="M5 11v1a7 7 0 0 0 14 0v-1M12 19v3m-3 0h6"/></svg>
                {{ advisorVoiceState === 'idle' ? '语音输入' : advisorVoiceState === 'stopping' ? '正在转写' : advisorVoiceReady ? '结束语音' : '取消连接' }}
              </button>
              <span>{{ advisorDraft.length }}/2000</span>
              <button class="career-advisor-send" type="submit" :disabled="agentStore.isLoading || advisorVoiceState !== 'idle' || !advisorDraft.trim()">{{ agentStore.isLoading ? '回复中' : '发送' }} <span aria-hidden="true">↑</span></button>
            </div>
            <p v-if="advisorVoiceHint || advisorVoiceMessage" class="career-advisor-voice-status" role="status">{{ advisorVoiceMessage || advisorVoiceHint }}</p>
            <p v-if="advisorVoicePreview" class="career-advisor-voice-preview">{{ advisorVoicePreview }}</p>
          </form>
          <p class="career-advisor-note">语音可能由浏览器或语音服务处理，转写文字可编辑，确认后才发送。AI 咨询仅供参考，请勿发送密码、验证码或客户隐私。<a href="/privacy.html">隐私政策</a></p>
        </div>
      </div>

      <aside v-if="publicRole === 'x'" class="career-advisor-solution" aria-labelledby="advisor-solution-title">
        <header class="career-advisor-solution-heading">
          <h2 id="advisor-solution-title">企业解决方案</h2>
          <span role="status">{{ reviewingPlan ? '确认业务范围' : latestAdvisorReply?.manifestRequirements ? '方案建议已生成' : latestAdvisorReply ? '咨询建议' : '等待咨询' }}</span>
        </header>
        <form v-if="reviewingPlan" class="career-advisor-plan" @submit.prevent="transferAdvisorPlan">
          <div class="career-advisor-plan-heading">
            <h3 v-if="reviewingWorkflow">小X设计的方案</h3>
            <label v-else for="advisor-plan-summary">确认业务需求</label>
            <button type="button" class="career-advisor-text-action" @click="reviewingPlan = false">取消</button>
          </div>
          <div v-if="reviewingWorkflow" ref="planView" tabindex="-1">
            <AdvisorSolutionCards :content="reviewedPlanMessage?.content ?? ''" />
            <button v-if="configurationFor(reviewedPlanMessage)" type="button" class="career-advisor-text-action career-configuration-open"
              @click="reviewedPlanMessage && openSystemConfiguration(reviewedPlanMessage)">查看完整系统配置</button>
          </div>
          <textarea v-else id="advisor-plan-summary" ref="planInput" v-model="planSummary" :maxlength="MAX_PUBLIC_REPLY_LENGTH * 2" rows="7"></textarea>
          <p v-if="reviewingWorkflow" class="career-advisor-note">模块选型、定制判断、费用与技术核验由小X和修茈科技负责。您只需确认业务方向；正式报价及授权另行确认。</p>
          <button v-if="reviewingWorkflow" type="button" class="career-advisor-text-action" @click="returnToAdvisorChat">调整业务需求</button>
          <small v-if="!reviewingWorkflow">{{ planLength }} / {{ MAX_PUBLIC_REPLY_LENGTH }} 字 · 确认后带入原需求表，不会自动提交。</small>
          <small v-else>继续后保留小X生成的原始方案与业务需求，不会自动提交、收费或授权安装。</small>
          <button type="submit" class="career-advisor-send" :disabled="!planSummary.trim() || planLength > MAX_PUBLIC_REPLY_LENGTH">{{ reviewingWorkflow ? '继续获取正式报价' : '确认并填写' }}</button>
          <p v-if="handoffError" role="alert">{{ handoffError }}</p>
        </form>
        <div v-else class="career-advisor-solution-body">
          <template v-if="latestAdvisorReply">
            <h3>{{ latestAdvisorReply.manifestRequirements ? '小X设计的企业解决方案' : '最近咨询建议' }}</h3>
            <AdvisorSolutionCards v-if="latestAdvisorReply.manifestRequirements" :content="latestAdvisorReply.content" />
            <p v-else>尚未生成企业方案。请继续在对话中描述业务目标，或整理业务需求进入需求表。</p>
            <button v-if="configurationFor(latestAdvisorReply)" type="button" class="career-advisor-text-action career-configuration-open"
              @click="openSystemConfiguration(latestAdvisorReply)">查看完整系统配置</button>
            <button type="button" class="career-advisor-send" @click="reviewAdvisorPlan(latestAdvisorReply)">{{ latestAdvisorReply.manifestRequirements ? '查看方案与报价' : '整理业务需求' }}</button>
          </template>
          <p v-else>在对话中描述企业现状、希望解决的问题和目标。小X负责设计业务流程、配置模块和AI员工；您只需确认业务方向和最终报价。</p>
        </div>
        <footer class="career-advisor-solution-footer">
          <a href="#full-inquiry">查看同步的企业需求向导</a>
        </footer>
      </aside>
      <aside v-else class="career-advisor-solution" aria-labelledby="support-ticket-title">
        <header class="career-advisor-solution-heading">
          <h2 id="support-ticket-title">我的工单</h2>
          <span>登录后查看</span>
        </header>
        <div class="career-advisor-solution-body">
          <p>工单、订单和售后记录仅对所属账号开放。请登录原市场账号后继续，不需要重新注册。</p>
          <a :href="loginHref" class="career-advisor-send">登录并继续客服咨询</a>
        </div>
      </aside>
    </section>
    <dialog v-if="activeRole === 'x' && publicRole === 'x' && configurationMessage" ref="configurationDialog" class="career-configuration-dialog"
      aria-labelledby="career-configuration-title" @close="configurationMessage = null">
      <header class="career-configuration-header">
        <h2 id="career-configuration-title">企业系统配置方案</h2>
        <button type="button" aria-label="关闭系统配置" @click="closeSystemConfiguration">关闭</button>
      </header>
      <div class="career-configuration-body career-advisor-markdown">
        <div v-html="renderMarkdown(dialogConfiguration.summary)" />
        <details v-if="dialogConfiguration.details" class="advisor-plan-details">
          <summary>查看配置明细</summary>
          <div v-html="renderMarkdown(dialogConfiguration.details)" />
        </details>
      </div>
      <footer class="career-configuration-footer">
        <button type="button" class="career-advisor-text-action" @click="closeSystemConfiguration">继续咨询</button>
        <button type="button" class="career-advisor-send" @click="reviewConfigurationQuote">查看方案与报价</button>
      </footer>
    </dialog>
    <CustomerServiceWorkspace v-if="supportOpened && hasMarketToken" v-show="activeRole === 'c'" embedded :login-href="loginHref">
      <template #role-switch>
        <button type="button" class="career-role-switch" v-bind="roleSwitchMarker"
          :disabled="agentStore.isLoading" aria-label="小C，切换小X咨询" @click="selectRole('x')">小C <svg width="12" height="12" viewBox="0 0 12 12" fill="none" aria-hidden="true" focusable="false"><path d="M3 4.5L6 7.5L9 4.5" stroke="currentColor" stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round" /></svg></button>
      </template>
    </CustomerServiceWorkspace>
  </Teleport>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { renderMarkdown, streamingMarkdownSource } from '../utils/lightMarkdown'
import { configurationView } from './configurationView'
import { storeToRefs } from 'pinia'
import { useAgentStore } from '../stores/agent'
import { saveCorpBallPosition } from './corpBallPosition'
import { bindHomeReceptionDock } from './corpHomeReceptionDock'
import { advisorProfileFromContext, getBridge, type ContactIntakeState } from './contactIntakeBridge'
import { api } from '../api'
import { bindCorpReceptionSession, claimCorpReceptionGreeting, claimCorpReceptionPreview, completedPublicQuestions, MAX_PUBLIC_REPLY_LENGTH, takeCorpAdvisorDraft } from './corpReceptionSession'
import { initialConsultationRole, supportLoginHref, type ConsultationRole } from './consultationRole'
import { getAccessToken } from '../infrastructure/storage/tokenStore'
import { RECEPTION_OWNER_KEY } from '../infrastructure/storage/corpReceptionBoundary'
import type { AgentMessage } from '../types/agent'
import CustomerServiceWorkspace from './CustomerServiceWorkspace.vue'
import { assistantAvatarUrl } from './assistantAvatar'
import SolutionIntakeFollowup from '../components/SolutionIntakeFollowup.vue'
import QuoteImage from '../components/QuoteImage.vue'
import AdvisorSolutionCards from './AdvisorSolutionCards.vue'
import { isCorpMobileViewport } from './corpViewport'
import { useCorpAgentEngine } from '../composables/agent/useCorpAgentEngine'
import { useSpeechRecognition } from '../composables/useSpeechRecognition'
import { CORP_RECEPTION_GREETING } from '../content/siteKnowledge'
import type { QuickAction } from '../content/siteKnowledge'
import {
  prefersReducedMotion,
  speakCorpIntro,
  stopCorpIntroSpeech,
} from './corpPageIntro'
import FloatingAgentBall from '../components/floating-agent/FloatingAgentBall.vue'
import FloatingAgentPanel from '../components/floating-agent/FloatingAgentPanel.vue'
import CorpContactIntakeModal from '../components/floating-agent/CorpContactIntakeModal.vue'
import TtsSubtitleOverlay from '../components/TtsSubtitleOverlay.vue'

const props = defineProps<{ reception?: boolean }>()
const agentStore = useAgentStore()
const { isOpen, position } = storeToRefs(agentStore)
const introSpeaking = ref(false)
const homeEndVisible = ref(false)
let stopHomeDock: (() => void) | undefined
const isAdvisorPage = Boolean(document.getElementById('xc-career-advisor')) && /^\/solutions(?:\.html)?\/?$/i.test(location.pathname)
function marketTokenPresent() {
  try {
    const token = getAccessToken()
    return Boolean(token && token !== 'undefined' && token !== 'null')
  } catch { return false }
}
// Presence only chooses the existing authenticated API path; it grants no rights.
// Every original ticket/API operation still enforces the server's account scope.
const hasMarketToken = ref(isAdvisorPage && marketTokenPresent())
const activeRole = ref<ConsultationRole>(isAdvisorPage ? initialConsultationRole(location.search) : 'x')
const supportOpened = ref(activeRole.value === 'c' && hasMarketToken.value)
const publicRole = ref<ConsultationRole>(activeRole.value === 'c' && !hasMarketToken.value ? 'c' : 'x')
const loginHref = isAdvisorPage ? supportLoginHref(location.search) : ''
const publicHistories: Record<ConsultationRole, AgentMessage[] | null> = { x: null, c: null }
let liveAdvisorEpoch = 0
let stopPublicBinding = isAdvisorPage
  ? bindCorpReceptionSession(agentStore, publicRole.value === 'x' ? 'advisor' : 'reception')
  : undefined
const { handleInput: engineHandleInput, runIntakeTask: engineRunIntakeTask } = useCorpAgentEngine({
  publicSupport: () => isAdvisorPage && publicRole.value === 'c',
})
const advisorAvatarUrl = computed(() => assistantAvatarUrl(publicRole.value === 'x'))
const advisorAvatarFailed = ref(false)
const xDraft = ref(isAdvisorPage ? takeCorpAdvisorDraft() : '')
const cDraft = ref('')
const advisorDraft = computed({
  get: () => publicRole.value === 'x' ? xDraft.value : cDraft.value,
  set: (value: string) => { if (publicRole.value === 'x') xDraft.value = value; else cDraft.value = value },
})
const roleSwitchMarker = { 'data-consultation-role-switch': '' } as const
const xPane = ref<'chat' | 'plan'>('chat')
const cPane = ref<'chat' | 'plan'>('chat')
const advisorPane = computed({
  get: () => publicRole.value === 'x' ? xPane.value : cPane.value,
  set: (value: 'chat' | 'plan') => { if (publicRole.value === 'x') xPane.value = value; else cPane.value = value },
})
const advisorPrompts = computed(() => publicRole.value === 'x'
  ? ['我们重复工作很多，想提高效率', '了解本地部署和收费', '我想招聘 AI 员工', '帮我制定企业解决方案', '帮我按行业推荐模块和 AI 员工', '我想先体验再决定购买']
  : ['怎么下载和安装？', '怎么配置 AI 员工？', '模块如何使用？', '退款和售后流程是什么？'])

function selectRole(next: ConsultationRole) {
  if (!isAdvisorPage || next === activeRole.value || agentStore.isLoading) return
  cancelAdvisorVoice()
  advisorVoiceMessage.value = ''
  liveAdvisorEpoch += 1
  const nextPublicRole = next === 'c' && !hasMarketToken.value ? 'c' : 'x'
  closeSystemConfiguration()
  if (nextPublicRole !== publicRole.value) {
    publicHistories[publicRole.value] = agentStore.messages.slice()
    stopPublicBinding?.()
    agentStore.messages = []
    publicRole.value = nextPublicRole
    stopPublicBinding = bindCorpReceptionSession(agentStore, nextPublicRole === 'x' ? 'advisor' : 'reception')
    const cached = publicHistories[nextPublicRole]
    if (cached) agentStore.messages = cached
    advisorAvatarFailed.value = false
    editingFailureId.value = ''
  }
  if (next === 'c' && hasMarketToken.value) supportOpened.value = true
  activeRole.value = next
  const url = new URL(location.href)
  if (next === 'c') url.searchParams.set('role', 'c')
  else url.searchParams.delete('role')
  history.replaceState(history.state, '', url.pathname + url.search + url.hash)
}

const receiptId = ref(0)
function onSolutionReceived(event: Event) {
  const id = (event as CustomEvent<unknown>).detail
  if (typeof id === 'number' && Number.isSafeInteger(id) && id > 0) receiptId.value = id
}
function invalidateSupportOwner() {
  receiptId.value = 0
  if (!isAdvisorPage) return
  cancelAdvisorVoice()
  advisorVoiceMessage.value = ''
  liveAdvisorEpoch += 1
  // Never keep authenticated work orders mounted across identity replacement.
  supportOpened.value = false
  hasMarketToken.value = false
  closeSystemConfiguration()
  publicHistories.x = null
  publicHistories.c = null
  xDraft.value = ''
  cDraft.value = ''
  planSummary.value = ''
  reviewedPlanMessage.value = null
  reviewingWorkflow.value = false
  reviewingPlan.value = false
}
function supportOwnerStorageChanged(event: StorageEvent) {
  if (event.key === RECEPTION_OWNER_KEY || event.key === null) invalidateSupportOwner()
}
const advisorInput = ref<HTMLTextAreaElement | null>(null)
const advisorAsr = useSpeechRecognition()
const advisorVoiceState = ref<'idle' | 'listening' | 'stopping'>('idle')
const advisorVoiceMessage = ref('')
const advisorVoicePreview = ref('')
const advisorVoiceReady = computed(() => advisorAsr.sessionReady.value)
const advisorVoiceHint = computed(() => advisorVoiceState.value === 'idle' ? ''
  : advisorVoiceState.value === 'stopping' ? '正在完成转写…'
    : advisorAsr.loadingHint.value || (advisorVoiceReady.value ? '正在聆听，请说出你的业务需求。' : '正在准备语音识别…'))
let advisorVoiceEpoch = 0

function cancelAdvisorVoice() {
  if (advisorVoiceState.value === 'idle') return
  advisorVoiceEpoch += 1
  advisorAsr.abort()
  advisorVoiceState.value = 'idle'
  advisorVoicePreview.value = ''
  advisorVoiceMessage.value = ''
}

function finishAdvisorVoice(epoch: number, text: string) {
  if (epoch !== advisorVoiceEpoch || advisorVoiceState.value === 'idle') return
  cancelAdvisorVoice()
  const recognized = text.trim()
  if (!recognized) {
    advisorVoiceMessage.value = '未识别到文字，请重试或直接输入。'
    return
  }
  const current = advisorDraft.value
  const separator = current && !/\s$/.test(current) ? ' ' : ''
  const available = Math.max(0, 2000 - current.length - separator.length)
  const addition = recognized.slice(0, available).replace(/[\uD800-\uDBFF]$/, '')
  if (addition) advisorDraft.value = current + separator + addition
  advisorVoiceMessage.value = addition.length < recognized.length
    ? '已达到输入长度上限，请编辑文字后继续。'
    : '已转成文字，可编辑后发送。'
  void nextTick(() => advisorInput.value?.focus())
}

async function toggleAdvisorVoice() {
  if (!isAdvisorPage || agentStore.isLoading || advisorVoiceState.value === 'stopping') return
  if (advisorVoiceState.value === 'listening') {
    if (!advisorVoiceReady.value) {
      cancelAdvisorVoice()
      return
    }
    const epoch = advisorVoiceEpoch
    advisorVoiceState.value = 'stopping'
    try {
      finishAdvisorVoice(epoch, await advisorAsr.stopListening())
    } catch {
      if (epoch !== advisorVoiceEpoch) return
      cancelAdvisorVoice()
      advisorVoiceMessage.value = '语音转写失败，请重试或直接输入。'
    }
    return
  }
  if (advisorDraft.value.length >= 2000) {
    advisorVoiceMessage.value = '已达到输入长度上限，请编辑后继续。'
    return
  }
  const epoch = ++advisorVoiceEpoch
  advisorVoiceState.value = 'listening'
  advisorVoiceMessage.value = ''
  advisorVoicePreview.value = ''
  try {
    await advisorAsr.startListening(result => {
      if (epoch !== advisorVoiceEpoch || advisorVoiceState.value === 'idle') return
      advisorVoicePreview.value = result.text
      // One utterance per activation; only populate the draft, never send it.
      if (result.isFinal && advisorVoiceState.value === 'listening') finishAdvisorVoice(epoch, result.text)
    }, message => {
      if (epoch !== advisorVoiceEpoch) return
      cancelAdvisorVoice()
      advisorVoiceMessage.value = message || '语音识别不可用，请检查麦克风权限或直接输入。'
    }, undefined, { skipAuthenticatedBackend: !marketTokenPresent() })
  } catch {
    if (epoch !== advisorVoiceEpoch) return
    cancelAdvisorVoice()
    advisorVoiceMessage.value = '无法启动语音识别，请检查麦克风权限或直接输入。'
  }
}

watch(advisorPane, pane => { if (pane !== 'chat') cancelAdvisorVoice() })
watch(() => agentStore.isLoading, loading => { if (loading) cancelAdvisorVoice() })
function onAdvisorHashChange() {
  if (['#human-consultation', '#quick-inquiry', '#full-inquiry', '#contact-channels', '#enterprise-intake'].includes(location.hash)) {
    cancelAdvisorVoice()
  }
}
const advisorLog = ref<HTMLElement | null>(null)
const advisorMessages = computed(() => agentStore.messages.filter(m => m.role === 'user' || m.role === 'assistant'))
const latestAdvisorReply = computed(() => [...advisorMessages.value].reverse().find(m =>
  m.role === 'assistant' && !m.isLoading && !m.isError && !m.publicHistoryUnverified && m.content.trim()
))
const advisorStatus = computed(() => agentStore.isLoading ? '正在回复' : agentStore.mode === 'error' ? '可重试' : '文字咨询')

// Only the structured proposal reply has a terminal appendix. Ordinary Markdown
// (including the same heading in an ordinary answer) is displayed as received.
const configurationMessage = ref<AgentMessage | null>(null)
const configurationDialog = ref<HTMLDialogElement | null>(null)
const CONFIGURATION_MARKER = '\n## 系统配置清单\n'
const DETAILS_MARKER = '\n## 实施明细\n'

function configurationFor(message: AgentMessage | null | undefined): string {
  if (!message?.manifestRequirements || message.role !== 'assistant' || message.isError
      || message.isLoading || message.publicHistoryUnverified) return ''
  const start = message.content.indexOf(CONFIGURATION_MARKER)
  const end = message.content.indexOf(DETAILS_MARKER, start + CONFIGURATION_MARKER.length)
  return start >= 0 && end > start ? message.content.slice(start + CONFIGURATION_MARKER.length, end).trim() : ''
}

const dialogConfiguration = computed(() => configurationView(configurationFor(configurationMessage.value)))

async function openSystemConfiguration(message: AgentMessage) {
  if (publicRole.value !== 'x' || !configurationFor(message)) return
  configurationMessage.value = message
  await nextTick()
  const dialog = configurationDialog.value
  if (!dialog || dialog.open) return
  if (typeof dialog.showModal === 'function') {
    try { dialog.showModal(); if (dialog.open) return } catch { /* fall back for embedded browsers */ }
  }
  dialog.setAttribute('open', '')
  dialog.querySelector<HTMLElement>('button')?.focus()
}

function closeSystemConfiguration() {
  const dialog = configurationDialog.value
  if (dialog?.open && typeof dialog.close === 'function') dialog.close()
  configurationMessage.value = null
}

function reviewConfigurationQuote() {
  const message = configurationMessage.value
  closeSystemConfiguration()
  if (message) void reviewAdvisorPlan(message)
}

function renderAdvisorMarkdown(content: string, manifestRequirements?: string): string {
  const marker = DETAILS_MARKER
  const start = manifestRequirements ? content.indexOf(marker) : -1
  if (start < 0) return renderMarkdown(content)
  const configStart = content.indexOf(CONFIGURATION_MARKER)
  const summary = content.slice(0, configStart >= 0 && configStart < start ? configStart : start)
  const detail = content.slice(start + marker.length)
  if (!summary.trim() || !detail.trim()) return renderMarkdown(content)
  return renderMarkdown(summary)
    + '<details class="advisor-plan-details"><summary>实施明细</summary>'
    + renderMarkdown(detail) + '</details>'
}

function advisorTime(timestamp: number) {
  return new Date(timestamp).toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false })
}

function scrollAdvisorLog() {
  const log = advisorLog.value
  if (log) log.scrollTop = log.scrollHeight
}

async function chooseAdvisorPrompt(prompt: string) {
  if (agentStore.isLoading) return
  cancelAdvisorVoice()
  advisorVoiceMessage.value = ''
  advisorDraft.value = prompt
  await nextTick()
  advisorInput.value?.focus()
}

function callbackMessageField() {
  return document.querySelector<HTMLTextAreaElement>('#quick-contact-form textarea[name="message"]')
}

function markCallbackEdited() {
  const field = callbackMessageField()
  if (field) field.dataset.callbackDraftHandled = 'true'
}

function prepareCallback() {
  cancelAdvisorVoice()
  const field = callbackMessageField()
  if (!field || field.dataset.callbackDraftHandled === 'true') return
  if (field.value) {
    markCallbackEdited()
    return
  }
  const lastQuestion = [...advisorMessages.value].reverse().find(message => message.role === 'user')
  if (!lastQuestion?.content) return
  field.value = lastQuestion.content
  // Respect deliberate clearing and manual edits when the visitor switches tabs.
  markCallbackEdited()
}

const failedAdvisorTurn = computed(() => {
  const messages = agentStore.messages
  const question = messages.at(-2)
  const reply = messages.at(-1)
  return question?.role === 'user' && reply?.role === 'assistant' && reply.isError ? { question, reply } : null
})
const editingFailureId = ref('')

function editAdvisorQuestion() {
  const failed = failedAdvisorTurn.value
  if (!failed) return
  editingFailureId.value = failed.reply.id
  void chooseAdvisorPrompt(failed.question.content)
}

function retryAdvisorTurn() {
  const failed = failedAdvisorTurn.value
  if (!failed || agentStore.isLoading) return
  if (advisorDraft.value.trim() === failed.question.content) advisorDraft.value = ''
  void sendAdvisorQuestion(failed.question.content, failed.reply.id)
}

function onAdvisorKeydown(event: KeyboardEvent) {
  if (event.key !== 'Enter' || event.shiftKey || event.isComposing || event.keyCode === 229) return
  event.preventDefault()
  void submitAdvisor()
}

watch(
  () => {
    const last = advisorMessages.value[advisorMessages.value.length - 1]
    return [advisorMessages.value.length, last?.content, last?.progressText, last?.isLoading]
  },
  async () => {
    if (!isAdvisorPage) return
    const log = advisorLog.value
    const nearBottom = !log || log.scrollHeight - log.scrollTop - log.clientHeight < 120
    await nextTick()
    if (nearBottom) scrollAdvisorLog()
  },
)
const reviewingPlan = ref(false)
const planSummary = ref('')
const reviewedPlanMessage = ref<AgentMessage | null>(null)
const reviewingWorkflow = ref(false)
let advisorDraftRequest: { context: string; epoch: number; promise: Promise<Partial<ContactIntakeState>> } | undefined
const planLength = computed(() => Array.from(planSummary.value.trim()).length)
const planInput = ref<HTMLTextAreaElement | null>(null)
const planView = ref<HTMLElement | null>(null)
const handoffError = ref('')

function currentAdvisorFacts(): string {
  const turns = completedPublicQuestions(agentStore.messages)
  // Missing older turns may include a withdrawal. Keep the saved answers until
  // the customer supplies a complete context or edits the questionnaire.
  if (turns.some(turn => turn.question.publicHistoryIncomplete)) return ''
  return turns.map(turn => turn.question.content.trim()).filter(Boolean).join('\n\n')
}

function loadAdvisorDraft(context: string): Promise<Partial<ContactIntakeState>> {
  const epoch = liveAdvisorEpoch
  if (advisorDraftRequest?.context === context && advisorDraftRequest.epoch === epoch) return advisorDraftRequest.promise
  if (Array.from(context).length > MAX_PUBLIC_REPLY_LENGTH) return Promise.reject(new Error('咨询内容超出预填容量'))
  // Chat and confirmation share the same extraction, including an in-flight
  // response. Opening the questionnaire must not restart a model request.
  const promise = api.agentCorpIntakeFill({
    message: '从客户已提供的信息整理业务问卷', advisor_context: context,
  }, AbortSignal.timeout(12_000)).then(value => {
    const res = value as { success?: boolean; draft?: Partial<ContactIntakeState> }
    if (epoch !== liveAdvisorEpoch || activeRole.value !== 'x' || publicRole.value !== 'x'
        || res.success !== true || !res.draft || typeof res.draft !== 'object' || Array.isArray(res.draft)) {
      throw new Error('预填未完成或咨询已变化')
    }
    return res.draft
  }).catch(error => {
    if (advisorDraftRequest?.promise === promise) advisorDraftRequest = undefined
    throw error
  })
  advisorDraftRequest = { context, epoch, promise }
  return promise
}

function clearAdvisor() {
  cancelAdvisorVoice()
  advisorVoiceMessage.value = ''
  receiptId.value = 0
  liveAdvisorEpoch += 1
  closeSystemConfiguration()
  agentStore.clearMessages()
  editingFailureId.value = ''
  advisorDraft.value = ''
  if (publicRole.value === 'x') {
    reviewingPlan.value = false
    planSummary.value = ''
    reviewedPlanMessage.value = null
    reviewingWorkflow.value = false
    handoffError.value = ''
  }
}

async function reviewAdvisorPlan(message: AgentMessage) {
  reviewingWorkflow.value = Boolean(message.manifestRequirements)
  planSummary.value = message.manifestRequirements || message.content
  reviewedPlanMessage.value = reviewingWorkflow.value ? { ...message } : null
  reviewingPlan.value = true
  advisorPane.value = 'plan'
  handoffError.value = planLength.value > MAX_PUBLIC_REPLY_LENGTH
    ? (reviewingWorkflow.value ? '完整方案已保留，超过需求表容量。请回到对话让小X分阶段设计。' : `完整需求已保留。需求表最多接收 ${MAX_PUBLIC_REPLY_LENGTH} 字，请编辑后确认。`)
    : ''
  await nextTick()
  if (reviewingWorkflow.value) planView.value?.focus()
  else planInput.value?.focus()
}

async function returnToAdvisorChat() {
  reviewingPlan.value = false
  advisorPane.value = 'chat'
  await nextTick()
  advisorInput.value?.focus()
}

function transferAdvisorPlan() {
  const summary = planSummary.value.trim()
  if (!summary || planLength.value > MAX_PUBLIC_REPLY_LENGTH) {
    handoffError.value = reviewingWorkflow.value
      ? '方案无法完整带入需求表，请回到对话让小X分阶段设计。'
      : `请将业务需求调整为 1–${MAX_PUBLIC_REPLY_LENGTH} 字；完整咨询仍保留在对话中。`
    return
  }
  const form = getBridge()
  if (!form?.applyAdvisorSummary) {
    handoffError.value = '需求表正在加载，请稍后重试。'
    return
  }
  const applied = reviewingWorkflow.value
    ? form.applyAdvisorSummary(summary, 'workflow')
    : form.applyAdvisorSummary(summary)
  if (!applied) {
    handoffError.value = '当前需求表已有内容或暂不可用。请保留已有业务说明，返回咨询后再提交；无需修改技术方案。'
    return
  }
  handoffError.value = ''
  reviewingPlan.value = false
  // The selected plan stays intact, while the questionnaire uses the customer's
  // latest facts. Reviewing an older reply must not restore a retracted task.
  const context = currentAdvisorFacts()
  if (context && form.prefillAdvisorDraft) {
    void form.prefillAdvisorDraft(() => loadAdvisorDraft(context), advisorProfileFromContext(context))
  }
}

async function submitAdvisor() {
  const message = advisorDraft.value.trim()
  if (!message || agentStore.isLoading || advisorVoiceState.value !== 'idle') return
  advisorVoiceMessage.value = ''
  advisorDraft.value = ''
  await sendAdvisorQuestion(message, editingFailureId.value)
}

async function sendAdvisorQuestion(message: string, replacedFailureId: string) {
  const epoch = ++liveAdvisorEpoch
  const failed = failedAdvisorTurn.value
  const retry = failed && (failed.reply.id === replacedFailureId || failed.question.content === message)
  if (failed && retry) {
    if (failed.question.content !== message) agentStore.updateMessage(failed.question.id, { content: message })
    agentStore.updateMessage(failed.reply.id, { content: '…', isLoading: true, isError: false })
  }
  editingFailureId.value = ''
  const request = engineHandleInput(message, retry ? { skipUserInsert: true } : undefined)
  const pendingId = agentStore.messages.at(-1)?.id
  await nextTick()
  scrollAdvisorLog()
  await request
  const reply = agentStore.messages.at(-1)
  if (isAdvisorPage && activeRole.value === 'x' && publicRole.value === 'x' && epoch === liveAdvisorEpoch
      && reply?.id === pendingId && reply?.role === 'assistant' && !reply.isLoading && !reply.isError) {
    const form = getBridge()
    const context = currentAdvisorFacts()
    if (context && Array.from(context).length <= MAX_PUBLIC_REPLY_LENGTH && form?.prefillLiveAdvisorDraft) {
      // Do not await extraction in the conversation path or navigate away from chat.
      void form.prefillLiveAdvisorDraft(() => loadAdvisorDraft(context), advisorProfileFromContext(context))
    }
  }
  if (activeRole.value === 'x' && publicRole.value === 'x' && reply && reply.id === pendingId && configurationFor(reply)) {
    await openSystemConfiguration(reply)
  }
}
// A quiet preview is separate from the chat greeting and never sends a message.
const showWelcome = ref(false)
let welcomeTimer: ReturnType<typeof setTimeout> | undefined
let welcomeHideTimer: ReturnType<typeof setTimeout> | undefined
let welcomeShownInMount = false
const welcomeStyle = computed(() => {
  const p = position.value ?? { x: 8, y: 120 }
  return {
    left: `clamp(8px, ${p.x - 176}px, calc(100vw - 258px))`,
    ...(p.y >= 120
      ? { bottom: `calc(100vh - ${p.y}px + 8px)` }
      : { top: `${p.y + 94}px` }),
  }
})
function dismissWelcome() {
  clearTimeout(welcomeTimer)
  clearTimeout(welcomeHideTimer)
  welcomeTimer = undefined
  welcomeHideTimer = undefined
  showWelcome.value = false
}
function welcomeEligible() {
  return props.reception && !isAdvisorPage && !isOpen.value && !homeEndVisible.value
    && !welcomeShownInMount && !agentStore.messages.length && agentStore.canOpenPanel
    && document.visibilityState !== 'hidden'
}
function scheduleWelcome() {
  if (!welcomeEligible() || welcomeTimer !== undefined) return
  welcomeTimer = setTimeout(() => {
    welcomeTimer = undefined
    if (!welcomeEligible() || !claimCorpReceptionPreview()) return
    welcomeShownInMount = true
    showWelcome.value = true
    welcomeHideTimer = setTimeout(dismissWelcome, 12000)
  }, 3000)
}
function onWelcomeVisibility() {
  if (document.visibilityState === 'hidden') {
    cancelAdvisorVoice()
    dismissWelcome()
  } else scheduleWelcome()
}
function openWelcome() {
  dismissWelcome()
  if (agentStore.canOpenPanel) agentStore.openPanel()
}
watch(homeEndVisible, visible => {
  if (visible) dismissWelcome()
  else scheduleWelcome()
})

// The full text greeting is inserted only when visitors engage.
let greeted = false
const readAloud = ref(false)
let speechSequence = 0

watch(isOpen, (open) => {
  if (!props.reception || isAdvisorPage) return
  if (!open) {
    stopSpeech()
    return
  }
  dismissWelcome()
  if (greeted) return
  greeted = true
  if (!claimCorpReceptionGreeting() || agentStore.messages.length) return
  agentStore.addMessage({
    id: 'corp-msg-reception-greeting', role: 'assistant', content: CORP_RECEPTION_GREETING, timestamp: Date.now(),
  })
}, { immediate: true, flush: 'sync' })

function stopSpeech() {
  speechSequence += 1
  stopCorpIntroSpeech()
  introSpeaking.value = false
  if (agentStore.mode === 'speaking') agentStore.setMode('idle')
}

function toggleReadAloud() {
  readAloud.value = !readAloud.value
  if (!readAloud.value) stopSpeech()
}

function clipForSpeech(text: string, max = 480): string {
  const t = String(text || '')
    .replace(/\s+/g, ' ')
    .trim()
  if (t.length <= max) return t
  return `${t.slice(0, Math.max(0, max - 1))}…`
}

async function speakAssistantReply(): Promise<void> {
  if (typeof window === 'undefined') return
  if (!readAloud.value || !agentStore.isOpen || prefersReducedMotion()) return
  const last = agentStore.messages[agentStore.messages.length - 1]
  if (!last || last.role !== 'assistant' || last.isLoading) return
  const text = clipForSpeech(last.content || '')
  if (!text || text === '…') return

  stopCorpIntroSpeech()
  const seq = ++speechSequence
  introSpeaking.value = true
  agentStore.setMode('speaking')
  try {
    await speakCorpIntro(text)
  } finally {
    if (seq === speechSequence) {
      introSpeaking.value = false
      if (agentStore.mode === 'speaking') agentStore.setMode('idle')
    }
  }
}

async function handleInput(
  text: string,
  opts?: { skipUserInsert?: boolean; withScreenshot?: boolean; imageDataUrl?: string | null },
): Promise<void> {
  stopSpeech()
  await engineHandleInput(text, opts)
  await speakAssistantReply()
}

async function runIntakeTask(action: QuickAction): Promise<void> {
  stopSpeech()
  await engineRunIntakeTask(action)
  await speakAssistantReply()
}

/** 联系页右侧是问卷主栏，管家改锚定左下角避免遮挡选项 */
const isContactPage = computed(() => {
  if (typeof window === 'undefined') return false
  const p = window.location.pathname
  return /\/contact(?:\.html)?\/?$/i.test(p)
})

const isMobileViewport = ref(isCorpMobileViewport())

const showMobileContactIntake = computed(() => isContactPage.value && isMobileViewport.value)

function onMobileMqChange() {
  isMobileViewport.value = isCorpMobileViewport()
}

function onViewportResize() {
  const p = saveCorpBallPosition(position.value.x, position.value.y)
  agentStore.savePosition(p.x, p.y)
}

function onIntakeAssist(ev: Event) {
  const detail = (ev as CustomEvent<{ message?: string; prompt?: string; filled?: boolean }>).detail || {}
  if (detail.filled) {
    agentStore.openPanel()
    return
  }
  const action: QuickAction = {
    label: 'AI 一键填单',
    task: 'intake_fill',
    message: detail.message || '请根据公司与系统类型预填需求问卷',
  }
  if (detail.prompt?.trim()) {
    action.payload = { prompt: detail.prompt.trim() }
  }
  agentStore.openPanel()
  void runIntakeTask(action)
}

onMounted(() => {
  document.addEventListener('visibilitychange', onWelcomeVisibility)
  scheduleWelcome()
  stopHomeDock = bindHomeReceptionDock(visible => { homeEndVisible.value = visible }, () => agentStore.openPanel())
  if (isAdvisorPage) {
    document.getElementById('consultation-tab-human')?.addEventListener('click', prepareCallback)
    callbackMessageField()?.addEventListener('input', markCallbackEdited)
    window.addEventListener('xc-solution-received', onSolutionReceived)
    window.addEventListener(RECEPTION_OWNER_KEY, invalidateSupportOwner)
    window.addEventListener('storage', supportOwnerStorageChanged)
    window.addEventListener('pagehide', cancelAdvisorVoice)
    window.addEventListener('hashchange', onAdvisorHashChange)
  }
  window.addEventListener('resize', onViewportResize)
  window.addEventListener('xc-corp-intake-assist', onIntakeAssist)
  const mq = window.matchMedia('(max-width: 960px)')
  mq.addEventListener('change', onMobileMqChange)
})

onBeforeUnmount(() => {
  dismissWelcome()
  document.removeEventListener('visibilitychange', onWelcomeVisibility)
  liveAdvisorEpoch += 1
  advisorDraftRequest = undefined
  stopHomeDock?.()
  stopPublicBinding?.()
  window.removeEventListener('xc-solution-received', onSolutionReceived)
  window.removeEventListener(RECEPTION_OWNER_KEY, invalidateSupportOwner)
  window.removeEventListener('storage', supportOwnerStorageChanged)
  window.removeEventListener('pagehide', cancelAdvisorVoice)
  window.removeEventListener('hashchange', onAdvisorHashChange)
  cancelAdvisorVoice()
  document.getElementById('consultation-tab-human')?.removeEventListener('click', prepareCallback)
  callbackMessageField()?.removeEventListener('input', markCallbackEdited)
  window.removeEventListener('resize', onViewportResize)
  window.removeEventListener('xc-corp-intake-assist', onIntakeAssist)
  window.matchMedia('(max-width: 960px)').removeEventListener('change', onMobileMqChange)
  stopSpeech()
})
</script>

<style>
/* Quiet, dismissible website reception; no overlay or automatic panel opening. */
.corp-reception-welcome { position: fixed; z-index: 20004; box-sizing: border-box; width: min(250px, calc(100vw - 16px)); display: flex; align-items: flex-start; gap: 6px; padding: 10px; border: 1px solid #dce3ee; border-radius: 14px; color: #25334a; background: #fff; box-shadow: 0 4px 20px rgba(25, 40, 66, .14); pointer-events: auto; }
.corp-reception-welcome__invite { flex: 1; min-width: 0; padding: 0; border: 0; background: transparent; color: inherit; font: inherit; font-size: 13px; line-height: 1.5; text-align: left; cursor: pointer; overflow-wrap: anywhere; }
.corp-reception-welcome__close { flex: none; padding: 0 4px; border: 0; background: transparent; color: #526176; font: inherit; cursor: pointer; }
.corp-reception-welcome button:focus-visible { outline: 2px solid #354a78; outline-offset: 2px; border-radius: 4px; }
/* 官网在线咨询：复用同一 agent store、公开引擎和确认式方案交接。 */
.career-advisor-chat { display: grid; grid-template-columns: minmax(0, 65fr) minmax(0, 35fr); gap: 0; text-align: left; border: 1px solid #dfe3e8; border-radius: 12px; overflow: hidden; background: #fff; color: #273344; }
.career-advisor-pane-switch { display: none; }
.career-advisor-solution { min-width: 0; max-height: clamp(480px, 65dvh, 600px); display: flex; flex-direction: column; border-left: 1px solid #e7e9ed; background: #fff; }
.career-advisor-solution-heading { padding: 20px; border-bottom: 1px solid #e7e9ed; }
.career-advisor-solution-heading h2 { margin: 0 0 5px; font-size: 18px; color: #172b43; }
.career-advisor-solution-heading span { font-size: 12px; color: #526176; }
.career-advisor-solution-body, .career-advisor-plan { flex: 1; min-height: 0; overflow-y: auto; padding: 20px; overflow-wrap: anywhere; }
.career-advisor-solution-body h3 { margin: 0 0 10px; font-size: 14px; }
.career-advisor-solution-body p { margin: 0 0 16px; font-size: 14px; line-height: 1.7; color: #45566c; }
.career-advisor-suggestion { white-space: pre-wrap; }
.career-advisor-solution-footer { border-top: 1px solid #e7e9ed; padding: 14px 20px; font-size: 13px; }
.career-advisor-solution-footer a { color: #24558b; }
.career-advisor-conversation { min-width: 0; height: clamp(480px, 65dvh, 600px); display: grid; grid-template-rows: auto minmax(0, 1fr) auto; }
.career-advisor-header { display: flex; align-items: center; gap: 13px; padding: 17px 24px; border-bottom: 1px solid #e7e9ed; background: #fff; }
.career-advisor-avatar, .career-advisor-message-avatar { flex-shrink: 0; display: grid; place-items: center; font-weight: 700; color: #fff; background: #263e56; border-radius: 14px; overflow: hidden; }
.career-advisor-avatar img, .career-advisor-message-avatar img { display: block; width: 100%; height: 100%; object-fit: cover; }
.career-advisor-avatar { width: 40px; height: 40px; font-size: 21px; }
.career-advisor-identity { display: grid; gap: 3px; min-width: 0; }
.career-advisor-identity strong { font-size: 17px; }
.career-role-switch { border: 0; background: transparent; padding: 0; cursor: pointer; color: inherit; font: inherit; font-weight: 700; font-size: 17px; text-align: left; }
.career-role-switch svg { vertical-align: middle; }
.career-role-switch:disabled { cursor: wait; opacity: .65; }
.career-role-switch:focus-visible { outline: 2px solid #4d7194; outline-offset: 3px; }
.career-advisor-solution-body > a.career-advisor-send { display: inline-block; text-decoration: none; }
.career-advisor-identity span { color: #667181; font-size: 12px; }
.career-advisor-status { margin-left: auto; flex-shrink: 0; font-size: 12px; color: #526176; }
.career-advisor-messages { min-height: 0; overflow-y: auto; overscroll-behavior: contain; padding: 20px 26px; display: flex; flex-direction: column; gap: 20px; background: #f6f8fa; }
.career-advisor-divider { margin: 0 auto; font-size: 12px; color: #59697a; }
.career-advisor-message { display: flex; align-items: flex-start; gap: 10px; max-width: 90%; min-width: 0; align-self: flex-start; }
.career-advisor-message--user { align-self: flex-end; }
.career-advisor-message-avatar { width: 30px; height: 30px; border-radius: 10px; font-size: 14px; }
.career-advisor-bubble { min-width: 0; padding: 13px 16px; border: 1px solid #e4e7eb; border-radius: 4px 16px 16px 16px; background: #fff; overflow-wrap: anywhere; }
.career-advisor-message--user .career-advisor-bubble { border-color: #263e56; border-radius: 16px 4px 16px 16px; background: #263e56; color: #fff; }
.career-advisor-message--user .career-advisor-bubble strong, .career-advisor-message--user .career-advisor-bubble time { color: #e2edf7; }
.career-advisor-message--error .career-advisor-bubble { border-color: #d9b9a7; }
.career-advisor-bubble > strong { display: flex; align-items: center; gap: 12px; font-size: 12px; color: #536274; }
.career-advisor-bubble time { font-size: 11px; font-weight: 400; color: #7b8795; }
.career-advisor-bubble p { white-space: pre-wrap; margin: 7px 0 0; line-height: 1.75; font-size: 14px; }
.career-advisor-markdown { font-size: 14px; line-height: 1.7; overflow-wrap: anywhere; overflow-x: auto; margin: 7px 0 12px; white-space: normal; }
.career-advisor-markdown strong { display: inline; font-size: inherit; color: inherit; }
.career-advisor-markdown p { white-space: normal; margin: 0 0 8px; }
.career-advisor-markdown ul, .career-advisor-markdown ol { padding-left: 22px; margin: 8px 0; }
.career-advisor-markdown a { color: #24558b; text-decoration: underline; }
.career-advisor-markdown table { width: 100%; border-collapse: collapse; }
.career-advisor-markdown th, .career-advisor-markdown td { border: 1px solid #dfe3e8; padding: 6px; text-align: left; }
.career-advisor-markdown img { max-width: 100%; height: auto; }
.career-configuration-open { display: block; margin: 8px 0; font-weight: 650; }
.career-configuration-dialog { box-sizing: border-box; width: min(640px, calc(100% - 24px)); max-height: 85dvh; padding: 0; border: 1px solid #dfe3e8; border-radius: 12px; color: #24334a; background: #fff; }
.career-configuration-dialog[open] { display: flex; flex-direction: column; position: fixed; inset: 0; margin: auto; z-index: 20001; }
.career-configuration-dialog::backdrop { background: rgba(20, 32, 48, .45); }
.career-configuration-header, .career-configuration-footer { display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 16px; border-bottom: 1px solid #e0e6ec; }
.career-configuration-header h2 { margin: 0; font-size: 18px; }
.career-configuration-header button { font: inherit; cursor: pointer; background: transparent; border: 0; }
.career-configuration-body { padding: 16px; overflow-y: auto; min-height: 0; overflow-wrap: anywhere; }
.career-configuration-footer { border-bottom: 0; border-top: 1px solid #e0e6ec; }
.advisor-plan-details { margin-top: 12px; border-top: 1px solid #e0e6ec; }
.advisor-plan-details > summary { padding: 9px 0; color: #24558b; font-weight: 600; cursor: pointer; }
.advisor-plan-details > summary:focus-visible { outline: 2px solid currentColor; outline-offset: 2px; }
.career-advisor-quick { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; margin-top: 15px; }
.career-advisor-quick button { display: flex; align-items: center; justify-content: space-between; gap: 8px; padding: 9px 11px; text-align: left; font: inherit; font-size: 12px; color: #334e67; background: #f7f9fb; border: 1px solid #e0e6ec; border-radius: 9px; cursor: pointer; }
.career-advisor-quick button:hover { background: #e9f0f6; }
.career-advisor-text-action { display: inline-block; border: 0; padding: 6px 0 0; color: #3d6080; background: transparent; font: inherit; font-size: 12px; cursor: pointer; text-align: left; }
.career-advisor-message-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 16px; margin-top: 8px; }
.career-advisor-message-actions > .career-advisor-text-action { margin: 0; padding: 6px 0; min-height: 32px; }
.career-advisor-recovery { display: flex; gap: 14px; }
.career-advisor-typing span { animation: advisor-pulse 1.25s ease-in-out infinite; }
@keyframes advisor-pulse { 50% { opacity: .3; } }
.career-advisor-composer { min-width: 0; padding: 14px 20px 10px; border-top: 1px solid #e7e9ed; background: #fff; }
.career-advisor-form { display: flex; flex-direction: column; gap: 6px; padding: 10px 12px; border: 1px solid #dce2e9; border-radius: 14px; background: #fff; }
.career-advisor-form:focus-within { border-color: #7892a9; box-shadow: 0 0 0 2px #d7e3ee; }
.career-advisor-form textarea, .career-advisor-plan textarea { display: block; min-width: 0; width: 100%; resize: vertical; font: inherit; font-size: 14px; line-height: 1.6; color: inherit; padding: 5px; background: transparent; border: 0; }
.career-advisor-form textarea { max-height: 112px; }
.career-advisor-form textarea:focus { outline: none; }
.career-advisor-compose-actions { display: flex; align-items: center; gap: 12px; justify-content: flex-end; }
.career-advisor-compose-actions > span { color: #7b8795; font-size: 11px; }
.career-advisor-voice { display: inline-flex; align-items: center; gap: 6px; margin-right: auto; min-height: 36px; padding: 6px 10px; border: 1px solid #d5dce5; border-radius: 9px; background: #fff; color: #263e56; font: inherit; font-size: 13px; cursor: pointer; }
.career-advisor-voice[aria-pressed="true"] { color: #a52d32; border-color: #dbaeb0; background: #fff4f4; }
.career-advisor-voice:disabled { opacity: .5; cursor: not-allowed; }
.career-advisor-voice-status, .career-advisor-voice-preview { margin: 5px 0 0; color: #526176; font-size: 12px; line-height: 1.5; overflow-wrap: anywhere; }
.career-advisor-voice-preview { padding: 6px; background: #f2f6fa; border-radius: 5px; }
.career-advisor-send { padding: 9px 16px; border: 0; border-radius: 9px; background: #263e56; color: #fff; font: inherit; font-size: 13px; font-weight: 650; cursor: pointer; }
.career-advisor-send:disabled { opacity: .45; cursor: not-allowed; }
.career-advisor-note { margin: 9px 0 0; font-size: 11px; line-height: 1.6; color: #697585; }
.career-advisor-note a { margin-left: 5px; text-decoration: underline; }
.career-advisor-plan { display: flex; flex-direction: column; gap: 10px; }
.career-advisor-plan > small { color: #526176; font-size: 12px; line-height: 1.5; }
.career-advisor-plan > .career-advisor-send { align-self: flex-start; }
.career-advisor-plan textarea { flex-shrink: 0; box-sizing: border-box; border: 1px solid #cbd5e0; border-radius: 8px; background: #fff; padding: 10px; }
.career-advisor-plan-heading { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
.career-advisor-plan-heading label { font-size: 16px; font-weight: 650; }
.career-advisor-plan p[role="alert"] { color: #8c5134; font-size: 13px; }
.career-advisor-chat button:focus-visible, .career-advisor-chat a:focus-visible, .career-advisor-plan textarea:focus-visible { outline: 2px solid #4d7194; outline-offset: 3px; }
.career-advisor-sr-only { position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px; overflow: hidden; clip-path: inset(50%); white-space: nowrap; border: 0; }
@media (max-width: 840px) {
  .career-advisor-chat { grid-template-columns: minmax(0, 1fr); }
  .career-advisor-pane-switch { display: flex; border-bottom: 1px solid #e7e9ed; }
  .career-advisor-pane-switch button { flex: 1; padding: 12px; border: 0; border-bottom: 2px solid transparent; background: #fff; color: #526176; font: inherit; font-size: 14px; cursor: pointer; }
  .career-advisor-pane-switch button[aria-pressed="true"] { border-bottom-color: #24558b; color: #172b43; font-weight: 650; }
  .career-advisor-chat[data-pane="chat"] .career-advisor-solution,
  .career-advisor-chat[data-pane="plan"] .career-advisor-conversation { display: none; }
  .career-advisor-conversation { height: clamp(420px, 62dvh, 580px); }
  .career-advisor-solution { min-height: 300px; max-height: none; border-left: 0; }
  .career-advisor-solution-body, .career-advisor-plan { overflow-y: visible; }
}
@media (max-width: 480px) {
  .career-advisor-header { padding: 12px; gap: 7px; }
  .career-advisor-identity span { overflow-wrap: anywhere; }
  .career-advisor-avatar { width: 36px; height: 36px; border-radius: 11px; font-size: 19px; }
  .career-advisor-identity span { font-size: 10px; }
  .career-advisor-status { font-size: 10px; }
  .career-advisor-messages { padding: 14px 10px; gap: 14px; }
  .career-advisor-message { max-width: 97%; gap: 6px; }
  .career-advisor-message-avatar { width: 24px; height: 24px; font-size: 12px; }
  .career-advisor-bubble { padding: 10px 12px; }
  .career-advisor-quick { grid-template-columns: minmax(0, 1fr); }
  .career-advisor-composer, .career-advisor-plan, .career-advisor-solution-heading, .career-advisor-solution-body, .career-advisor-solution-footer { padding: 12px; }
  .career-advisor-send { padding: 8px 12px; }
}
@media (prefers-reduced-motion: reduce) { .career-advisor-typing span { animation: none; } }

.panel-pop-enter-active {
  transition: all 0.22s cubic-bezier(0.34, 1.56, 0.64, 1);
}
.panel-pop-leave-active {
  transition: all 0.18s ease;
}
.panel-pop-enter-from,
.panel-pop-leave-to {
  opacity: 0;
  transform: scale(0.92) translateY(8px);
}

/* Teleport 到 body 后仅作包装，不铺满视口 */
.butler-float-root--corp {
  --corp-ball-bottom: 24px;
  --corp-ball-w: 72px;
  --corp-ball-h: 88px;
  --corp-panel-gap: 10px;
  position: relative;
  z-index: 20000;
  pointer-events: none;
}

.butler-float-root--corp .butler-ball,
.butler-float-root--corp .butler-panel {
  pointer-events: auto !important;
}

.butler-float-root--corp .butler-panel.butler-panel--corp-anchor {
  display: flex;
  flex-direction: column;
  min-height: 0;
}

.butler-float-root--corp.butler-float-root--speaking .butler-ball__logo-wrap {
  animation: corp-ball-pulse 1.1s ease-in-out infinite;
}

@keyframes corp-ball-pulse {
  0%,
  100% {
    transform: scale(1);
    filter: drop-shadow(0 0 0 transparent);
  }
  50% {
    transform: scale(1.06);
    filter: drop-shadow(0 0 10px rgba(37, 99, 235, 0.45));
  }
}
</style>
