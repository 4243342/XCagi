import { api, buildFullApiUrl, primeCsrfCookie } from './core'
import { readCsrfTokenFromCookie, shouldAttachCsrfHeader } from '@/utils/csrfCookie'

export const PERSY_KNOWLEDGE_DATASET_ID = 'persy-knowledge'

export interface KnowledgeBaseDocument {
  document_id?: string
  source?: string
  parser?: string
  text_length?: number
  chunk_count?: number
  tenant_id?: string
  version?: number
  version_label?: string
  metadata?: Record<string, unknown>
}

export interface KnowledgeBaseStatus {
  success: boolean
  dataset_id: string
  document_count: number
  chunk_count: number
  documents: KnowledgeBaseDocument[]
  tenant_ids?: string[]
  versions?: string[]
  index?: Record<string, unknown> & {
    semantic_embedding_available?: boolean
    embedding_count?: number
  }
  rebuild_jobs?: Array<Record<string, unknown>>
  rebuild_job_count?: number
  storage_path?: string
  persistent?: boolean
  message?: string
  error_code?: string
}

export interface KnowledgeOmniscientOverview {
  success: boolean
  omniscient?: boolean
  rag_enabled?: boolean
  embedder_available?: boolean
  semantic_embedding_available?: boolean
  recommended_dataset_id?: string
  dataset_count?: number
  document_count?: number
  chunk_count?: number
  datasets?: Record<string, KnowledgeBaseStatus>
  is_admin?: boolean
  message?: string
}

export interface KnowledgeRuntimeHealth {
  success: boolean
  rag_enabled?: boolean
  embedder_available?: boolean
  semantic_embedding_available?: boolean
  indexed_sources?: number
  indexed_chunks?: number
  dataset_count?: number
  dataset_document_count?: number
  dataset_chunk_count?: number
  recommended_dataset_id?: string
}

export type KnowledgeGraphNodeType = 'core' | 'source' | 'topic' | 'knowledge' | 'memory' | 'recall' | 'onboarding'

export interface KnowledgeGraphNode {
  id: string
  label: string
  type: KnowledgeGraphNodeType | string
  summary?: string
  source?: string
  document_id?: string
  chunk_index?: number
  size?: number
  strength?: number
  metadata?: Record<string, unknown>
}

export interface KnowledgeGraphEdge {
  id?: string
  source: string
  target: string
  type?: string
  label?: string
  weight?: number
}

export interface KnowledgeGraphResponse {
  success: boolean
  dataset_id: string
  tenant_id?: string
  nodes: KnowledgeGraphNode[]
  edges: KnowledgeGraphEdge[]
  stats?: {
    node_count?: number
    edge_count?: number
    document_count?: number
    knowledge_count?: number
    topic_count?: number
    total_chunk_count?: number
    memory_count?: number
    active_memory_count?: number
    pending_memory_count?: number
    entity_count?: number
    truncated?: boolean
    categories?: Record<string, number>
  }
  generated_at?: string
  message?: string
  error_code?: string
}

export interface KnowledgeBaseIngestPayload {
  datasetId?: string
  source: string
  text: string
  documentId?: string
  tenantId?: string
  version?: string
  versionLabel?: string
  metadata?: Record<string, unknown>
}

export interface KnowledgeBaseUploadPayload {
  datasetId?: string
  file: File
  source?: string
  tenantId?: string
  version?: string
  versionLabel?: string
}

export interface KnowledgeBaseIngestResponse {
  success: boolean
  dataset_id: string
  document?: KnowledgeBaseDocument
  chunk_count?: number
  message?: string
  error_code?: string
  run_id?: string
  agent_run_id?: string
  agent_status?: string
}

export interface KnowledgeBaseChunk {
  chunk_key?: string
  enabled?: boolean
  document_version?: number
  text?: string
  source?: string
  score?: number
  chunk_index?: number
  char_start?: number
  char_end?: number
  metadata?: Record<string, unknown>
}

export interface KnowledgeBaseCitation {
  dataset_id?: string
  index?: number
  source?: string
  text?: string
  chunk_index?: number
  score?: number
  char_range?: number[]
  source_url?: string
  page?: number | null
  document_id?: string
}

