import { defineComponent } from 'vue'
import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia } from 'pinia'
import PersyKnowledgeView from './PersyKnowledgeView.vue'

const mocks = vi.hoisted(() => ({
  status: vi.fn(),
  graph: vi.fn(),
  memories: vi.fn(),
  omniscient: vi.fn(),
  listDatasets: vi.fn(),
  query: vi.fn(),
  queryMemories: vi.fn(),
  confirmMemory: vi.fn(),
  rejectMemory: vi.fn(),
  updateMemory: vi.fn(),
  deleteMemory: vi.fn(),
  deleteDocument: vi.fn(),
  documentChunks: vi.fn(),
  documentDirectory: vi.fn(),
  ingestDocument: vi.fn(),
  uploadDocument: vi.fn(),
  rebuildIndex: vi.fn(),
  synonyms: vi.fn(),
  saveSynonyms: vi.fn(),
  qaPairs: vi.fn(),
  saveQaPairs: vi.fn(),
  queryGaps: vi.fn(),
  clearQueryGaps: vi.fn(),
  listApiKeys: vi.fn(),
  createApiKey: vi.fn(),
  revokeApiKey: vi.fn(),
  resetGraphView: vi.fn(),
}))

vi.mock('@/api/knowledgeBase', () => ({
  PERSY_KNOWLEDGE_DATASET_ID: 'persy-knowledge',
  normalizeKnowledgeDatasetId: (value?: string) => value?.trim() || 'persy-knowledge',
  knowledgeBaseApi: mocks,
}))

vi.mock('@/utils/adminConsoleUrl', () => ({
  isAdminConsoleSpa: vi.fn(() => false),
}))

vi.mock('@/components/persy/PersyKnowledgeGraph.vue', () => ({
  default: defineComponent({
    name: 'PersyKnowledgeGraphStub',
    props: ['graph', 'selectedNodeId', 'recall', 'loading'],
    emits: ['selectNode', 'onboardingAction'],
    expose: ['resetView'],
    template: '<div data-testid="graph-stub"></div>',
    methods: { resetView: () => mocks.resetGraphView() },
  }),
}))

const pendingMemory = {
  memory_id: 'mem-1',
  memory_type: 'preference',
  key: '用户.偏好',
  value: {
    subject: '用户',
    predicate: '偏好',
    object: '下午沟通',
    statement: '用户的偏好是下午沟通',
    entities: [],
  },
  statement: '用户的偏好是下午沟通',
  status: 'pending',
  scope: 'user',
  confidence: 0.94,
  strength: 0.72,
  source: 'chat_trace',
  evidence: [{ source: 'chat', session_id: 'session-1' }],
  updated_at: '2026-07-15T10:00:00Z',
}

const wrappers: ReturnType<typeof mount>[] = []
async function mountKnowledge(space?: 'user-memory') {
  const wrapper = mount(PersyKnowledgeView, {
    props: { space },
    global: {
      plugins: [createPinia()],
      stubs: { PersyUserMemory: { template: '<section aria-label="用户记忆"></section>' } },
    },
  })
  wrappers.push(wrapper)
  await flushPromises()
  return wrapper
}
async function clickLabel(wrapper: ReturnType<typeof mount>, selector: string, text: string) {
  const button = wrapper.findAll(selector).find((item) => item.text().includes(text))
  expect(button, text).toBeTruthy()
  await button!.trigger('click')
  await flushPromises()
}
afterEach(() => {
  wrappers.splice(0).forEach((wrapper) => wrapper.unmount())
  vi.restoreAllMocks()
})

