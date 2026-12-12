import { hostExecutionReceipts } from './hostExecutionReceipts'
import { useRouter, useRoute } from 'vue-router'
import { useAgentStore } from '../../stores/agent'
import { useAuthStore } from '../../stores/auth'
import { skillRegistry } from '../../utils/agent/agentSkillRegistry'
import { useActionExecutor } from './useActionExecutor'
import { usePageAnalyzer } from './usePageAnalyzer'
import { serializeVisibleDom } from '../../utils/agent/pageSerializer'
import type { AgentContext, AgentMessage, LLMResponse, LLMToolCall, SkillResult } from '../../types/agent'
import { api } from '../../api'
import { getMarketPageKnowledge, getStructuredPageSummary } from '../../content/siteKnowledge'
import { checkXiaoCLifeAction, minimumSkillLevel } from './xiaocLifeActionGuard'

function nextId() {
  return `msg-${crypto.randomUUID()}`
}

function makeUserMsg(content: string): AgentMessage {
  return { id: nextId(), role: 'user', content, timestamp: Date.now() }
}

function makeAssistantMsg(content: string, isLoading = false): AgentMessage {
  return { id: nextId(), role: 'assistant', content, timestamp: Date.now(), isLoading }
}

interface AgentTurn {
  conversationId: number | null
  signal: AbortSignal
  isCurrent: () => boolean
  updateReply: (patch: Partial<AgentMessage>) => void
}

// Allow for context lookup, model generation and a host execution. A stalled
// adapter must not hold the next turn even if it ignores request cancellation.
const CHAT_RECEIPT_TIMEOUT_MS = 210_000

const SCREENSHOT_TIMEOUT_MS = 30_000

async function waitForTurnStep<T>(owner: AbortSignal, timeoutMs: number, timeoutMessage: string, run: (signal: AbortSignal) => Promise<T>) {
  const request = new AbortController()
  const stop = () => request.abort(owner.reason)
  owner.throwIfAborted()
  owner.addEventListener('abort', stop, { once: true })
  const timer = setTimeout(() => {
    request.abort(new Error(timeoutMessage))
  }, timeoutMs)
  const cancelled = new Promise<never>((_, reject) => {
    request.signal.addEventListener('abort', () => reject(request.signal.reason), { once: true })
  })
  try {
    return await Promise.race([cancelled, run(request.signal)])
  } finally {
    clearTimeout(timer)
    owner.removeEventListener('abort', stop)
  }
}

function requestChatReceipt(payload: Parameters<typeof api.agentButlerChat>[0], owner: AbortSignal) {
  return waitForTurnStep(
    owner,
    CHAT_RECEIPT_TIMEOUT_MS,
    `等待回复超时，执行结果尚未确认。请核对原请求 ${payload.request_id}，勿重复提交。`,
    (signal) => api.agentButlerChat(payload, signal),
  )
}