export interface KnowledgeBaseQueryPayload {
  datasetId?: string
  query: string
  topK?: number
  includeAnswer?: boolean
  tenantId?: string
  version?: string
  metadataFilter?: Record<string, unknown>
  rerank?: boolean
  retrievalMode?: 'hybrid' | 'vector' | 'keyword'
  expandSection?: boolean
  mmrLambda?: number
}

export interface KnowledgeBaseMultiQueryPayload extends KnowledgeBaseQueryPayload {
  datasetIds: string[]
}

export interface KnowledgeStreamHandlers {
  onMeta?: (data: Record<string, unknown>) => void
  onDelta?: (text: string) => void
  onDone?: (data: Record<string, unknown>) => void
}

export interface KnowledgeQueryGap {
  query?: string
  count?: number
  last_at?: string
  created_at?: string
}

export interface KnowledgeQueryGapResponse {
  success: boolean
  dataset_id?: string
  gaps?: KnowledgeQueryGap[]
  total?: number
  removed?: number
  message?: string
}

export interface KnowledgeApiKey {
  token_id?: string
  dataset_id?: string
  label?: string
  prefix?: string
  created_at?: string
  last_used_at?: string
  revoked_at?: string
}

export interface KnowledgeApiKeyListResponse {
  success: boolean
  dataset_id?: string
  keys?: KnowledgeApiKey[]
  total?: number
  message?: string
}

export interface KnowledgeApiKeyCreateResponse extends KnowledgeApiKeyListResponse {
  key?: string
}

export interface KnowledgeSynonymsResponse {
  success: boolean
  dataset_id?: string
  synonyms?: Record<string, string[]>
  count?: number
  message?: string
}

export interface KnowledgeQaPair {
  qa_id?: string
  question: string
  answer: string
}

export interface KnowledgeQaPairsResponse {
  success: boolean
  dataset_id?: string
  pairs?: KnowledgeQaPair[]
  count?: number
  total?: number
  removed?: number
  message?: string
}

export interface KnowledgeFeedbackPayload {
  datasetId?: string
  rating: 'up' | 'down'
  query?: string
  answer?: string
  comment?: string
  citations?: KnowledgeBaseCitation[]
}

export interface KnowledgeFeedbackRecord {
  feedback_id?: string
  dataset_id?: string
  rating?: string
  query?: string
  answer?: string
  comment?: string
  created_at?: string
}

export interface KnowledgeFeedbackResponse {
  success: boolean
  dataset_id?: string
  feedback?: KnowledgeFeedbackRecord
  message?: string
}

export interface KnowledgeFeedbackSummary {
  success: boolean
  dataset_id?: string
  total?: number
  up?: number
  down?: number
  satisfaction?: number | null
  latest?: KnowledgeFeedbackRecord[]
}

function knowledgeQueryBody(payload: KnowledgeBaseQueryPayload): Record<string, unknown> {
  return {
    query: payload.query,
    top_k: payload.topK || 5,
    include_answer: payload.includeAnswer !== false,
    tenant_id: payload.tenantId || '',
    version: payload.version || '',
    metadata_filter: payload.metadataFilter || {},
    rerank: payload.rerank === true,
    retrieval_mode: payload.retrievalMode || 'hybrid',
    expand_section: payload.expandSection === true,
    mmr_lambda: Math.max(0, Math.min(Number(payload.mmrLambda) || 0, 1)),
  }
}

export interface KnowledgeBaseQueryResponse {
  success: boolean
  dataset_id: string
  query?: string
  answer?: string
  raw?: string
  chunks: KnowledgeBaseChunk[]
  /** Repeated references in answer order. Offset counts Unicode code points in answer. */
  answer_citation_occurrences?: { index: number; offset: number }[]
  citations?: KnowledgeBaseCitation[]
  tenant_id?: string
  version?: string
  metadata_filter?: Record<string, unknown>
  vector_backend_used?: boolean
  /** SSE meta publishes this at the top level; synchronous queries use index. */
  vector_retrieval_incomplete?: boolean
  index?: Record<string, unknown>
  grounding?: number
  min_relevance?: number
  answer_grounded?: boolean
  no_answer?: boolean
  message?: string
  error_code?: string
  run_id?: string
  agent_run_id?: string
  agent_status?: string
  persy_memory?: {
    available: boolean
    count: number
    retriever?: string
    error_code?: string
  }
}

