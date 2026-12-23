/**
 * AI 制作草稿 · 清单装配与发布（由 EmployeeAiDraftReview.vue 原单文件机械迁出，行为不变）。
 */
import { ref } from 'vue'
import type { Ref } from 'vue'
import { api } from '../../../api'
import type { PipelineStatus } from '../../../composables/useEmployeeAiDraft'
import type { DraftForm } from './employeeDraftReviewHelpers'

interface UseDraftPublishCtx {
  status: PipelineStatus
  draft: Ref<DraftForm>
  v2Override: Ref<Record<string, unknown>>
  canPublish: Ref<boolean>
  emitPublished: (modId: string) => void
  handoffWebhook?: Ref<string>
  memories?: Ref<Array<{ title?: string; category?: string; content?: string; enabled?: boolean }>>
}

const HANDOFF_TRIGGER = '【转人工】'
const HANDOFF_PROMPT_RULE = `${HANDOFF_TRIGGER}当问题超出已知资料范围、涉及退款/赔偿/报价/合同承诺/重大投诉，或用户明确要求人工时，必须在回复开头输出${HANDOFF_TRIGGER}标记，并用一句话说明原因和已收集的关键信息，等待人工接手。`

export function useDraftPublish(ctx: UseDraftPublishCtx) {
  const { status, draft, v2Override, canPublish, emitPublished, handoffWebhook, memories } = ctx

  const publishLoading = ref(false)
  const publishError = ref('')

  function _buildManifest(): Record<string, unknown> {
    const base = JSON.parse(JSON.stringify(status.manifest || {})) as Record<string, unknown>
    base.id = draft.value.id || base.id
    base.name = draft.value.name || base.name
    base.description = draft.value.scenario || base.description
    base.industry = draft.value.industry || base.industry

    const emp = (base.employee as Record<string, unknown>) || {}
    emp.label = draft.value.name || String(emp.label || '')
    base.employee = emp

    const v2 = (base.employee_config_v2 as Record<string, unknown>) || {}
    const identity = (v2.identity as Record<string, unknown>) || {}
    identity.id = draft.value.id
    identity.name = draft.value.name
    identity.description = draft.value.scenario
    v2.identity = identity

    if (v2Override.value.perception) v2.perception = v2Override.value.perception
    if (v2Override.value.memory) v2.memory = v2Override.value.memory
    if (v2Override.value.actions) v2.actions = v2Override.value.actions

    const baseMemories = (memories?.value || [])
      .filter((m) => m.enabled !== false && String(m.content || '').trim())
      .map((m) => ({
        title: String(m.title || '基础记忆').trim() || '基础记忆',
        category: String(m.category || '事实').trim() || '事实',
        content: String(m.content || '').trim(),
      }))
    if (baseMemories.length) {
      const mem = (v2.memory as Record<string, unknown>) || {}
      mem.base_memories = baseMemories
      v2.memory = mem
    }

    const cog = (v2.cognition as Record<string, unknown>) || {}
    const agent = (cog.agent as Record<string, unknown>) || {}
    agent.system_prompt = draft.value.systemPrompt
    cog.agent = agent
    if (draft.value.skills.length) {
      cog.skills = draft.value.skills.map((s) => ({
        name: s.name,
        brief: s.brief,
        unverified: s.unverified,
      }))
    }
    v2.cognition = cog

    const webhookUrl = String(handoffWebhook?.value || '').trim()
    if (webhookUrl) {
      const actions = (v2.actions as Record<string, unknown>) || {}
      const handlers = Array.isArray(actions.handlers)
        ? (actions.handlers as unknown[]).map((h) => String(h))
        : []
      if (!handlers.includes('wechat_notify')) handlers.push('wechat_notify')
      actions.handlers = handlers
      actions.wechat_notify = {
        webhook_url: webhookUrl,
        message_type: 'text',
        trigger_keyword: HANDOFF_TRIGGER,
      }
      v2.actions = actions
      const promptBase = String(agent.system_prompt || '').trim()
      if (!promptBase.includes(HANDOFF_TRIGGER)) {
        agent.system_prompt = `${promptBase}\n\n${HANDOFF_PROMPT_RULE}`.trim()
        cog.agent = agent
        v2.cognition = cog
      }
    }

    const meta = (v2.metadata as Record<string, unknown>) || {}
    if (draft.value.skills.length) {
      meta.suggested_skills = draft.value.skills.map((s) => ({
        name: s.name,
        brief: s.brief,
        unverified: s.unverified,
      }))
    }
    if (draft.value.pricingCny > 0 || draft.value.pricingTier !== 'free') {
      meta.suggested_pricing = {
        tier: draft.value.pricingTier,
        cny: draft.value.pricingCny,
        period: draft.value.pricingPeriod,
      }
    }
    if (baseMemories.length) meta.base_memory_count = baseMemories.length
    v2.metadata = meta
    base.employee_config_v2 = v2

    return base
  }

  async function saveManifest(): Promise<{
    ok: boolean
    id?: string
    version?: string
    error?: string
  }> {
    try {
      const manifest = _buildManifest()
      const res = (await api.employeeSaveManifest(manifest, draft.value.id, {
        registerSkills: false,
      })) as { ok?: boolean; pack_id?: string; version?: string; error?: string } | undefined
      if (res && res.ok === false) {
        return { ok: false, error: String(res.error || '保存失败') }
      }
      const savedVersion = String(res?.version || '').trim()
      if (savedVersion && status.manifest) {
        const current = status.manifest as Record<string, unknown>
        current.version = savedVersion
        const identity = current.identity
        if (identity && typeof identity === 'object') {
          ;(identity as Record<string, unknown>).version = savedVersion
        }
      }
      return {
        ok: true,
        id: String(res?.pack_id || draft.value.id),
        version: savedVersion || undefined,
      }
    } catch (e: unknown) {
      return { ok: false, error: (e as Error)?.message || String(e) }
    }
  }

  async function publish(): Promise<boolean> {
    if (!canPublish.value) return false
    publishLoading.value = true
    publishError.value = ''
    try {
      const saved = await saveManifest()
      if (!saved.ok) throw new Error(saved.error || '保存失败')
      emitPublished(saved.id || draft.value.id)
      return true
    } catch (e: unknown) {
      publishError.value = `保存失败: ${(e as Error)?.message || String(e)}`
      return false
    } finally {
      publishLoading.value = false
    }
  }

  return { publishLoading, publishError, publish, saveManifest }
}
