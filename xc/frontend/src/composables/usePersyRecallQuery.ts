import { computed, getCurrentScope, onScopeDispose, ref, watch, type ComputedRef, type Ref } from 'vue'
import { captureAuthSession, getAuthSessionEpoch } from '@/utils/authSessionCache'
import { productReadAccountEpoch } from '@/utils/productReadAccountScope'
import { PERSY_KNOWLEDGE_DATASET_ID, knowledgeBaseApi, type KnowledgeBaseChunk, type KnowledgeBaseCitation, type KnowledgeBaseQueryResponse } from '@/api/knowledgeBase'
import type { PersyGraphRecall } from '@/components/persy/PersyKnowledgeGraph.vue'
import { errorText, isMemoryChunk, normalizeAnswer } from '@/composables/persyKnowledgeFormatters'

type AnswerSegment = { text: string; citation?: KnowledgeBaseCitation }

function citedSegments(response: KnowledgeBaseQueryResponse): AnswerSegment[] {
  if (!response.answer || !Array.isArray(response.answer_citation_occurrences)) return []
  const characters = Array.from(response.answer)
  const sources = new Map((response.citations || []).map(source => [source.index, source]))
  const segments: AnswerSegment[] = []
  let start = 0
  for (const { index, offset } of response.answer_citation_occurrences) {
    const citation = sources.get(index)
    if (!citation || !Number.isInteger(offset) || offset < start || offset > characters.length) continue
    segments.push({ text: characters.slice(start, offset).join(''), citation })
    start = offset
  }
  if (segments.length) segments.push({ text: characters.slice(start).join('') })
  return segments
}