export interface KnowledgeBaseChunkListResponse {
  can_manage_chunks?: boolean
  success: boolean
  dataset_id?: string
  document_id?: string
  total?: number
  offset?: number
  limit?: number
  chunks: KnowledgeBaseChunk[]
  message?: string
  error_code?: string
}

export interface PersyMemoryEntity {
  name?: string
  type?: string
  role?: string
  entity_id?: string
}

export interface PersyMemoryValue {
  subject?: string
  predicate?: string
  object?: string
  statement?: string
  entities?: PersyMemoryEntity[]
  relation_cardinality?: 'one' | 'many'
  relation_validity?: { effective_from?: string; effective_until?: string }
  [key: string]: unknown
}

export interface PersyMemoryRecord {
  memory_id: string
  memory_type: 'preference' | 'entity' | 'episodic' | string
  key?: string
  value?: PersyMemoryValue | unknown
  statement: string
  status: 'pending' | 'active' | 'rejected' | 'deleted' | string
  scope: 'user' | 'tenant' | string
  confidence?: number
  strength?: number
  score?: number
  source?: string
  source_policy?: string
  source_trust?: string
  requires_user_confirmation?: boolean
  eligible_for_planner?: boolean
  evidence?: Array<Record<string, unknown>>
  created_at?: string
  updated_at?: string
  confirmed_at?: string
  last_recalled_at?: string
  recall_count?: number
  correction_count?: number
  revision?: number
  recorded_at_utc?: string
  historical?: boolean
  recorded_from?: string
  recorded_until?: string | null
  relation_path?: Array<Record<string, unknown>>
}

export interface PersyMemoryListResponse {
  success: boolean
  memories: PersyMemoryRecord[]
  summary?: {
    total?: number
    active?: number
    pending?: number
    returned?: number
  }
  message?: string
  error_code?: string
}

export interface PersyMemoryQueryResponse extends PersyMemoryListResponse {
  query?: string
  chunks: KnowledgeBaseChunk[]
  retriever?: string
  as_of?: string | null
  effective_at?: string | null
  relation_conflicts?: Array<Record<string, unknown>>
  relation_conflict_count?: number
  revalidation_dropped?: number
  historical_review_only?: boolean
  temporal_unavailable_count?: number
  coverage_complete?: boolean
  relation_traversal_truncated?: boolean
}

export interface PersyMemoryMutationResponse {
  success: boolean
  memory?: PersyMemoryRecord
  message?: string
  error_code?: string
  required_permission?: string
}

export function normalizeKnowledgeDatasetId(datasetId?: string): string {
  return String(datasetId || PERSY_KNOWLEDGE_DATASET_ID).trim() || PERSY_KNOWLEDGE_DATASET_ID
}

function datasetPath(datasetId: string, suffix: string): string {
  return `/api/knowledge/v1/datasets/${encodeURIComponent(normalizeKnowledgeDatasetId(datasetId))}${suffix}`
}

export interface KnowledgeDocumentDirectory {
  success: boolean
  message?: string
  error_code?: string
  dataset_id: string
  documents: KnowledgeBaseDocument[]
  total: number
  offset: number
  limit: number
  has_more: boolean
}