export function useAgentEngine() {
  const _router = useRouter()
  const route = useRoute()
  const agentStore = useAgentStore()
  const auth = useAuthStore()
  const singleExecutor = useActionExecutor()
  const batchExecutor = useActionExecutor(3)
  const { getPageContext } = usePageAnalyzer()

  /** 主入口：处理用户输入 */
  async function handleInput(
    userText: string,
    opts?: { withScreenshot?: boolean; imageDataUrl?: string | null; skipUserInsert?: boolean },
  ): Promise<void> {
    const text = userText.trim()
    const uploaded = typeof opts?.imageDataUrl === 'string' ? opts.imageDataUrl.trim() : ''
    if ((!text && !uploaded && !opts?.withScreenshot) || agentStore.isLoading) return
    const history = agentStore.messages.filter((message) => !message.isLoading && !message.isError).slice(-12)
    const generation = agentStore.conversationGeneration
    const owner = auth.user?.id
    const controller = new AbortController()
    agentStore.requestController = controller
    agentStore.isLoading = true
    agentStore.setMode('thinking')

    const displayText = text || (uploaded || opts?.withScreenshot ? '[图片]' : '')
    if (opts?.skipUserInsert && history.at(-1)?.role === 'user' && history.at(-1)?.content === displayText) history.pop()
    if (!opts?.skipUserInsert) agentStore.addMessage(makeUserMsg(displayText))
    const existingReply = opts?.skipUserInsert ? agentStore.messages.at(-1) : undefined
    const reply = existingReply?.role === 'assistant' && existingReply.isLoading ? existingReply : makeAssistantMsg('…', true)
    if (reply !== existingReply) agentStore.addMessage(reply)
    const isCurrent = () => generation === agentStore.conversationGeneration && owner === auth.user?.id && !controller.signal.aborted
    const turn: AgentTurn = {
      conversationId: agentStore.currentConversationId,
      signal: controller.signal,
      isCurrent,
      updateReply: (patch) => {
        if (isCurrent()) agentStore.updateMessage(reply.id, patch)
      },
    }

    try {
      const routeName = route.name ? String(route.name) : null
      const domExcerpt = serializeVisibleDom().slice(0, 800)
      const context: AgentContext = {
        route: route.fullPath,
        pageTitle: document.title,
        pageSummary: getStructuredPageSummary({ routeName, domExcerpt }),
        userMessage: text || displayText,
        userId: owner,
        signal: turn.signal,
        history,
      }

      // 有附图时跳过离线技能，直接走 LLM vision
      if (!uploaded && !opts?.withScreenshot) {
        const matchedSkill = skillRegistry.matchByIntent(context)
        if (matchedSkill && !turn.conversationId) {
          const blocked = await checkXiaoCLifeAction(minimumSkillLevel(matchedSkill.id), isCurrent)
          if (!isCurrent()) return
          if (!blocked) {
            const result = await matchedSkill.execute(context)
            if (!isCurrent()) return
            turn.updateReply({ content: result.assistantReply || result.message, isLoading: false, isError: !result.success })
            agentStore.setMode(result.success ? 'idle' : 'error')
            return
          }
          // An unavailable action does not prevent L1 from answering with advice.
        }
      }

      // Phase 3+: LLM brain
      await callLLMBrain(context, turn, {
        withScreenshot: opts?.withScreenshot ?? false,
        imageDataUrl: uploaded || null,
        requestId: [...agentStore.messages].reverse().find((message) => message.role === 'user')?.id || nextId(),
      })
    } catch (e: unknown) {
      if (!isCurrent()) return
      const msg = e instanceof Error ? e.message : String(e)
      turn.updateReply({ content: `出错了：${msg}`, isLoading: false, isError: true })
      agentStore.setMode('error')
    } finally {
      if (isCurrent()) {
        agentStore.requestController = null
        agentStore.isLoading = false
        if (agentStore.mode === 'thinking') agentStore.setMode('idle')
      }
    }
  }

  async function callLLMBrain(context: AgentContext, turn: AgentTurn, opts: { withScreenshot: boolean; imageDataUrl?: string | null; requestId: string }) {
    let screenshotDataUrl: string | null =
      typeof opts.imageDataUrl === 'string' && opts.imageDataUrl.trim() ? opts.imageDataUrl.trim() : null
    if (!screenshotDataUrl && opts.withScreenshot) {
      screenshotDataUrl = await waitForTurnStep(turn.signal, SCREENSHOT_TIMEOUT_MS, '页面截图超时，本轮未发送。请重新截图或上传图片。', async (signal) => {
        try {
          const { captureViewport } = await import('../../utils/agent/screenshotCapture')
          signal.throwIfAborted()
          if (!turn.isCurrent()) return null
          const captured = await captureViewport({ signal, autoTextFallback: false, enableCache: false })
          if (!captured.ok || captured.kind !== 'image' || !captured.dataUrl?.startsWith('data:image/')) {
            throw new Error('Missing screenshot')
          }
          return captured.dataUrl
        } catch {
          throw new Error('页面截图未取得，请重新截图或上传图片后再发送。')
        }
      })
    }
    if (!turn.isCurrent()) return

    // 构建 messages 列表
    const systemMsg = {
      role: 'system',
      content: buildSystemPrompt(context),
    }

    const historyMsgs = context.history
      .filter((m) => m.role === 'user' || m.role === 'assistant')
      .slice(-10)
      .map((m) => ({ role: m.role as 'user' | 'assistant', content: m.content }))

    // 末尾用户消息（含可选截图/上传图）
    let userContent: unknown = context.userMessage
    if (screenshotDataUrl) {
      userContent = [
        { type: 'text', text: context.userMessage },
        { type: 'image_url', image_url: { url: screenshotDataUrl, detail: 'low' } },
      ]
    }
    const userApiMsg = { role: 'user', content: userContent }

    const messages = [systemMsg, ...historyMsgs, userApiMsg]

    const response = (await requestChatReceipt(
      {
        messages,
        request_id: opts.requestId,
        conversation_id: turn.conversationId,
        page_context: context.pageSummary,
      },
      turn.signal,
    )) as LLMResponse
    if (!turn.isCurrent()) return
    if (!response || response.success === false) {
      throw new Error(response?.message || '未收到有效回复，请重试本轮对话。')
    }

    const tools = Array.isArray(response.tool_calls) ? response.tool_calls : []
    const replyText = typeof response.text === 'string' ? response.text.trim() : ''
    const { lines, blocked, status } = hostExecutionReceipts(response.capability_receipts, opts.requestId)
    if (blocked) {
      const notice = tools.length ? '后续页面操作未执行。' : ''
      const warning = status ? '' : '宿主执行回执未确认。'
      if (status && response.conversation_id) agentStore.currentConversationId = response.conversation_id
      turn.updateReply({
        content: [...lines, warning + notice + `请核对原请求 ${opts.requestId}，勿重复提交。`].join('\n'),
        isLoading: false,
        isError: !status?.pending,
      })
      agentStore.setMode(status?.pending ? 'idle' : 'error')
      return
    }
    if (!tools.length && !replyText && !lines.length) throw new Error('未收到有效回复，请重试本轮对话。')
    if (response.conversation_id) agentStore.currentConversationId = response.conversation_id

    if (tools.length) {
      if (lines.length) turn.updateReply({ confirmedHostReceipt: lines.join('\n') })
      await handleToolCalls(tools, turn, lines)
    } else {
      turn.updateReply({ content: replyText || lines.join('\n'), isLoading: false })
    }
  }

  async function handleToolCalls(toolCalls: LLMToolCall[], turn: AgentTurn, replies: string[]) {
    const batch = toolCalls.length > 1
    const seen = new Set<string>()
    for (const call of toolCalls) {
      const id = typeof call?.id === 'string' ? call.id.trim() : ''
      if (typeof call?.name !== 'string' || !call.name.trim() || (batch && (!id || seen.has(id)))) {
        replies.push('工具调用信息缺失或编号重复，本轮页面操作未执行。')
        turn.updateReply({ content: replies.join('\n'), isLoading: false, isError: true })
        agentStore.setMode('error')
        return
      }
      seen.add(id)
    }
    for (const [index, call] of toolCalls.entries()) {
      if (!turn.isCurrent()) return
      const step = batch ? `${index + 1}/${toolCalls.length} ` : ''
      agentStore.setMode('operating')
      turn.updateReply({ content: [...replies, `${step}正在执行：${call.name}…`].join('\n'), isLoading: true })
      let result: SkillResult | undefined
      try {
        const blocked = await checkXiaoCLifeAction(batch ? 3 : 2, turn.isCurrent)
        if (!turn.isCurrent()) return
        result = blocked ?? await executeTool(call, turn, batch)
      } catch (reason) {
        result = { success: false, message: reason instanceof Error ? reason.message : '操作结果未确认' }
      }
      if (!turn.isCurrent()) return
      const message = result?.assistantReply || result?.message
      const confirmed = result?.success === true && typeof message === 'string' && !!message.trim()
      replies.push(step + (typeof message === 'string' && message.trim() ? message : '操作结果未确认'))
      const remaining = toolCalls.length - index - 1
      // Starting an asynchronous rewrite does not confirm its completion.
      if (!confirmed || (remaining && call.name === 'enhance_current_page')) {
        if (remaining) replies.push(`剩余 ${remaining} 步未执行，请先核对当前步骤。`)
        turn.updateReply({ content: replies.join('\n'), isLoading: false, isError: true })
        agentStore.setMode('error')
        return
      }
    }
    turn.updateReply({ content: replies.join('\n'), isLoading: false })
    agentStore.setMode('idle')
  }

  async function executeTool(call: LLMToolCall, turn: AgentTurn, batch: boolean): Promise<SkillResult | undefined> {
    const { name, args } = call
    const executor = batch ? batchExecutor : singleExecutor
    let result
    switch (name) {
      case 'navigate':
        result = await executor.navigate(args as Parameters<typeof executor.navigate>[0])
        break
      case 'click':
        result = await executor.click(args as Parameters<typeof executor.click>[0])
        break
      case 'fill':
        result = await executor.fill(args as Parameters<typeof executor.fill>[0])
        break
      case 'select':
        result = await executor.select(args as Parameters<typeof executor.select>[0])
        break
      case 'scroll':
        result = await executor.scroll(args as Parameters<typeof executor.scroll>[0])
        break
      case 'read':
        result = await executor.read()
        break
      case 'enhance_current_page':
        result = await executor.enhanceCurrentPage(args as Parameters<typeof executor.enhanceCurrentPage>[0])
        break
      default: {
        // 尝试 E-Skill
        const skill = skillRegistry.getById(name)
        if (skill) {
          const ctx: AgentContext = {
            route: route.fullPath,
            pageTitle: document.title,
            pageSummary: getPageContext(),
            userMessage: '',
            userId: auth.user?.id,
            signal: turn.signal,
            history: agentStore.messages.slice(-6),
          }
          const blockedSkill = await checkXiaoCLifeAction(batch ? 3 : minimumSkillLevel(skill.id), turn.isCurrent)
          if (!turn.isCurrent()) return
          result = blockedSkill ?? (await skill.execute(ctx, args))
        } else {
          result = { success: false, message: `未知工具：${name}` }
        }
      }
    }

    return result
  }

  function buildSystemPrompt(context: AgentContext): string {
    const routeName = route.name ? String(route.name) : ''
    const pageGuide = getMarketPageKnowledge(routeName)
    const guideBlock = pageGuide
      ? `\n当前页面说明（${pageGuide.title}）：\n${pageGuide.summary}\n要点：${pageGuide.highlights.join('；')}\n`
      : ''

    return `你是「XC AGI 数字管家」小C——这个平台的专属 AI 助手，不是用户购买的 AI 员工。
你可以帮用户：
- 导航到任意页面（plans/ai-store/wallet/recharge/account/workbench-shell/orders/templates/dev 等路由）
- 读取当前页面内容并回答问题
- 帮用户找到合适的 AI 员工
- 引导用户完成充值、购买会员等操作
- 主动建议合适的功能和员工

当前页面路径：${context.route}
${guideBlock}
页面摘要：
${context.pageSummary}

重要原则：
1. 低风险操作（导航、读取）直接执行；中风险（填表、点击）展示预览；高风险（支付）必须用户明确确认
2. 不要主动替用户完成付款，只引导到页面
3. 每次操作后告知用户已完成了什么
4. 回复简短、友好，不要过多解释
5. 如需执行页面操作，使用 function calling 工具

可用工具：navigate（跳转）、click（点击）、fill（填写）、select（选择）、scroll（滚动）、read（读取页面）、enhance_current_page（vibe-coding 改写 Mod/工作流/员工，高风险，需确认）`
  }

  return { handleInput }
}