export function usePersyRecallQuery(options: {
  activeDatasetId: Ref<string>
  adminOmniscient: ComputedRef<boolean>
  omniscientQueryEnabled: Ref<boolean>
  refreshMemories: () => Promise<void>
  refreshGraph: () => Promise<void>
  onRecallCommitted: () => void
  crossDatasetIds?: Ref<string[]>
}) {
  const { activeDatasetId, adminOmniscient, omniscientQueryEnabled, refreshMemories, refreshGraph, onRecallCommitted } = options

  const queryText = ref('')
  const topK = ref(6)
  const rerank = ref(true)
  const retrievalMode = ref<'hybrid' | 'vector' | 'keyword'>('hybrid')
  const expandSection = ref(false)
  const mmrLambda = ref(0)
  const streaming = ref(true)
  const crossDataset = ref(false)
  const querying = ref(false)
  const queryMessage = ref('')
  const queryError = ref('')
  const answerText = ref('')
  const answerSegments = ref<AnswerSegment[]>([])
  const lastQuery = ref('')
  const resultChunks = ref<KnowledgeBaseChunk[]>([])
  const grounding = ref<number | null>(null)
  const answerGrounded = ref<boolean | null>(null)
  const noAnswer = ref(false)
  const feedbackRating = ref<'up' | 'down' | ''>('')
  const feedbackMessage = ref('')
  let activeRequest: AbortController | undefined
  let committed: { datasetId: string; signal: AbortSignal; current: () => boolean } | undefined
  let sendingFeedback = false

  const recallState = computed<PersyGraphRecall | null>(() =>
    lastQuery.value
      ? {
          query: lastQuery.value,
          chunks: resultChunks.value,
        }
      : null,
  )

  function resetRecall(): void {
    activeRequest?.abort()
    activeRequest = undefined
    committed = undefined
    sendingFeedback = false
    querying.value = false
    answerText.value = ''
    answerSegments.value = []
    lastQuery.value = ''
    resultChunks.value = []
    queryMessage.value = ''
    queryError.value = ''
    grounding.value = null
    answerGrounded.value = null
    noAnswer.value = false
    feedbackRating.value = ''
    feedbackMessage.value = ''
  }

  watch([
    activeDatasetId, getAuthSessionEpoch, productReadAccountEpoch,
    adminOmniscient, omniscientQueryEnabled, crossDataset,
    () => crossDataset.value ? JSON.stringify(options.crossDatasetIds?.value || []) : '',
  ], resetRecall, { flush: 'sync' })
  if (getCurrentScope()) onScopeDispose(resetRecall)

  async function queryKnowledge(): Promise<void> {
    if (querying.value) return
    const query = queryText.value.trim()
    resetRecall()
    if (!query) {
      queryError.value = '请输入问题'
      return
    }
    const datasetId = activeDatasetId.value
    const request = activeRequest = new AbortController()
    const sameSession = captureAuthSession()
    const current = () => activeRequest === request && !request.signal.aborted &&
      datasetId === activeDatasetId.value && sameSession()
    querying.value = true
    try {
      const boundedTopK = Math.max(1, Math.min(Number(topK.value) || 6, 20))
      let knowledge: Awaited<ReturnType<typeof knowledgeBaseApi.query>> | null = null
      let memory: Awaited<ReturnType<typeof knowledgeBaseApi.queryMemories>> | null = null
      let knowledgeFailure: unknown = null
      let memoryFailure: unknown = null
      const payload = {
        datasetId,
        query,
        topK: boundedTopK,
        rerank: rerank.value,
        retrievalMode: retrievalMode.value,
        expandSection: expandSection.value,
        mmrLambda: mmrLambda.value,
      }
      try {
        if (adminOmniscient.value && omniscientQueryEnabled.value) {
          knowledge = await knowledgeBaseApi.omniscientQuery({
            query,
            topK: boundedTopK,
          })
        } else if (crossDataset.value && (options.crossDatasetIds?.value.length ?? 0) > 1) {
          knowledge = await knowledgeBaseApi.multiQuery({
            ...payload,
            datasetIds: options.crossDatasetIds?.value || [],
          })
        } else if (streaming.value) {
          let meta: Record<string, unknown> = {}
          let done: Record<string, unknown> = {}
          let streamed = ''
          try {
            await knowledgeBaseApi.queryStream(payload, {
              onMeta: (data) => {
                if (!current()) return
                meta = data
                if (data.success === true && Array.isArray(data.chunks)) {
                  resultChunks.value = data.chunks as KnowledgeBaseChunk[]
                }
              },
              onDelta: (text) => {
                if (!current()) return
                streamed += text
                if (meta.success === true) answerText.value = streamed
              },
              onDone: (data) => {
                if (current()) done = data
              },
            }, request.signal)
            if (!current()) return
            const success = meta.success === true && done.success !== false
            knowledge = {
              ...(meta as unknown as KnowledgeBaseQueryResponse),
              ...(done as unknown as KnowledgeBaseQueryResponse),
              success,
              vector_retrieval_incomplete: meta.vector_retrieval_incomplete === true || done.vector_retrieval_incomplete === true,
              dataset_id: datasetId,
              chunks: Array.isArray(meta.chunks)
                ? (meta.chunks as KnowledgeBaseChunk[])
                : [],
              ...(!success ? {
                message: typeof meta.message === 'string' ? meta.message
                  : typeof done.message === 'string' ? done.message
                    : meta.success === false && typeof done.answer === 'string' ? done.answer
                      : '知识库检索失败或缺少成功回执',
              } : {}),
            }
          } catch (error) {
            if (!current()) return
            resultChunks.value = []
            answerText.value = ''
            if (meta.success === false) throw error
            knowledge = await knowledgeBaseApi.query(payload)
          }
        } else {
          knowledge = await knowledgeBaseApi.query(payload)
        }
      } catch (error) {
        knowledgeFailure = error
      }
      if (!current()) return
      if (datasetId === PERSY_KNOWLEDGE_DATASET_ID && knowledge?.persy_memory === undefined) {
        try {
          memory = await knowledgeBaseApi.queryMemories({
            datasetId,
            query,
            topK: boundedTopK,
            reinforce: true,
          })
        } catch (error) {
          memoryFailure = error
        }
      }
      if (!current()) return
      const knowledgeChunks = knowledge?.success && Array.isArray(knowledge.chunks) ? knowledge.chunks : []
      const memoryChunks = memory?.success && Array.isArray(memory.chunks) ? memory.chunks : []
      if ((!knowledge?.success || memoryFailure || (memory && !memory.success)) &&
          !knowledgeChunks.length && !memoryChunks.length) {
        const reason = knowledgeFailure || memoryFailure || (!knowledge?.success ? knowledge?.message : memory?.message) || '检索失败'
        throw new Error(errorText(reason))
      }
      const seen = new Set<string>()
      const mergedChunks = [...memoryChunks, ...knowledgeChunks]
        .sort((left, right) => Number(right.score || 0) - Number(left.score || 0))
        .filter((chunk) => {
          const key = String(chunk.metadata?.memory_id || `${chunk.source}:${chunk.text || ''}`)
          if (seen.has(key)) return false
          seen.add(key)
          return true
        })
        .slice(0, boundedTopK * 2)
      lastQuery.value = query
      resultChunks.value = mergedChunks
      const successfulKnowledge = knowledge?.success ? knowledge : null
      answerSegments.value = successfulKnowledge ? citedSegments(successfulKnowledge) : []
      answerText.value = answerSegments.value.length && successfulKnowledge?.answer
        ? successfulKnowledge.answer
        : normalizeAnswer(successfulKnowledge?.answer, resultChunks.value.length)
      grounding.value = typeof successfulKnowledge?.grounding === 'number' ? successfulKnowledge.grounding : null
      answerGrounded.value =
        typeof successfulKnowledge?.answer_grounded === 'boolean' ? successfulKnowledge.answer_grounded : null
      noAnswer.value = successfulKnowledge?.no_answer === true
      const recalledMemoryCount = mergedChunks.filter((chunk) => isMemoryChunk(chunk)).length
      if (!answerText.value && recalledMemoryCount) {
        answerText.value = `已从长期记忆中召回 ${recalledMemoryCount} 条相关事实。`
      }
      const vectorIncomplete = successfulKnowledge?.vector_retrieval_incomplete === true ||
        successfulKnowledge?.index?.vector_retrieval_incomplete === true
      queryMessage.value = !successfulKnowledge
        ? '知识库检索失败，以下仅为长期记忆召回结果。'
        : vectorIncomplete
          ? (noAnswer.value || answerGrounded.value === false
            ? '向量检索暂不可用，当前证据不足，暂无法确认是否存在相关知识。'
            : '向量检索暂不可用，以下为当前可核验的召回结果。')
          : resultChunks.value.length ? '' : '未检索到相关知识'
      committed = { datasetId, signal: request.signal, current }
      onRecallCommitted()
      if (current() && recalledMemoryCount) {
        await Promise.allSettled([refreshMemories(), refreshGraph()])
      }
    } catch (error) {
      if (!current()) return
      answerText.value = ''
      resultChunks.value = []
      answerSegments.value = []
      queryError.value = `知识检索失败：${errorText(error)}。请再次发送当前问题重试。`
    } finally {
      if (current()) querying.value = false
    }
  }

  async function submitAnswerFeedback(rating: 'up' | 'down'): Promise<void> {
    const origin = committed
    if (!origin?.current() || sendingFeedback || feedbackRating.value || !lastQuery.value || !answerText.value) return
    sendingFeedback = true
    feedbackMessage.value = ''
    try {
      const result = await knowledgeBaseApi.submitFeedback({
        datasetId: origin.datasetId,
        rating,
        query: lastQuery.value,
        answer: answerText.value,
        citations: resultChunks.value.slice(0, 10).map((chunk) => ({
          source: chunk.source,
          chunk_index: chunk.chunk_index,
          score: chunk.score,
        })),
      }, origin.signal)
      if (!origin.current()) return
      if (result.success) {
        feedbackRating.value = rating
        feedbackMessage.value = '感谢反馈'
      } else {
        feedbackMessage.value = result.message || '反馈未保存，请稍后重试'
      }
    } catch {
      if (origin.current()) feedbackMessage.value = '反馈未保存，请稍后重试'
    } finally {
      if (origin.current()) sendingFeedback = false
    }
  }

  return {
    queryText,
    topK,
    rerank,
    retrievalMode,
    expandSection,
    mmrLambda,
    streaming,
    crossDataset,
    querying,
    queryMessage,
    queryError,
    answerText,
    answerSegments,
    lastQuery,
    resultChunks,
    grounding,
    answerGrounded,
    feedbackRating,
    feedbackMessage,
    submitAnswerFeedback,
    noAnswer,
    recallState,
    resetRecall,
    queryKnowledge,
  }
}