export const knowledgeBaseApi = {
  health(): Promise<KnowledgeRuntimeHealth> {
    return api.get<KnowledgeRuntimeHealth>('/api/knowledge/v1/health')
  },

  listDatasets(options: { includeDocuments?: boolean } = {}): Promise<{
    success: boolean
    datasets?: Record<string, KnowledgeBaseStatus>
    dataset_count?: number
    document_count?: number
    chunk_count?: number
  }> {
    return api.get(options.includeDocuments === false ? '/api/knowledge/v1/datasets?include_documents=false' : '/api/knowledge/v1/datasets')
  },

  omniscient(options: { includeDocuments?: boolean } = {}): Promise<KnowledgeOmniscientOverview> {
    return api.get<KnowledgeOmniscientOverview>(options.includeDocuments === false ? '/api/knowledge/v1/omniscient?include_documents=false' : '/api/knowledge/v1/omniscient')
  },

  async omniscientQuery(payload: {
    query: string
    topK?: number
  }): Promise<KnowledgeBaseQueryResponse & { omniscient?: boolean; dataset_hits?: number }> {
    await primeCsrfCookie()
    return api.post('/api/knowledge/v1/omniscient/query', {
      query: payload.query,
      top_k: payload.topK || 8,
      include_citations: true,
    })
  },

  status(datasetId = PERSY_KNOWLEDGE_DATASET_ID, options: { includeDocuments?: boolean } = {}): Promise<KnowledgeBaseStatus> {
    const includeDocuments = options.includeDocuments !== false
    const suffix = includeDocuments ? '/status' : '/status?include_documents=false'
    return api.get<KnowledgeBaseStatus>(datasetPath(datasetId, suffix))
  },

  documentDirectory(datasetId: string, options: { offset?: number; limit?: number; query?: string; tag?: string } = {}): Promise<KnowledgeDocumentDirectory> {
    const params = new URLSearchParams({ offset: String(options.offset ?? 0), limit: String(options.limit ?? 50) })
    if (options.query) params.set('query', options.query)
    if (options.tag) params.set('tag', options.tag)
    return api.get<KnowledgeDocumentDirectory>(datasetPath(datasetId, `/documents?${params}`))
  },

  async diffVersions(
    datasetId: string,
    payload: { leftVersion?: string; rightVersion?: string; tenantId?: string } = {},
  ): Promise<Record<string, unknown>> {
    await primeCsrfCookie()
    return api.post(datasetPath(datasetId, '/versions/diff'), {
      left_version: payload.leftVersion || '',
      right_version: payload.rightVersion || '',
      tenant_id: payload.tenantId || '',
    })
  },

  async rollbackVersion(datasetId: string, payload: { version: string; tenantId?: string }): Promise<Record<string, unknown>> {
    await primeCsrfCookie()
    return api.post(datasetPath(datasetId, '/versions/rollback'), {
      version: payload.version,
      tenant_id: payload.tenantId || '',
    })
  },

  async rebuildIndex(datasetId: string, payload: { tenantId?: string } = {}): Promise<Record<string, unknown>> {
    await primeCsrfCookie()
    return api.post(datasetPath(datasetId, '/index/rebuild'), {
      tenant_id: payload.tenantId || '',
    })
  },

  graph(datasetId = PERSY_KNOWLEDGE_DATASET_ID, limit = 80): Promise<KnowledgeGraphResponse> {
    const boundedLimit = Math.max(20, Math.min(Number(limit) || 80, 160))
    return api.get<KnowledgeGraphResponse>(datasetPath(datasetId, `/graph?limit=${boundedLimit}`))
  },

  async ingestDocument(payload: KnowledgeBaseIngestPayload): Promise<KnowledgeBaseIngestResponse> {
    await primeCsrfCookie()
    return api.post<KnowledgeBaseIngestResponse>(datasetPath(payload.datasetId || PERSY_KNOWLEDGE_DATASET_ID, '/documents'), {
      source: payload.source,
      text: payload.text,
      document_id: payload.documentId || '',
      tenant_id: payload.tenantId || '',
      version: payload.version || '',
      version_label: payload.versionLabel || '',
      chunk_strategy: 'semantic',
      metadata: payload.metadata || {},
    })
  },

  async uploadDocument(payload: KnowledgeBaseUploadPayload): Promise<KnowledgeBaseIngestResponse> {
    await primeCsrfCookie()
    const form = new FormData()
    form.append('file', payload.file)
    form.append('source', payload.source || payload.file.name)
    form.append('tenant_id', payload.tenantId || '')
    form.append('version', payload.version || '')
    form.append('version_label', payload.versionLabel || '')
    form.append('chunk_strategy', 'semantic')
    return api.post<KnowledgeBaseIngestResponse>(datasetPath(payload.datasetId || PERSY_KNOWLEDGE_DATASET_ID, '/documents/upload'), form)
  },

  async query(payload: KnowledgeBaseQueryPayload): Promise<KnowledgeBaseQueryResponse> {
    await primeCsrfCookie()
    return api.post<KnowledgeBaseQueryResponse>(
      datasetPath(payload.datasetId || PERSY_KNOWLEDGE_DATASET_ID, '/query'),
      knowledgeQueryBody(payload),
    )
  },

  async multiQuery(payload: KnowledgeBaseMultiQueryPayload): Promise<KnowledgeBaseQueryResponse> {
    await primeCsrfCookie()
    const datasetIds = Array.from(
      new Set((payload.datasetIds || []).map((id) => id.trim()).filter(Boolean)),
    )
    return api.post<KnowledgeBaseQueryResponse>('/api/knowledge/v1/datasets/multi-query', {
      ...knowledgeQueryBody(payload),
      dataset_ids: datasetIds,
    })
  },

  async queryStream(
    payload: KnowledgeBaseQueryPayload,
    handlers: KnowledgeStreamHandlers = {},
    signal?: AbortSignal,
  ): Promise<void> {
    await primeCsrfCookie()
    const headers: Record<string, string> = { 'Content-Type': 'application/json' }
    if (shouldAttachCsrfHeader('POST', headers)) {
      const token = readCsrfTokenFromCookie()
      if (token) headers['X-CSRF-Token'] = token
    }
    const response = await fetch(
      buildFullApiUrl(datasetPath(payload.datasetId || PERSY_KNOWLEDGE_DATASET_ID, '/query/stream')),
      {
        method: 'POST',
        credentials: 'include',
        headers,
        body: JSON.stringify(knowledgeQueryBody(payload)),
        signal,
      },
    )
    if (!response.ok || !response.body) {
      throw new Error(`stream failed: ${response.status}`)
    }
    const reader = response.body.getReader()
    const decoder = new TextDecoder()
    let buffer = ''
    let terminal: Record<string, unknown> | null = null
    const dispatch = (block: string) => {
      const event = /^event:\s*(.+)$/m.exec(block)?.[1]?.trim() || 'message'
      if (!['meta', 'delta', 'done', 'error'].includes(event)) return
      if (terminal !== null) throw new Error('stream event after done')
      const dataLine = /^data:\s*(.+)$/m.exec(block)?.[1] || ''
      let decoded: unknown
      try {
        decoded = JSON.parse(dataLine)
      } catch {
        throw new Error(`invalid stream ${event} data`)
      }
      if (!decoded || typeof decoded !== 'object' || Array.isArray(decoded)) {
        throw new Error(`invalid stream ${event} data`)
      }
      const data = decoded as Record<string, unknown>
      if (event === 'meta') handlers.onMeta?.(data)
      else if (event === 'delta') handlers.onDelta?.(String(data.text || ''))
      else if (event === 'done') {
        if ((data.success !== undefined && typeof data.success !== 'boolean') ||
            (data.success !== false && typeof data.answer !== 'string')) {
          throw new Error('invalid stream done receipt')
        }
        terminal = data
      } else if (event === 'error') {
        throw new Error(String(data.message || 'stream error'))
      }
    }
    while (true) {
      const { done, value } = await reader.read()
      if (done) break
      buffer += decoder.decode(value, { stream: true })
      let boundary = buffer.indexOf('\n\n')
      while (boundary >= 0) {
        const block = buffer.slice(0, boundary)
        buffer = buffer.slice(boundary + 2)
        if (block.trim()) dispatch(block)
        boundary = buffer.indexOf('\n\n')
      }
    }
    buffer += decoder.decode()
    if (buffer.trim()) dispatch(buffer)
    if (terminal === null) throw new Error('stream ended before done')
    // Do not publish a terminal receipt until the entire stream is validated.
    handlers.onDone?.(terminal)
  },

  async submitFeedback(payload: KnowledgeFeedbackPayload, signal?: AbortSignal): Promise<KnowledgeFeedbackResponse> {
    await primeCsrfCookie({ signal })
    signal?.throwIfAborted()
    return api.post<KnowledgeFeedbackResponse>(
      datasetPath(payload.datasetId || PERSY_KNOWLEDGE_DATASET_ID, '/feedback'),
      {
        rating: payload.rating,
        query: payload.query || '',
        answer: payload.answer || '',
        comment: payload.comment || '',
        citations: payload.citations || [],
      },
      { signal },
    )
  },

  feedbackSummary(datasetId = PERSY_KNOWLEDGE_DATASET_ID, limit = 20): Promise<KnowledgeFeedbackSummary> {
    const bounded = Math.max(1, Math.min(Number(limit) || 20, 100))
    return api.get<KnowledgeFeedbackSummary>(datasetPath(datasetId, `/feedback?limit=${bounded}`))
  },

  queryGaps(
    datasetId = PERSY_KNOWLEDGE_DATASET_ID,
    limit = 20,
  ): Promise<KnowledgeQueryGapResponse> {
    const bounded = Math.max(1, Math.min(Number(limit) || 20, 100))
    return api.get<KnowledgeQueryGapResponse>(
      datasetPath(datasetId, `/query-gaps?limit=${bounded}`),
    )
  },

  async clearQueryGaps(datasetId = PERSY_KNOWLEDGE_DATASET_ID): Promise<KnowledgeQueryGapResponse> {
    await primeCsrfCookie()
    return api.delete<KnowledgeQueryGapResponse>(datasetPath(datasetId, '/query-gaps'))
  },

  listApiKeys(
    datasetId = PERSY_KNOWLEDGE_DATASET_ID,
  ): Promise<KnowledgeApiKeyListResponse> {
    return api.get<KnowledgeApiKeyListResponse>(datasetPath(datasetId, '/api-keys'))
  },

  async createApiKey(
    datasetId: string,
    label = '',
  ): Promise<KnowledgeApiKeyCreateResponse> {
    await primeCsrfCookie()
    return api.post<KnowledgeApiKeyCreateResponse>(datasetPath(datasetId, '/api-keys'), {
      label,
    })
  },

  async revokeApiKey(
    datasetId: string,
    tokenId: string,
  ): Promise<Record<string, unknown>> {
    await primeCsrfCookie()
    return api.delete<Record<string, unknown>>(
      datasetPath(datasetId, `/api-keys/${encodeURIComponent(tokenId)}`),
    )
  },

  exportDataset(datasetId = PERSY_KNOWLEDGE_DATASET_ID): Promise<Record<string, unknown>> {
    return api.get<Record<string, unknown>>(datasetPath(datasetId, '/export'))
  },

  async importDataset(
    datasetId: string,
    payload: Record<string, unknown>,
    overwrite = false,
  ): Promise<Record<string, unknown>> {
    await primeCsrfCookie()
    return api.post<Record<string, unknown>>(datasetPath(datasetId, '/import'), {
      payload,
      overwrite,
    })
  },

  synonyms(datasetId = PERSY_KNOWLEDGE_DATASET_ID): Promise<KnowledgeSynonymsResponse> {
    return api.get<KnowledgeSynonymsResponse>(datasetPath(datasetId, '/synonyms'))
  },

  async saveSynonyms(
    datasetId: string,
    synonyms: Record<string, string[]>,
  ): Promise<KnowledgeSynonymsResponse> {
    await primeCsrfCookie()
    return api.put<KnowledgeSynonymsResponse>(datasetPath(datasetId, '/synonyms'), { synonyms })
  },

  qaPairs(datasetId = PERSY_KNOWLEDGE_DATASET_ID): Promise<KnowledgeQaPairsResponse> {
    return api.get<KnowledgeQaPairsResponse>(datasetPath(datasetId, '/qa-pairs'))
  },

  async saveQaPairs(
    datasetId: string,
    pairs: KnowledgeQaPair[] | string,
    replace = true,
  ): Promise<KnowledgeQaPairsResponse> {
    await primeCsrfCookie()
    return api.put<KnowledgeQaPairsResponse>(datasetPath(datasetId, '/qa-pairs'), {
      pairs,
      replace,
    })
  },

  async clearQaPairs(datasetId = PERSY_KNOWLEDGE_DATASET_ID): Promise<KnowledgeQaPairsResponse> {
    await primeCsrfCookie()
    return api.delete<KnowledgeQaPairsResponse>(datasetPath(datasetId, '/qa-pairs'))
  },

  memories(
    datasetId = PERSY_KNOWLEDGE_DATASET_ID,
    filters: { status?: string; memoryType?: string; limit?: number } = {},
  ): Promise<PersyMemoryListResponse> {
    const params = new URLSearchParams()
    if (filters.status) params.set('status', filters.status)
    if (filters.memoryType) params.set('memory_type', filters.memoryType)
    params.set('limit', String(Math.max(1, Math.min(Number(filters.limit) || 200, 1000))))
    return api.get<PersyMemoryListResponse>(datasetPath(datasetId, `/memories?${params.toString()}`))
  },

  async queryMemories(
    payload: Pick<KnowledgeBaseQueryPayload, 'datasetId' | 'query' | 'topK'> & {
      reinforce?: boolean
      maxHops?: number
      asOf?: string
      effectiveAt?: string
    },
  ): Promise<PersyMemoryQueryResponse> {
    await primeCsrfCookie()
    return api.post<PersyMemoryQueryResponse>(datasetPath(payload.datasetId || PERSY_KNOWLEDGE_DATASET_ID, '/memories/query'), {
      query: payload.query,
      top_k: Math.max(1, Math.min(Number(payload.topK) || 5, 20)),
      reinforce: payload.reinforce !== false,
      ...(payload.maxHops === undefined ? {} : { max_hops: payload.maxHops }),
      ...(payload.asOf === undefined ? {} : { as_of: payload.asOf }),
      ...(payload.effectiveAt === undefined ? {} : { effective_at: payload.effectiveAt }),
    })
  },

  async confirmMemory(datasetId: string, memoryId: string, correction: Record<string, unknown> = {}): Promise<PersyMemoryMutationResponse> {
    await primeCsrfCookie()
    return api.post<PersyMemoryMutationResponse>(datasetPath(datasetId, `/memories/${encodeURIComponent(memoryId)}/confirm`), correction)
  },

  async rejectMemory(datasetId: string, memoryId: string, reason = ''): Promise<PersyMemoryMutationResponse> {
    await primeCsrfCookie()
    return api.post<PersyMemoryMutationResponse>(datasetPath(datasetId, `/memories/${encodeURIComponent(memoryId)}/reject`), { reason })
  },

  async updateMemory(datasetId: string, memoryId: string, patch: Record<string, unknown>): Promise<PersyMemoryMutationResponse> {
    await primeCsrfCookie()
    return api.patch<PersyMemoryMutationResponse>(datasetPath(datasetId, `/memories/${encodeURIComponent(memoryId)}`), patch)
  },

  async deleteMemory(datasetId: string, memoryId: string, reason = ''): Promise<PersyMemoryMutationResponse> {
    await primeCsrfCookie()
    const query = reason ? `?reason=${encodeURIComponent(reason)}` : ''
    return api.delete<PersyMemoryMutationResponse>(datasetPath(datasetId, `/memories/${encodeURIComponent(memoryId)}${query}`))
  },

  async deleteDocument(datasetId: string, documentId: string): Promise<KnowledgeBaseStatus> {
    await primeCsrfCookie()
    return api.delete<KnowledgeBaseStatus>(datasetPath(datasetId, `/documents/${encodeURIComponent(documentId)}`))
  },

  async setChunkEnabled(datasetId: string, documentId: string, chunkKey: string, version: number, enabled: boolean) {
    await primeCsrfCookie()
    return api.patch<{ success: boolean; enabled?: boolean; error_code?: string }>(
      datasetPath(datasetId, `/documents/${encodeURIComponent(documentId)}/chunks/${encodeURIComponent(chunkKey)}`),
      { version, enabled },
    )
  },

  documentChunks(
    datasetId: string,
    documentId: string,
    options: { offset?: number; limit?: number } = {},
  ): Promise<KnowledgeBaseChunkListResponse> {
    const offset = Math.max(0, Number(options.offset) || 0)
    const limit = Math.max(1, Math.min(Number(options.limit) || 50, 200))
    const query = `?offset=${offset}&limit=${limit}`
    return api.get<KnowledgeBaseChunkListResponse>(
      datasetPath(datasetId, `/documents/${encodeURIComponent(documentId)}/chunks${query}`),
    )
  },
}

export default knowledgeBaseApi