describe('PersyKnowledgeView', () => {
  beforeEach(async () => {
    vi.clearAllMocks()
    const { isAdminConsoleSpa } = await import('@/utils/adminConsoleUrl')
    vi.mocked(isAdminConsoleSpa).mockReturnValue(false)
    mocks.listDatasets.mockResolvedValue({
      success: true,
      datasets: { 'persy-knowledge': { document_count: 1, chunk_count: 1 } },
    })
    mocks.omniscient.mockResolvedValue({
      success: true,
      document_count: 0,
      chunk_count: 0,
      dataset_count: 1,
      recommended_dataset_id: 'persy-knowledge',
      datasets: { 'persy-knowledge': { document_count: 0, chunk_count: 0 } },
    })
    mocks.status.mockResolvedValue({
      success: true,
      dataset_id: 'persy-knowledge',
      document_count: 1,
      chunk_count: 1,
      documents: [],
      index: { semantic_embedding_available: false },
    })
    mocks.documentDirectory.mockResolvedValue({ success: true, dataset_id: "persy-knowledge", documents: [], total: 0, offset: 0, limit: 50, has_more: false })
    mocks.graph.mockResolvedValue({
      success: true,
      dataset_id: 'persy-knowledge',
      nodes: [
        { id: 'persy:persy-knowledge', label: 'Persy', type: 'core' },
        {
          id: 'memory:mem-1',
          label: pendingMemory.statement,
          type: 'memory',
          summary: pendingMemory.statement,
          metadata: { memory_id: 'mem-1', status: 'pending', scope: 'user' },
        },
      ],
      edges: [],
    })
    mocks.memories.mockResolvedValue({ success: true, memories: [pendingMemory] })
    mocks.confirmMemory.mockResolvedValue({
      success: true,
      memory: { ...pendingMemory, status: 'active' },
    })
    for (const action of ['rejectMemory', 'updateMemory', 'deleteMemory', 'deleteDocument', 'rebuildIndex'] as const) mocks[action].mockResolvedValue({ success: true })
    mocks.documentChunks.mockResolvedValue({
      success: true,
      total: 1,
      chunks: [{ text: '续约需要财务审批。', chunk_index: 0 }],
    })
    mocks.ingestDocument.mockResolvedValue({ success: true, chunk_count: 2 })
    mocks.query.mockResolvedValue({
      success: true,
      dataset_id: 'persy-knowledge',
      answer: '下午联系，并遵循续约制度。',
      chunks: [
        {
          text: pendingMemory.statement,
          source: '对话记忆',
          score: 0.96,
          metadata: { memory_id: 'mem-1' },
        },
        {
          text: '续约需要财务审批。',
          source: '续约制度.md',
          score: 0.82,
          chunk_index: 0,
          metadata: { document_id: 'doc-1' },
        },
      ],
      persy_memory: {
        available: true,
        count: 1,
        retriever: 'persy_memory_lexical_strength_v1',
      },
    })
    mocks.queryMemories.mockResolvedValue({
      success: true,
      memories: [],
      chunks: [
        {
          text: pendingMemory.statement,
          source: '对话记忆',
          score: 0.96,
          metadata: { memory_id: 'mem-1' },
        },
      ],
    })
  })

  it('shows pending memories and confirms them from the governance list', async () => {
    const wrapper = await mountKnowledge()

    const memoryTab = wrapper.findAll('.view-switch button').find((button) => button.text().includes('记忆'))
    expect(memoryTab).toBeTruthy()
    await memoryTab!.trigger('click')

    expect(wrapper.text()).toContain('用户的偏好是下午沟通')
    expect(wrapper.text()).toContain('待确认')
    await wrapper.get('button[aria-label="确认记忆"]').trigger('click')
    await flushPromises()

    expect(mocks.confirmMemory).toHaveBeenCalledWith('persy-knowledge', 'mem-1')
  })

  it('merges governed memory and document evidence in one recall trace', async () => {
    const wrapper = await mountKnowledge()

    await wrapper.get('input[aria-label="向 Persy 提问"]').setValue('什么时候联系并如何续约？')
    await wrapper.get('form.ask-dock').trigger('submit')
    await flushPromises()

    expect(mocks.query).toHaveBeenCalledOnce()
    expect(mocks.queryMemories).not.toHaveBeenCalled()
    const evidence = wrapper.findAll('.evidence-list article')
    expect(evidence).toHaveLength(2)
    expect(evidence[0].text()).toContain('M1')
    expect(wrapper.text()).toContain('下午联系，并遵循续约制度。')
  })

  it.each([true, false])('shows progress immediately and guides an empty result (empty space: %s)', async (empty) => {
    if (empty) {
      mocks.status.mockResolvedValue({ success: true, document_count: 0, chunk_count: 0, documents: [] })
      mocks.memories.mockResolvedValue({ success: true, memories: [] })
    }
    let finish!: (value: unknown) => void
    mocks.query.mockReturnValue(new Promise((resolve) => { finish = resolve }))
    const wrapper = await mountKnowledge()
    await wrapper.get('input[aria-label="向 Persy 提问"]').setValue('合成知识查询')
    await wrapper.get('.ask-dock').trigger('submit')
    expect(wrapper.get('.ask-dock__status').text()).toContain('正在检索知识')
    expect(wrapper.get('.ask-dock').attributes('aria-busy')).toBe('true')
    expect(wrapper.get('.ask-dock button').attributes('disabled')).toBeDefined()
    await wrapper.get('.ask-dock').trigger('submit')
    expect(mocks.query).toHaveBeenCalledOnce()

    finish({ success: true, chunks: [], persy_memory: { available: true, count: 0 } })
    await flushPromises()
    expect(wrapper.find('.ask-dock__status').exists()).toBe(false)
    expect(wrapper.get('.ask-dock button').attributes('disabled')).toBeUndefined()
    expect(wrapper.get('.recall-empty').text()).toContain(empty ? '暂无可检索资料' : '未检索到相关知识')
    await wrapper.get('.recall-panel .secondary-button').trigger('click')
    expect(wrapper.find('[role="dialog"]').exists()).toBe(true)
  })

  it('shows a failed query separately from no matches and retains the question for retry', async () => {
    mocks.query.mockRejectedValueOnce(new Error('服务不可达'))
    mocks.queryMemories.mockResolvedValue({ success: true, chunks: [] })
    const wrapper = await mountKnowledge()
    const input = wrapper.get('input[aria-label="向 Persy 提问"]')
    await input.setValue('合成知识查询')
    await wrapper.get('.ask-dock').trigger('submit')
    await flushPromises()
    expect(wrapper.get('.ask-dock__error').text()).toContain('知识检索失败：服务不可达')
    expect(wrapper.find('.recall-empty').exists()).toBe(false)
    expect(wrapper.find('.ask-dock__status').exists()).toBe(false)
    expect(wrapper.get('.ask-dock button').attributes('disabled')).toBeUndefined()
    expect((input.element as HTMLInputElement).value).toBe('合成知识查询')
    await wrapper.get('.ask-dock').trigger('submit')
    await flushPromises()
    expect(wrapper.find('.ask-dock__error').exists()).toBe(false)
    expect(wrapper.findAll('.evidence-list article')).toHaveLength(2)
  })

  it('shows the grounding badge when evidence is insufficient', async () => {
    mocks.query.mockResolvedValueOnce({
      success: true,
      dataset_id: 'persy-knowledge',
      query: '今天天气怎么样',
      answer: '知识库中没有找到与该问题足够相关的内容，请补充资料或换个问法。',
      answer_grounded: false,
      grounding: 0.05,
      min_relevance: 0.1,
      no_answer: true,
      chunks: [],
    })
    mocks.queryMemories.mockResolvedValue({ success: true, chunks: [] })
    const wrapper = await mountKnowledge()
    await wrapper.get('input[aria-label="向 Persy 提问"]').setValue('今天天气怎么样')
    await wrapper.get('.ask-dock').trigger('submit')
    await flushPromises()

    expect(wrapper.get('.recall-grounding').text()).toContain('未命中足够证据')
    expect(wrapper.get('.recall-grounding').classes()).toContain('is-weak')
  })

  it('edits and saves dataset synonyms from the ask dock', async () => {
    mocks.synonyms.mockResolvedValue({
      success: true,
      synonyms: { 退款: ['退货'] },
    })
    mocks.saveSynonyms.mockResolvedValue({ success: true, count: 2 })
    const wrapper = await mountKnowledge()

    await wrapper.get('.ask-dock__term').trigger('click')
    await flushPromises()
    const editor = wrapper.get('textarea[aria-label="术语表"]')
    expect((editor.element as HTMLTextAreaElement).value).toBe('退款=退货')
    await editor.setValue('退款=退货,退钱')
    await clickLabel(wrapper, '.ask-dock__synonym-actions button', '保存术语')

    expect(mocks.synonyms).toHaveBeenCalledWith('persy-knowledge')
    expect(mocks.saveSynonyms).toHaveBeenCalledWith('persy-knowledge', {
      退款: ['退货', '退钱'],
    })
    expect(wrapper.get('.ask-dock__synonym-actions').text()).toContain('已保存 2 组术语')
  })

  it('imports and saves question answer pairs from the ask dock', async () => {
    mocks.qaPairs.mockResolvedValue({
      success: true,
      pairs: [{ qa_id: 'qa_1', question: '退款多久到账？', answer: '1-3 个工作日' }],
      total: 1,
    })
    mocks.saveQaPairs.mockResolvedValue({
      success: true,
      pairs: [
        { qa_id: 'qa_1', question: '退款多久到账？', answer: '1-3 个工作日' },
        { qa_id: 'qa_2', question: '如何开发票？', answer: '订单详情页申请' },
      ],
      total: 2,
    })
    const wrapper = await mountKnowledge()

    await wrapper.findAll('.ask-dock__term')[1].trigger('click')
    await flushPromises()
    const editor = wrapper.get('textarea[aria-label="问答对"]')
    expect(JSON.parse((editor.element as HTMLTextAreaElement).value)).toEqual([{ question: '退款多久到账？', answer: '1-3 个工作日' }])

    await editor.setValue('退款多久到账？\t1-3 个工作日\n如何开发票？\t订单详情页申请')
    await clickLabel(wrapper, '.ask-dock__synonym-actions button', '保存问答对')

    expect(mocks.qaPairs).toHaveBeenCalledWith('persy-knowledge')
    expect(mocks.saveQaPairs).toHaveBeenCalledWith(
      'persy-knowledge',
      '退款多久到账？\t1-3 个工作日\n如何开发票？\t订单详情页申请',
    )
    expect(wrapper.get('.ask-dock__synonym-actions').text()).toContain('已保存 2 组问答')
    expect(wrapper.get('.qa-pair-list').text()).toContain('如何开发票？')
  })

  it('saves existing FAQ delimiters and newlines without editing', async () => {
    const pair = { qa_id: 'qa_1', question: '订单,状态', answer: '仅管理员\t禁止外发\n禁止退款' }
    mocks.qaPairs.mockResolvedValue({ success: true, pairs: [pair], total: 1 })
    mocks.saveQaPairs.mockResolvedValue({ success: true, pairs: [pair], total: 1 })
    const wrapper = await mountKnowledge()
    await wrapper.findAll('.ask-dock__term')[1].trigger('click')
    await flushPromises()
    const editor = wrapper.get('textarea[aria-label="问答对"]')
    const draft = (editor.element as HTMLTextAreaElement).value
    expect(JSON.parse(draft)).toEqual([{ question: pair.question, answer: pair.answer }])
    await clickLabel(wrapper, '.ask-dock__synonym-actions button', '保存问答对')
    expect(mocks.saveQaPairs).toHaveBeenCalledWith('persy-knowledge', draft)
  })

  it('highlights matched query terms in evidence text', async () => {
    mocks.query.mockResolvedValueOnce({
      success: true,
      dataset_id: 'persy-knowledge',
      answer: '七天内可退款。',
      answer_grounded: true,
      grounding: 0.9,
      chunks: [
        {
          text: '退款政策：七天内可申请。',
          source: '退款.md',
          score: 0.9,
          metadata: { document_id: 'doc-1', highlights: [{ start: 0, end: 2 }] },
        },
      ],
    })
    mocks.queryMemories.mockResolvedValue({ success: true, chunks: [] })
    const wrapper = await mountKnowledge()
    await wrapper.get('input[aria-label="向 Persy 提问"]').setValue('退款')
    await wrapper.get('.ask-dock').trigger('submit')
    await flushPromises()

    expect(wrapper.get('.evidence-list mark').text()).toBe('退款')
    expect(wrapper.get('.evidence-list p').text()).toContain('退款政策：七天内可申请。')
  })

  it('creates and revokes an external read-only key from the ask dock', async () => {
    mocks.listApiKeys
      .mockResolvedValueOnce({ success: true, keys: [] })
      .mockResolvedValueOnce({
        success: true,
        keys: [{ token_id: 'key_1', label: '网站', prefix: 'kb_abc123', revoked_at: '' }],
      })
      .mockResolvedValueOnce({
        success: true,
        keys: [{ token_id: 'key_1', label: '网站', prefix: 'kb_abc123', revoked_at: '2026-11-18' }],
      })
    mocks.createApiKey.mockResolvedValue({ success: true, key: 'kb_secret', token_id: 'key_1' })
    mocks.revokeApiKey.mockResolvedValue({ success: true, revoked: true })
    const wrapper = await mountKnowledge()

    await clickLabel(wrapper, '.ask-dock__term', '分享')
    expect(mocks.listApiKeys).toHaveBeenCalledWith('persy-knowledge')
    await wrapper.get('input[aria-label="密钥用途"]').setValue('网站')
    await clickLabel(wrapper, '.api-key-row button', '生成只读密钥')

    expect(mocks.createApiKey).toHaveBeenCalledWith('persy-knowledge', '网站')
    expect(wrapper.get('.api-key-new').text()).toContain('kb_secret')

    await clickLabel(wrapper, '.api-key-list button', '回收')
    expect(mocks.revokeApiKey).toHaveBeenCalledWith('persy-knowledge', 'key_1')
    expect(wrapper.get('.api-key-list').text()).toContain('已回收')
  })

  it('opens a repeated inline reference in its own dataset and reports a revoked source', async () => {
    mocks.query.mockResolvedValueOnce({
      success: true, dataset_id: 'persy-knowledge', answer: '甲😀。', chunks: [],
      citations: [{ index: 2, dataset_id: 'source-kb', document_id: 'same-id', source: '条款' }],
      answer_citation_occurrences: [{ index: 2, offset: 2 }, { index: 2, offset: 2 }],
    })
    mocks.documentChunks.mockResolvedValueOnce({ success: false, chunks: [], message: '原文访问权限已撤销' })
    const wrapper = await mountKnowledge()
    await wrapper.get('input[aria-label="向 Persy 提问"]').setValue('续约流程')
    await wrapper.get('.ask-dock').trigger('submit')
    await flushPromises()
    const answer = wrapper.get('.recall-answer')
    expect(answer.text()).toBe('甲😀[2][2]。')
    await answer.findAll('button')[1].trigger('click')
    await flushPromises()
    expect(mocks.documentChunks).toHaveBeenCalledWith('source-kb', 'same-id', { limit: 50 })
    expect(wrapper.get('.chunk-panel').text()).toContain('原文访问权限已撤销')
  })

  it('opens the original document chunks from an evidence row', async () => {
    const wrapper = await mountKnowledge()
    await wrapper.get('input[aria-label="向 Persy 提问"]').setValue('续约流程')
    await wrapper.get('.ask-dock').trigger('submit')
    await flushPromises()

    await wrapper.get('.evidence-open').trigger('click')
    await flushPromises()

    expect(mocks.documentChunks).toHaveBeenCalledWith('persy-knowledge', 'doc-1', {
      limit: 50,
    })
    expect(wrapper.get('.chunk-panel').text()).toContain('续约需要财务审批。')
  })

  it('shows recorded knowledge gaps for an empty recall', async () => {
    mocks.query.mockResolvedValueOnce({
      success: true,
      dataset_id: 'persy-knowledge',
      answer: '',
      chunks: [],
    })
    mocks.queryMemories.mockResolvedValue({ success: true, chunks: [] })
    mocks.queryGaps.mockResolvedValue({
      success: true,
      total: 1,
      gaps: [{ query: '报价单模板', count: 2 }],
    })
    mocks.clearQueryGaps.mockResolvedValue({ success: true, removed: 1 })
    const wrapper = await mountKnowledge()
    await wrapper.get('input[aria-label="向 Persy 提问"]').setValue('报价单模板')
    await wrapper.get('.ask-dock').trigger('submit')
    await flushPromises()

    await clickLabel(wrapper, '.secondary-button', '查看知识缺口')
    expect(mocks.queryGaps).toHaveBeenCalledWith('persy-knowledge', 20)
    expect(wrapper.get('.gap-list').text()).toContain('报价单模板')
    expect(wrapper.get('.gap-list').text()).toContain('×2')

    await clickLabel(wrapper, '.gap-clear', '清空缺口')
    expect(mocks.clearQueryGaps).toHaveBeenCalledWith('persy-knowledge')
    expect(wrapper.find('.gap-list ol').exists()).toBe(false)
  })

  it('admin omniscient auto-switches to nonempty space and heals empty graph once', async () => {
    const { isAdminConsoleSpa } = await import('@/utils/adminConsoleUrl')
    vi.mocked(isAdminConsoleSpa).mockReturnValue(true)
    mocks.omniscient.mockResolvedValue({
      success: true,
      document_count: 496,
      chunk_count: 496,
      dataset_count: 2,
      recommended_dataset_id: 'user_tenant-a',
      datasets: {
        'persy-knowledge': { document_count: 0, chunk_count: 0 },
        'user_tenant-a': { document_count: 496, chunk_count: 496 },
      },
    })
    mocks.status
      .mockResolvedValueOnce({
        success: true,
        dataset_id: 'user_tenant-a',
        document_count: 0,
        chunk_count: 0,
        documents: [],
        index: { semantic_embedding_available: true },
      })
      .mockResolvedValueOnce({
        success: true,
        dataset_id: 'user_tenant-a',
        document_count: 496,
        chunk_count: 496,
        documents: [],
        index: { semantic_embedding_available: true },
      })
    mocks.graph
      .mockResolvedValueOnce({
        success: true,
        dataset_id: 'user_tenant-a',
        nodes: [{ id: 'persy:user_tenant-a', label: 'Persy', type: 'core' }],
        edges: [],
      })
      .mockResolvedValueOnce({
        success: true,
        dataset_id: 'user_tenant-a',
        nodes: [
          { id: 'persy:user_tenant-a', label: 'Persy', type: 'core' },
          { id: 'document:doc-1', label: '续约制度', type: 'source' },
        ],
        edges: [],
        stats: { edge_count: 1 },
      })
    mocks.memories.mockResolvedValue({ success: true, memories: [] })

    const wrapper = await mountKnowledge()

    expect(mocks.omniscient).toHaveBeenCalled()
    expect(mocks.status).toHaveBeenCalledWith('user_tenant-a', { includeDocuments: false })
    expect(mocks.graph).toHaveBeenCalledWith('user_tenant-a')
    // first empty load + heal retry
    expect(mocks.graph).toHaveBeenCalledTimes(2)
    expect(wrapper.text()).toContain('496')
    expect(wrapper.text()).toMatch(/内容/)
  })

  it('opens pending review, cancels a correction, and saves edited memory fields', async () => {
    const wrapper = await mountKnowledge()
    await wrapper.get('.memory-review-button').trigger('click')
    expect(wrapper.get('.brain-inspector').classes()).toContain('is-open')
    expect(wrapper.get('.fact-list').text()).toContain('召回次数')
    await clickLabel(wrapper, '.memory-detail-actions button', '纠正')
    await clickLabel(wrapper, '.memory-editor button', '取消')
    expect(wrapper.find('.memory-editor').exists()).toBe(false)
    expect(mocks.updateMemory).not.toHaveBeenCalled()
    await clickLabel(wrapper, '.memory-detail-actions button', '纠正')
    const fields = wrapper.findAll('.memory-editor input')
    await fields[0].setValue(' 客户 ')
    await fields[1].setValue(' 联系时间 ')
    await wrapper.get('.memory-editor textarea').setValue(' 上午 ')
    await wrapper.get('.memory-editor').trigger('submit')
    await flushPromises()
    expect(mocks.updateMemory).toHaveBeenCalledWith('persy-knowledge', 'mem-1', expect.objectContaining({
      key: '客户.联系时间', value: expect.objectContaining({ subject: '客户', predicate: '联系时间', object: '上午' }),
    }))
    expect(wrapper.get('.memory-message').text()).toBe('记忆已纠正')
    expect(wrapper.find('.memory-editor').exists()).toBe(false)
  })

  it.each([['确认记忆', 'confirmMemory'], ['忽略', 'rejectMemory']] as const)('reports an unsuccessful %s action in the inspector', async (label, action) => {
    mocks[action].mockResolvedValue({ success: false, message: '审核服务离线' })
    const wrapper = await mountKnowledge()
    await wrapper.get('.memory-review-button').trigger('click')
    await clickLabel(wrapper, '.memory-detail-actions button', label)
    expect(mocks[action]).toHaveBeenCalledWith('persy-knowledge', 'mem-1', ...(action === 'rejectMemory' ? ['user_rejected_from_persy'] : []))
    expect(wrapper.get('.memory-message').text()).toBe('审核服务离线')
    expect(wrapper.get('.memory-primary-button').attributes('disabled')).toBeUndefined()
  })

  it('requires confirmation before deleting an active memory and shows the result', async () => {
    mocks.memories.mockResolvedValue({ success: true, memories: [{ ...pendingMemory, status: 'active' }] })
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false)
    const wrapper = await mountKnowledge()
    await clickLabel(wrapper, '.view-switch button', '记忆')
    wrapper.findComponent({ name: 'PersyMemoryList' }).vm.$emit('select', { ...pendingMemory, status: 'active' })
    await flushPromises()
    await wrapper.get('button[title="删除记忆"]').trigger('click')
    expect(mocks.deleteMemory).not.toHaveBeenCalled()
    confirm.mockReturnValue(true)
    await wrapper.get('button[title="删除记忆"]').trigger('click')
    await flushPromises()
    expect(mocks.deleteMemory).toHaveBeenCalledWith('persy-knowledge', 'mem-1', 'user_deleted_from_persy')
    expect(wrapper.get('.memory-message').text()).toBe('记忆已删除')
  })

  it('loads source details on demand, asks about a source, and reports deletion failures', async () => {
    const doc = { document_id: 'doc-1', source: '续约制度', chunk_count: 3, parser: 'markdown', version_label: 'v2' }
    const node = { id: 'document:doc-1', type: 'source', label: doc.source, source: '续约.md', document_id: doc.document_id,
      chunk_index: 0, metadata: { ...doc, version_label: 'v1', mention_count: 2 } }
    mocks.graph.mockResolvedValue({ success: true, nodes: [node], edges: [] })
    const wrapper = await mountKnowledge()
    // Graph-specific facts remain available on the graph's own current projection.
    wrapper.findComponent({ name: 'PersyKnowledgeGraphStub' }).vm.$emit('selectNode', node)
    await flushPromises()
    for (const value of ['续约.md', 'v1', '知识节点', '关联知识', 'K1']) expect(wrapper.get('.fact-list').text()).toContain(value)
    const graphReads = mocks.graph.mock.calls.length
    mocks.documentDirectory.mockResolvedValue({ success: true, dataset_id: 'persy-knowledge', documents: [doc], total: 1, offset: 0, limit: 50, has_more: false })
    await clickLabel(wrapper, '.view-switch button', '来源')
    expect(mocks.documentDirectory).toHaveBeenLastCalledWith('persy-knowledge', { offset: 0, limit: 50, query: '', tag: '' })
    await wrapper.get('.source-row__select').trigger('click')
    // Sources invalidates the earlier graph: current directory fields are
    // authoritative, and old graph-only filename/association data must vanish.
    for (const value of ['续约制度', 'v2', 'markdown', '知识节点', '3']) expect(wrapper.get('.fact-list').text()).toContain(value)
    for (const stale of ['续约.md', 'v1', '关联知识', 'K1']) expect(wrapper.get('.fact-list').text()).not.toContain(stale)
    expect(mocks.graph).toHaveBeenCalledTimes(graphReads)
    await flushPromises()
    expect(mocks.documentChunks).toHaveBeenCalledWith('persy-knowledge', 'doc-1', { limit: 50 })
    await clickLabel(wrapper, '.inspector-tabs button', '分块')
    expect(wrapper.get('.chunk-list').text()).toContain('续约需要财务审批。')
    await clickLabel(wrapper, '.inspector-tabs button', '节点')
    await wrapper.get('.node-question-button').trigger('click')
    expect((wrapper.get('input[aria-label="向 Persy 提问"]').element as HTMLInputElement).value).toContain('续约制度')
    expect(wrapper.get('.brain-inspector').classes()).not.toContain('is-open')
    vi.spyOn(window, 'confirm').mockReturnValue(true)
    mocks.deleteDocument.mockRejectedValueOnce(new Error('资料正在使用'))
    await wrapper.get('button[aria-label="删除资料"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('.page-alert').text()).toBe('资料正在使用')
    await wrapper.get('button[aria-label="删除资料"]').trigger('click')
    await flushPromises()
    expect(mocks.deleteDocument).toHaveBeenLastCalledWith('persy-knowledge', 'doc-1')
    expect(wrapper.get('.page-toast').text()).toContain('已删除')
    await clickLabel(wrapper, '.inspector-tabs button', '分块')
    expect(wrapper.find('.chunk-list').exists()).toBe(false)
  })

  it('filters cards and imports pasted knowledge into a switched dataset', async () => {
    const wrapper = await mountKnowledge()
    await clickLabel(wrapper, '.view-switch button', '卡片')
    await wrapper.get('input[placeholder="筛选节点"]').setValue('下午')
    expect(wrapper.findAll('.node-card')).toHaveLength(1)
    await wrapper.get('.node-card').trigger('click')
    expect(wrapper.get('.node-detail__heading').text()).toContain(pendingMemory.statement)
    await wrapper.get('input[placeholder="筛选节点"]').setValue('无匹配')
    expect(wrapper.findAll('.node-card')).toHaveLength(0)
    await clickLabel(wrapper, '.view-empty button', '导入')
    expect(wrapper.find('[role="dialog"]').exists()).toBe(true)
    await clickLabel(wrapper, '.import-tabs button', '文本')
    await wrapper.get('input[aria-label="数据集"]').setValue(' team ')
    await clickLabel(wrapper, '.advanced-settings button', '切换')
    expect(mocks.graph).toHaveBeenLastCalledWith('team')
    await wrapper.get('#persy-source').setValue('制度')
    await wrapper.get('#persy-text').setValue('需要财务审批。')
    await wrapper.get('.drawer-submit').trigger('click')
    await flushPromises()
    expect(mocks.ingestDocument).toHaveBeenCalledWith(expect.objectContaining({ datasetId: 'team', source: '制度', text: '需要财务审批。' }))
    expect(wrapper.find('[role="dialog"]').exists()).toBe(false)
    expect(wrapper.get('.page-toast').text()).toContain('2')
    expect(wrapper.find('[data-testid="graph-stub"]').exists()).toBe(true)
    await wrapper.get('button[aria-label="导入知识"]').trigger('click')
    expect(wrapper.find('.page-toast').exists()).toBe(false)
  })

  it('routes graph onboarding, reset, refresh and inspector controls to visible state', async () => {
    const wrapper = await mountKnowledge()
    const graph = wrapper.findComponent({ name: 'PersyKnowledgeGraphStub' })
    await wrapper.get('button[aria-label="复位图谱"]').trigger('click')
    expect(mocks.resetGraphView).toHaveBeenCalledOnce()
    await wrapper.get('button[aria-label="刷新知识网络"]').trigger('click')
    await flushPromises()
    expect(mocks.graph).toHaveBeenCalledTimes(2)
    graph.vm.$emit('onboardingAction', 'paste')
    await flushPromises()
    expect(wrapper.find('#persy-text').exists()).toBe(true)
    await wrapper.get('button[aria-label="关闭"]').trigger('click')
    graph.vm.$emit('selectNode', { id: 'topic:1', type: 'topic', label: '主题' })
    await flushPromises()
    expect(wrapper.get('.node-detail__summary').text()).toBe('暂无摘要')
    await clickLabel(wrapper, '.inspector-tabs button', '召回')
    expect(wrapper.text()).toContain('尚无召回轨迹')
    await clickLabel(wrapper, '.inspector-tabs button', '节点')
    expect(wrapper.get('.node-detail__heading').text()).toContain('主题')
    await wrapper.get('button[aria-label="关闭详情"]').trigger('click')
    expect(wrapper.get('.brain-inspector').classes()).not.toContain('is-open')
  })


  it('changes the admin knowledge space and rebuilds its index', async () => {
    const { isAdminConsoleSpa } = await import('@/utils/adminConsoleUrl')
    vi.mocked(isAdminConsoleSpa).mockReturnValue(true)
    mocks.omniscient.mockResolvedValue({ success: true, datasets: { 'persy-knowledge': {}, team: {} } })
    const wrapper = await mountKnowledge()
    await wrapper.get('.dataset-switch select').setValue('team')
    await flushPromises()
    expect(mocks.status).toHaveBeenLastCalledWith('team', { includeDocuments: false })
    await wrapper.get('button[aria-label="重建索引"]').trigger('click')
    await flushPromises()
    expect(mocks.rebuildIndex).toHaveBeenCalledWith('team')
    expect(wrapper.get('button[aria-label="重建索引"]').attributes('disabled')).toBeUndefined()
  })

  it('appends personal memory after the document spaces and keeps document operations scoped', async () => {
    mocks.listDatasets.mockResolvedValue({
      success: true,
      datasets: {
        'persy-knowledge': { document_count: 3 },
        'office-docking': { document_count: 2 },
        team: { document_count: 1 },
      },
    })
    const wrapper = await mountKnowledge()
    const selector = wrapper.get<HTMLSelectElement>('.dataset-switch select')
    expect(Array.from(selector.element.options, (option) => option.value)).toEqual([
      'persy-knowledge', 'office-docking', 'team', 'user-memory',
    ])

    await selector.setValue('user-memory')
    expect(wrapper.find('[aria-label="用户记忆"]').exists()).toBe(true)
    expect(wrapper.find('[aria-label="导入知识"]').exists()).toBe(false)
    expect(wrapper.find('.ask-dock').exists()).toBe(false)
    expect(mocks.status).toHaveBeenCalledTimes(1)
    expect(mocks.graph).toHaveBeenCalledTimes(1)

    await selector.setValue('office-docking')
    await flushPromises()
    expect(wrapper.find('[aria-label="用户记忆"]').exists()).toBe(false)
    expect(mocks.status).toHaveBeenLastCalledWith('office-docking', { includeDocuments: false })
  })

  it('opens the personal memory space from a settings link', async () => {
    const { isAdminConsoleSpa } = await import('@/utils/adminConsoleUrl')
    vi.mocked(isAdminConsoleSpa).mockReturnValue(true)
    const wrapper = await mountKnowledge('user-memory')
    expect(wrapper.get<HTMLSelectElement>('.dataset-switch select').element.value).toBe('user-memory')
    expect(wrapper.find('[aria-label="用户记忆"]').exists()).toBe(true)
    expect(wrapper.find('.omniscient-strip').exists()).toBe(false)
  })

  it('refetches knowledge when reactivated from keep-alive', async () => {
    const { ref } = await import('vue')
    const Host = defineComponent({
      components: { PersyKnowledgeView },
      setup() {
        const visible = ref(true)
        return { visible }
      },
      template: '<KeepAlive><PersyKnowledgeView v-if="visible" /></KeepAlive>',
    })
    const wrapper = mount(Host, { global: { plugins: [createPinia()] } })
    wrappers.push(wrapper)
    await flushPromises()
    const initial = mocks.status.mock.calls.length
    expect(initial).toBeGreaterThan(0)
    ;(wrapper.vm as unknown as { visible: boolean }).visible = false
    await flushPromises()
    ;(wrapper.vm as unknown as { visible: boolean }).visible = true
    await flushPromises()
    expect(mocks.status.mock.calls.length).toBeGreaterThan(initial)
  })

  it('reapplies the unchanged settings space when a cached document selector reopens', async () => {
    const { ref } = await import('vue')
    const Host = defineComponent({
      components: { PersyKnowledgeView },
      setup: () => ({ visible: ref(true) }),
      template: '<KeepAlive><PersyKnowledgeView v-if="visible" space="user-memory" /></KeepAlive>',
    })
    const wrapper = mount(Host, { global: {
      plugins: [createPinia()],
      stubs: { PersyUserMemory: { template: '<section aria-label="用户记忆"></section>' } },
    } })
    wrappers.push(wrapper)
    await flushPromises()
    await wrapper.get('.dataset-switch select').setValue('persy-knowledge')
    expect(wrapper.find('[aria-label="用户记忆"]').exists()).toBe(false)
    ;(wrapper.vm as unknown as { visible: boolean }).visible = false
    await flushPromises()
    ;(wrapper.vm as unknown as { visible: boolean }).visible = true
    await flushPromises()
    expect(wrapper.get<HTMLSelectElement>('.dataset-switch select').element.value).toBe('user-memory')
    expect(wrapper.find('[aria-label="用户记忆"]').exists()).toBe(true)
  })

  it('keeps the question form outside every switchable content view', async () => {
    const wrapper = await mountKnowledge()
    for (const tab of wrapper.findAll('.view-switch button')) {
      await tab.trigger('click')
      const stage = wrapper.get('.brain-stage').element
      const body = wrapper.get('.brain-stage__body').element
      const dock = wrapper.get('.ask-dock').element
      expect(body.parentElement).toBe(stage)
      expect(dock.parentElement).toBe(stage)
      expect(body.nextElementSibling).toBe(dock)
      expect(body.children.length).toBeGreaterThan(0)
      expect(body.contains(dock)).toBe(false)
      expect(wrapper.findAll('input[aria-label="向 Persy 提问"]')).toHaveLength(1)
    }
  })

})
