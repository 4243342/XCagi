import { useAgentStore } from '../../stores/agent'
import type { AgentContext, AgentMessage } from '../../types/agent'
import type { QuickAction } from '../../content/siteKnowledge'
import { executeCorpIntakeMatch, matchCorpIntakeIntent, runCorpQuickTask } from './skills/corpIntakeSkill'
import { getCorpPageKnowledge, resolveCorpPageId } from '../../content/siteKnowledge'
import { api } from '../../api'
import { ApiError } from '../../infrastructure/http/client'
import { advisorManualContext } from '../../corp-butler/contactIntakeBridge'
import { getOrCreateCorpVisitorId } from '../../corp-butler/corpVisitorId'
import { completedPublicQuestions, isPublicAssistantDraft, MAX_PUBLIC_MESSAGES, MAX_PUBLIC_QUESTION_LENGTH, MAX_PUBLIC_REPLY_LENGTH, MAX_PUBLIC_TEXT_LENGTH } from '../../corp-butler/corpReceptionSession'
import { intakeFormPlacementHint } from '../../corp-butler/corpViewport'
import { buildUserMultimodalContent } from '../../utils/visionMultimodal'
import type { AgentHandleInputFn } from './agentEngineInjection'

let _msgId = 0
function nextId() {
  return `corp-msg-${Date.now()}-${++_msgId}`
}

function makeUserMsg(content: string): AgentMessage {
  return { id: nextId(), role: 'user', content, timestamp: Date.now() }
}

function makeAssistantMsg(content: string, isLoading = false): AgentMessage {
  return { id: nextId(), role: 'assistant', content, timestamp: Date.now(), isLoading }
}

export function useCorpAgentEngine(options?: { publicSupport?: () => boolean }) {
  const agentStore = useAgentStore()

  const handleInput: AgentHandleInputFn = async (userText, opts) => {
    const text = userText.trim()
    const imageDataUrl = opts?.imageDataUrl?.trim()
    if ((!text && !imageDataUrl) || (agentStore.isLoading && !opts?.skipUserInsert)) return
    const pathname = location.pathname
    const publicSupport = options?.publicSupport?.() === true
    const pageId = publicSupport ? 'customer-service' : resolveCorpPageId(pathname)
    const generation = agentStore.conversationGeneration
    const displayText = text || '[图片]'
    if (!opts?.skipUserInsert) {
      agentStore.addMessage(makeUserMsg(displayText))
      agentStore.addMessage(makeAssistantMsg('…', true))
    }
    const pending = agentStore.messages[agentStore.messages.length - 1]
    if (!pending?.isLoading) return
    const controller = new AbortController()
    agentStore.requestController = controller
    agentStore.isLoading = true
    agentStore.setMode('thinking')
    pending.content = ''
    pending.progressText = '正在连接咨询服务…'

    const context: AgentContext = {
      signal: controller.signal,
      route: pathname,
      pageTitle: document.title,
      pageSummary: publicSupport ? '官网公开产品与客服咨询（未登录，无个人工单权限）' : getCorpPageKnowledge(pageId).title,
      userMessage: displayText,
      history: agentStore.messages,
    }
    try {
      // Only an explicit interaction with the legacy intake form can execute a form skill.
      const intake = !imageDataUrl && pageId === 'contact' && matchCorpIntakeIntent(context)
      const result = intake ? await executeCorpIntakeMatch(intake, context) : null
      const reply = result?.assistantReply ? { content: result.assistantReply } : await tryCorpLlmChat(
        text || '请根据我附带的图片说明一下', pageId, context.pageSummary, context.history, imageDataUrl,
        message => {
          if (generation === agentStore.conversationGeneration) pending.progressText = message
        },
        content => {
          if (generation === agentStore.conversationGeneration) pending.content = content
        },
        controller.signal,
      )
      if (generation !== agentStore.conversationGeneration) return
      agentStore.updateMessage(pending.id, { ...reply, progressText: undefined, isLoading: false })
      agentStore.setMode('idle')
    } catch (error) {
      if (generation !== agentStore.conversationGeneration) return
      const status = error instanceof ApiError ? error.status : undefined
      const payload = error instanceof ApiError ? error.detail as { detail?: unknown } | null : null
      const incomplete = payload?.detail === INCOMPLETE_REPLY || (error instanceof Error && error.message === INCOMPLETE_REPLY)
      const invalidSolution = error instanceof Error && error.message === INVALID_SOLUTION
      const content = error instanceof Error && [INCOMPLETE_HISTORY, INTAKE_TOO_LONG].includes(error.message) ? error.message
        : invalidSolution ? INVALID_SOLUTION
        : incomplete ? INCOMPLETE_REPLY
        : status === 429 ? '咨询过于频繁，请稍后重试。'
        : status === 408 || status === 504 ? '本轮咨询超时，问题已保留，请重试。'
        : status === 413 || status === 422 ? '本轮问题或会话内容过长、格式不符合要求，请精简后重试。'
        : status === 503 ? '官网咨询助手暂不可用，请稍后重试。'
        : pageId === 'solutions'
          ? '咨询暂不可用，请稍后重试，或在本页提交需求。'
          : '这次咨询暂时没有收到答复，请稍后重试。您也可以查看[官网价格](/pricing.html)、[产品介绍](/services.html)，或[联系顾问](/solutions.html)。'
      agentStore.updateMessage(pending.id, { content, progressText: undefined, isLoading: false, isError: true })
      agentStore.setMode('error')
    } finally {
      if (generation === agentStore.conversationGeneration) {
        agentStore.requestController = null
        agentStore.isLoading = false
      }
    }
  }

  async function runIntakeTask(action: QuickAction): Promise<void> {
    const label = action.label.trim()
    if ((!label && !action.task) || agentStore.isLoading) return
    const generation = agentStore.conversationGeneration

    agentStore.isLoading = true
    agentStore.setMode('thinking')
    if (action.message?.trim()) {
      agentStore.addMessage(makeUserMsg(action.message.trim()))
    } else {
      agentStore.addMessage(makeUserMsg(label))
    }
    const pending = makeAssistantMsg('…', true)
    agentStore.addMessage(pending)

    const controller = new AbortController()
    agentStore.requestController = controller
    try {
      const taskResult = await runCorpQuickTask(action, controller.signal)
      if (generation !== agentStore.conversationGeneration) return
      if (taskResult?.assistantReply) {
        agentStore.updateMessage(pending.id, { content: taskResult.assistantReply, isLoading: false })
        return
      }
      if (action.message?.trim()) {
        await handleInput(action.message.trim(), { skipUserInsert: true })
        return
      }
      agentStore.updateMessage(pending.id, { content: `请继续在${intakeFormPlacementHint()}问卷中填写。`, isLoading: false })
    } catch {
      if (generation !== agentStore.conversationGeneration) return
      agentStore.updateMessage(pending.id, { content: '操作暂未完成，请稍后重试。', isLoading: false, isError: true })
      agentStore.setMode('error')
    } finally {
      if (generation === agentStore.conversationGeneration) {
        if (agentStore.requestController === controller) agentStore.requestController = null
        agentStore.isLoading = false
        if (agentStore.mode === 'thinking') agentStore.setMode('idle')
      }
    }
  }

  return { handleInput, runIntakeTask }
}

const INTAKE_TOO_LONG = '手填业务说明超过咨询容量，请精简问卷中的长段文字后重试。'
const INCOMPLETE_HISTORY = '历史需求超出可核对范围。请新开咨询，把当前预算上限、已有系统和实施范围放在同一条消息中。'
const INCOMPLETE_REPLY = '本轮未收到完整答复，请重试。'
const INVALID_SOLUTION = '本轮方案的交接清单与原需求不一致，请重新生成方案。'
const SEMANTIC_PLAN_HEADER = '【小X企业方案草稿 v1】\n'
const SEMANTIC_PLAN_STEPS = '【待确认实施步骤】\n'

// Mirror the server's str.strip() and planning_sources() for the v1 handoff
// envelope. Verify the exact questions submitted in this request, including
// retained earlier turns, rather than requiring the plan to equal raw prose.
function trimPlanSource(text: string): string {
  return text.replace(/^[\t\n\v\f\r\x1c-\x1f \u0085\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+|[\t\n\v\f\r\x1c-\x1f \u0085\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+$/g, '')
}

function matchesSemanticPlan(source: string, draft: unknown, userTurns: string[]): boolean {
  if (Array.from(source).length > MAX_PUBLIC_REPLY_LENGTH || !draft || typeof draft !== 'object') return false
  const steps = (draft as { steps?: unknown }).steps
  if (!Array.isArray(steps) || !steps.length || steps.length > 32) return false
  const actions: string[] = []
  for (const step of steps) {
    if (!step || typeof step.action !== 'string' || !step.action.startsWith('能力：')
        || /[\r\n]/.test(step.action) || Array.from(step.action).length > 500
        || !Array.isArray(step.items) || !step.items.length) return false
    actions.push(step.action)
  }
  const clauses = userTurns.flatMap(turn => trimPlanSource(turn).split(/(?<=[。！？!?；;])|\r?\n/))
    .map(trimPlanSource).filter(Boolean)
  if (!clauses.length || clauses.length > 64) return false
  const original = clauses.map((clause, index) => `> ${index + 1}. ${clause}`).join('\n')
  const expected = SEMANTIC_PLAN_HEADER + '客户原始需求（保留供核对）：\n'
    + original + '\n' + SEMANTIC_PLAN_STEPS + actions.join('\n')
  return source === expected
}

function validatedManifestRequirements(res: {
  manifest_draft?: unknown; manifest_requirements?: unknown; answer_source?: unknown
}, userTurns: string[]): string {
  const source = res.manifest_requirements
  if (typeof source !== 'string' || !source.trim() || !res.manifest_draft
      || Array.from(source).length > MAX_PUBLIC_REPLY_LENGTH) throw new Error(INVALID_SOLUTION)
  const semantic = res.answer_source === 'semantic_solution' || source.startsWith(SEMANTIC_PLAN_HEADER)
  if (semantic) {
    if ((res.answer_source !== undefined && res.answer_source !== 'semantic_solution')
        || !matchesSemanticPlan(source, res.manifest_draft, userTurns)) throw new Error(INVALID_SOLUTION)
    return source
  }
  // Retain the original raw-scope check for older responses during a rolling
  // deployment. A response explicitly marked semantic cannot use this path.
  const recent = userTurns.slice(-2)
  if (res.answer_source !== undefined || (!recent.includes(source) && recent.join('\n') !== source)) {
    throw new Error(INVALID_SOLUTION)
  }
  return source
}

function recentCorpTurns(history: AgentMessage[], currentSize: number, availableSlots: number) {
  const past = history.slice(0, -2)
  if (past.some(message => message.publicHistoryIncomplete)) throw new Error(INCOMPLETE_HISTORY)
  const turns = completedPublicQuestions(past)
  // Preserve customer text in order, then spend the remaining budget on complete recent replies.
  // Combining adjacent questions with a newline preserves the planner's exact source clauses.
  if (turns.length > availableSlots) {
    const prefix = turns.splice(0, turns.length - availableSlots + 1)
    const content = prefix.map(turn => turn.question.content).join('\n')
    if (Array.from(content).length > MAX_PUBLIC_QUESTION_LENGTH) throw new Error(INCOMPLETE_HISTORY)
    turns.unshift({ question: { ...prefix[0].question, content }, reply: undefined })
  }
  let remaining = MAX_PUBLIC_TEXT_LENGTH - currentSize
    - turns.reduce((size, turn) => size + Array.from(turn.question.content).length, 0)
  if (remaining < 0) throw new Error(INCOMPLETE_HISTORY)
  let slots = availableSlots - turns.length
  const kept = new Set<AgentMessage>()
  for (let i = turns.length - 1; i >= 0 && slots > 0; i--) {
    const reply = turns[i].reply
    if (!reply) continue
    const size = Array.from(reply.content).length
    if (size <= remaining) {
      kept.add(reply)
      remaining -= size
      slots--
    }
  }
  return turns.flatMap(({ question, reply }) => reply && kept.has(reply) ? [question, reply] : [question])
    .map(({ role, content }) => ({ role, content }))
}

async function tryCorpLlmChat(
  userText: string,
  pageId: string,
  pageContext: string,
  history: AgentMessage[],
  imageDataUrl?: string | null,
  onProgress?: (message: string) => void,
  onContent?: (text: string) => void,
  signal?: AbortSignal,
): Promise<Pick<AgentMessage, 'content' | 'manifestRequirements'>> {
  const userSize = Array.from(userText).length
  if (userSize > MAX_PUBLIC_QUESTION_LENGTH || (imageDataUrl?.length || 0) > 7 * 1024 * 1024) {
    throw new ApiError('咨询内容或附件过长', 413)
  }
  const manual = pageId === 'solutions' ? advisorManualContext() : ''
  const manualSize = Array.from(manual).length
  if (manualSize > MAX_PUBLIC_QUESTION_LENGTH) throw new Error(INTAKE_TOO_LONG)
  const historyMsgs = recentCorpTurns(history, userSize + manualSize, MAX_PUBLIC_MESSAGES - (manual ? 2 : 1))
  // Keep the visitor's actual question last for intent routing. Use this same
  // snapshot when checking the server's exact plan sources after the request.
  if (manual) historyMsgs.push({ role: 'user', content: manual })

  const visitorId = getOrCreateCorpVisitorId()
  const userContent = buildUserMultimodalContent(userText, imageDataUrl ? [imageDataUrl] : [])

  const res = (await api.agentCorpChat({
    messages: [...historyMsgs, { role: 'user', content: userContent }],
    page_id: pageId,
    page_context: pageContext,
    visitor_id: visitorId,
  }, onProgress, onContent, signal)) as { content?: string; message?: string; success?: boolean; manifest_draft?: unknown; manifest_requirements?: unknown; answer_source?: unknown }

  const text = (res?.content || res?.message || '').trim()
  if (res?.success === false || !text || isPublicAssistantDraft(text)) throw new Error(INCOMPLETE_REPLY)
  if (pageId === 'solutions' && (res.manifest_draft != null || res.manifest_requirements != null
      || res.answer_source === 'semantic_solution')) {
    const userTurns = [...historyMsgs.filter(m => m.role === 'user').map(m => m.content), userText]
    return { content: text, manifestRequirements: validatedManifestRequirements(res, userTurns) }
  }
  return { content: text }
}
