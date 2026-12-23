import { flushPromises, mount } from '@vue/test-utils'
import { reactive } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const runEmployeeDraft = vi.fn()
const resumeEmployeeDraft = vi.fn()
const extractText = vi.fn()
const uploadDocument = vi.fn()
const bindKnowledge = vi.fn()
const syncTest = vi.fn()
const pushHost = vi.fn()
const exportZip = vi.fn()
const autoFix = vi.fn()
const resolveChatDefault = vi.fn()
const llmChat = vi.fn()
const draftHistory = vi.fn()
const draftHistoryItem = vi.fn()
const resetDraftPipeline = vi.fn()
const applyDraftEvent = vi.fn()

const storeState = vi.hoisted(() => ({
  phase: 'idle',
  manifest: null as Record<string, unknown> | null,
  fatalError: '',
}))

vi.mock('../../api', () => ({
  api: {
    knowledgeExtractText: (...args: unknown[]) => extractText(...args),
    knowledgeUploadDocument: (...args: unknown[]) => uploadDocument(...args),
    employeeBindKnowledge: (...args: unknown[]) => bindKnowledge(...args),
    employeeSyncTest: (...args: unknown[]) => syncTest(...args),
    employeePushHost: (...args: unknown[]) => pushHost(...args),
    employeeExportZip: (...args: unknown[]) => exportZip(...args),
    employeeBenchAutoFix: (...args: unknown[]) => autoFix(...args),
    employeeBenchReport: vi.fn().mockResolvedValue({ ok: true, bench: null }),
    employeeBenchOptimize: vi.fn().mockResolvedValue({
      ok: true,
      label: '需求理解',
      diff_explanation: '补充了边界和输出要求',
      version: '1.0.1',
    }),
    llmResolveChatDefault: (...args: unknown[]) => resolveChatDefault(...args),
    llmChat: (...args: unknown[]) => llmChat(...args),
    employeeAiDraftHistory: (...args: unknown[]) => draftHistory(...args),
    employeeAiDraftHistoryItem: (...args: unknown[]) => draftHistoryItem(...args),
  },
}))

vi.mock('../../composables/useAgentLoop', () => ({
  useAgentLoop: () => ({ runEmployeeDraft, resumeEmployeeDraft }),
  loadPendingEmployeeDraft: () => null,
}))

vi.mock('../../stores/workbench', () => {
  const reactiveState = reactive(storeState)
  return {
    useWorkbenchStore: () => ({
      employeeDraftStatus: reactiveState,
      currentRun: null,
      resetEmployeeDraftPipeline: (...args: unknown[]) => resetDraftPipeline(...args),
      applyEmployeeDraftSseEvent: (...args: unknown[]) => applyDraftEvent(...args),
    }),
  }
})

vi.mock('./EmployeeAiDraftReview.vue', () => ({
  default: {
    name: 'EmployeeAiDraftReview',
    emits: ['retry', 'published', 'add-memories'],
    template:
      '<div><button type="button" class="draft-review-publish-stub" @click="$emit(\'published\', \'emp-test\')">publish</button><button type="button" class="draft-review-add-memory-stub" @click="$emit(\'add-memories\', [{ id: \'m-late\', title: \'退款转人工\', category: \'规则\', content: \'超过 500 元必须转人工\', enabled: true }])">add-memory</button></div>',
  },
}))

vi.mock('vue-element-plus-x', async () => {
  const { defineComponent, ref } = await import('vue')
  return {
    XSender: defineComponent({
      name: 'XSender',
      emits: ['submit', 'pasteFile'],
      setup(_, { expose }) {
        const text = ref('')
        expose({
          getModelValue: () => ({ text: text.value }),
          clear: () => {
            text.value = ''
          },
        })
        return { text }
      },
      template: '<textarea class="xsender-stub" v-model="text" @keydown.enter.prevent="$emit(\'submit\')" />',
    }),
    BubbleList: defineComponent({
      name: 'BubbleList',
      props: { list: { type: Array, default: () => [] } },
      template:
        '<div class="bubble-list-stub"><div v-for="item in list" :key="item.id" class="bubble-item">{{ item.content }}</div></div>',
    }),
    Attachments: defineComponent({
      name: 'Attachments',
      props: { items: { type: Array, default: () => [] } },
      emits: ['uploadChange', 'deleteCard'],
      template: '<div class="attachments-stub" />',
    }),
    Welcome: defineComponent({
      name: 'Welcome',
      props: { title: { type: String, default: '' }, description: { type: String, default: '' } },
      template: '<div class="welcome-stub">{{ title }}{{ description }}</div>',
    }),
  }
})

import SimpleEmployeeMaker from './SimpleEmployeeMaker.vue'

describe('SimpleEmployeeMaker', () => {
  beforeEach(() => {
    storeState.phase = 'idle'
    storeState.manifest = null
    storeState.fatalError = ''
    vi.clearAllMocks()
    draftHistory.mockResolvedValue({ ok: true, items: [] })
    draftHistoryItem.mockResolvedValue({ ok: true })
    runEmployeeDraft.mockResolvedValue({ runId: 'run-1', abort: vi.fn() })
    extractText.mockResolvedValue({ text: '退换货政策：七天无理由' })
    uploadDocument.mockResolvedValue({ id: 'doc-1' })
    bindKnowledge.mockResolvedValue({
      ok: true,
      collection_id: 7,
      written: { memories: 1, files: 0 },
      failed: [],
    })
    syncTest.mockResolvedValue({
      ok: true,
      stage: 'synced',
      pkg_id: 'emp-test',
      version: '1.0.0',
      bench: { passed: true, overall_score: 88.5 },
      fhd_install: { ok: true },
    })
    resolveChatDefault.mockResolvedValue({ provider: 'openai', model: 'gpt-test' })
    llmChat.mockResolvedValue({ content: '好的，请再告诉我退款规则。' })
  })

  it('renders requirement form and module tabs consistent with the workbench', () => {
    const wrapper = mount(SimpleEmployeeMaker)
    expect(wrapper.find('textarea#maker-requirement').exists()).toBe(true)
    expect(wrapper.find('[data-testid="maker-file-input"]').exists()).toBe(true)
    const tabs = wrapper.findAll('.maker-tab')
    expect(tabs.map((t) => t.text())).toEqual(['需求与文件', '基础记忆', '生成结果', '基准测试', '历史生成'])
    expect(wrapper.find('.maker-submit').attributes('disabled')).toBeDefined()
  })

  it('lists generation history and restores a past draft', async () => {
    const created = Math.floor(Date.now() / 1000)
    draftHistory.mockResolvedValue({
      ok: true,
      items: [
        {
          id: 'hist-1',
          brief: '做一个售后客服员工',
          suggested_id: 'cs-emp',
          name: '售后小美',
          role: '售后客服',
          created_at: created,
        },
      ],
    })
    draftHistoryItem.mockResolvedValue({
      ok: true,
      id: 'hist-1',
      brief: '做一个售后客服员工',
      suggested_id: 'cs-emp',
      name: '售后小美',
      role: '售后客服',
      created_at: created,
      manifest: { id: 'cs-emp', version: '1.0.0' },
      events: [
        { event: 'stage_done', stage: 'parse_intent', data: { id: 'cs-emp', name: '售后小美' } },
        { event: 'pipeline_done', stage: 'pipeline', manifest: { id: 'cs-emp', version: '1.0.0' } },
      ],
    })
    const wrapper = mount(SimpleEmployeeMaker)
    await flushPromises()
    const tabs = wrapper.findAll('.maker-tab')
    expect(tabs[4].text()).toContain('历史生成')
    await tabs[4].trigger('click')
    await flushPromises()
    expect(wrapper.find('.maker-history-list').text()).toContain('售后小美')
    expect(wrapper.find('.maker-history-list').text()).toContain('做一个售后客服员工')
    await wrapper.find('.maker-history-item__open').trigger('click')
    await flushPromises()
    expect(resetDraftPipeline).toHaveBeenCalled()
    expect(applyDraftEvent).toHaveBeenCalledTimes(2)
    expect(storeState.phase).toBe('done')
    expect(wrapper.find('.draft-review-publish-stub').exists()).toBe(true)
  })

  it('submits requirement together with extracted attachment text', async () => {
    const wrapper = mount(SimpleEmployeeMaker)
    await wrapper.find('#maker-requirement').setValue('做一个售后客服员工')

    const input = wrapper.find('[data-testid="maker-file-input"]')
    const file = new File(['hello'], 'policy.txt', { type: 'text/plain' })
    Object.defineProperty(input.element, 'files', { value: [file], configurable: true })
    await input.trigger('change')
    expect(wrapper.find('.maker-file__name').text()).toBe('policy.txt')

    await wrapper.find('.maker-submit').trigger('click')
    await flushPromises()

    expect(extractText).toHaveBeenCalledTimes(1)
    expect(runEmployeeDraft).toHaveBeenCalledTimes(1)
    const brief = String(runEmployeeDraft.mock.calls[0][0])
    expect(brief).toContain('做一个售后客服员工')
    expect(brief).toContain('policy.txt')
    expect(brief).toContain('退换货政策：七天无理由')
  })

  it('chats with AI in memory tab and saves summarized foundational memory', async () => {
    llmChat
      .mockResolvedValueOnce({ content: '明白，退款场景需要转人工。还有其它规则吗？' })
      .mockResolvedValueOnce({
        content: JSON.stringify([{ title: '退款转人工', category: '规则', content: '用户提出退款时必须转人工客服处理' }]),
      })
    const wrapper = mount(SimpleEmployeeMaker)
    await wrapper.findAll('.maker-tab')[1].trigger('click')
    expect(wrapper.find('.memory-bubbles').text()).toContain('我是员工制作助手')

    const sender = wrapper.find('textarea.xsender-stub')
    await sender.setValue('退款必须转人工')
    await sender.trigger('keydown.enter')
    await flushPromises()
    expect(wrapper.find('.memory-bubbles').text()).toContain('退款场景需要转人工')

    const summarizeBtn = wrapper.find('.memory-actions-row .btn-primary')
    await summarizeBtn.trigger('click')
    await flushPromises()
    expect(wrapper.find('.memory-draft__title').element).toHaveProperty('value', '退款转人工')

    const confirmBtn = wrapper.find('.memory-drafts .btn-primary')
    await confirmBtn.trigger('click')
    await flushPromises()
    expect(wrapper.find('.memory-saved').text()).toContain('用户提出退款时必须转人工客服处理')

    await wrapper.findAll('.maker-tab')[0].trigger('click')
    await wrapper.find('#maker-requirement').setValue('做一个售后客服员工')
    await wrapper.find('.maker-submit').trigger('click')
    await flushPromises()
    const brief = String(runEmployeeDraft.mock.calls[0][0])
    expect(brief).toContain('基础记忆')
    expect(brief).toContain('用户提出退款时必须转人工客服处理')
  })

  it('adds only one memory attachment when upload-change fires ready then fail for the same image', async () => {
    const wrapper = mount(SimpleEmployeeMaker)
    await wrapper.findAll('.maker-tab')[1].trigger('click')
    const attachments = wrapper.findComponent({ name: 'Attachments' })
    const raw = new File(['png-bytes'], 'shot.png', { type: 'image/png' })
    const uploadFile: { name: string; size: number; raw: File; status: string } = {
      name: raw.name,
      size: raw.size,
      raw,
      status: 'ready',
    }
    attachments.vm.$emit('uploadChange', uploadFile)
    uploadFile.status = 'fail'
    attachments.vm.$emit('uploadChange', uploadFile)
    await flushPromises()
    const items = attachments.props('items') as Array<{ name: string }>
    expect(items).toHaveLength(1)
    expect(items[0].name).toBe('shot.png')
    expect(extractText).toHaveBeenCalledTimes(1)
    expect(extractText).toHaveBeenCalledWith(raw)
  })

  it('accepts reference files up to 100MB and skips those above', async () => {
    const wrapper = mount(SimpleEmployeeMaker)
    const input = wrapper.find('[data-testid="maker-file-input"]')
    const ok = new File(['x'], 'spec-90m.pdf', { type: 'application/pdf' })
    Object.defineProperty(ok, 'size', { value: 90 * 1024 * 1024 })
    const tooBig = new File(['x'], 'huge.pdf', { type: 'application/pdf' })
    Object.defineProperty(tooBig, 'size', { value: 100 * 1024 * 1024 + 1 })
    Object.defineProperty(input.element, 'files', { value: [ok, tooBig], configurable: true })
    await input.trigger('change')
    const names = wrapper.findAll('.maker-file__name').map((n) => n.text())
    expect(names).toEqual(['spec-90m.pdf'])
    expect(wrapper.find('.maker-error').text()).toContain('100MB')
  })

  it('accepts more than 8 reference files without a count limit', async () => {
    const wrapper = mount(SimpleEmployeeMaker)
    const input = wrapper.find('[data-testid="maker-file-input"]')
    const picked = Array.from(
      { length: 12 },
      (_, i) => new File([`content-${i}`], `doc-${i}.txt`, { type: 'text/plain' }),
    )
    Object.defineProperty(input.element, 'files', { value: picked, configurable: true })
    await input.trigger('change')
    expect(wrapper.findAll('.maker-file')).toHaveLength(12)
    expect(wrapper.find('.maker-error').exists()).toBe(false)
  })

  it('lets the user remove an uploaded file', async () => {
    const wrapper = mount(SimpleEmployeeMaker)
    const input = wrapper.find('[data-testid="maker-file-input"]')
    const file = new File(['hello'], 'faq.md', { type: 'text/markdown' })
    Object.defineProperty(input.element, 'files', { value: [file], configurable: true })
    await input.trigger('change')
    expect(wrapper.findAll('.maker-file')).toHaveLength(1)
    await wrapper.find('.maker-file .maker-icon-btn').trigger('click')
    expect(wrapper.findAll('.maker-file')).toHaveLength(0)
  })

  it('binds memories then runs bench/publish/install after publish', async () => {
    storeState.phase = 'done'
    llmChat
      .mockResolvedValueOnce({ content: '明白，退款场景需要转人工。' })
      .mockResolvedValueOnce({
        content: JSON.stringify([{ title: '退款转人工', category: '规则', content: '用户提出退款时必须转人工客服处理' }]),
      })
    const wrapper = mount(SimpleEmployeeMaker)
    await wrapper.findAll('.maker-tab')[1].trigger('click')
    const sender = wrapper.find('textarea.xsender-stub')
    await sender.setValue('退款必须转人工')
    await sender.trigger('keydown.enter')
    await flushPromises()
    await wrapper.find('.memory-actions-row .btn-primary').trigger('click')
    await flushPromises()
    await wrapper.find('.memory-drafts .btn-primary').trigger('click')
    await flushPromises()
    expect(uploadDocument).not.toHaveBeenCalled()

    await wrapper.findAll('.maker-tab')[2].trigger('click')
    await wrapper.find('.draft-review-publish-stub').trigger('click')
    await flushPromises()

    expect(bindKnowledge).toHaveBeenCalledTimes(1)
    const [bindId, memoriesSent, filesSent] = bindKnowledge.mock.calls[0]
    expect(bindId).toBe('emp-test')
    expect(memoriesSent).toEqual([
      { title: '退款转人工', category: '规则', content: '用户提出退款时必须转人工客服处理' },
    ])
    expect(filesSent).toEqual([])
    expect(syncTest).toHaveBeenCalledWith('emp-test', '')
    expect(wrapper.find('.maker-onboard').text()).toContain('写入基础记忆与知识库')
    expect(wrapper.find('.maker-onboard').text()).toContain('通过 · 88.5 分')
    expect(wrapper.find('.maker-onboard').text()).toContain('保存到草稿库（未上架）')
    expect(wrapper.find('.maker-onboard').text()).toContain('未上架市场')
    expect(wrapper.find('.maker-onboard').text()).not.toContain('发布到商店目录')
  })

  it('shows the failure reason when binding knowledge partially fails', async () => {
    storeState.phase = 'done'
    bindKnowledge.mockResolvedValueOnce({
      ok: false,
      written: { memories: 0, files: 0 },
      failed: [
        { name: '退款转人工', error: '知识库向量服务不可用：未配置可用 Embedding Key' },
      ],
    })
    llmChat
      .mockResolvedValueOnce({ content: '明白，退款场景需要转人工。' })
      .mockResolvedValueOnce({
        content: JSON.stringify([{ title: '退款转人工', category: '规则', content: '用户提出退款时必须转人工客服处理' }]),
      })
    const wrapper = mount(SimpleEmployeeMaker)
    await wrapper.findAll('.maker-tab')[1].trigger('click')
    const sender = wrapper.find('textarea.xsender-stub')
    await sender.setValue('退款必须转人工')
    await sender.trigger('keydown.enter')
    await flushPromises()
    await wrapper.find('.memory-actions-row .btn-primary').trigger('click')
    await flushPromises()
    await wrapper.find('.memory-drafts .btn-primary').trigger('click')
    await flushPromises()
    await wrapper.findAll('.maker-tab')[2].trigger('click')
    await wrapper.find('.draft-review-publish-stub').trigger('click')
    await flushPromises()

    const text = wrapper.find('.maker-onboard').text()
    expect(text).toContain('1 项未写入（退款转人工）')
    expect(text).toContain('知识库向量服务不可用：未配置可用 Embedding Key')
    expect(wrapper.find('.maker-onboard__step--error').text()).toContain('写入基础记忆与知识库')
  })

  it('记忆加载在自动上岗后导入记忆时补写基础记忆并更新进度', async () => {
    storeState.phase = 'done'
    const wrapper = mount(SimpleEmployeeMaker)
    await wrapper.findAll('.maker-tab')[2].trigger('click')
    await wrapper.find('.draft-review-publish-stub').trigger('click')
    await flushPromises()

    expect(bindKnowledge).not.toHaveBeenCalled()
    expect(wrapper.find('.maker-onboard').text()).toContain('未提供基础记忆或资料')

    await wrapper.find('.draft-review-add-memory-stub').trigger('click')
    await flushPromises()

    expect(bindKnowledge).toHaveBeenCalledTimes(1)
    const [bindId, memoriesSent] = bindKnowledge.mock.calls[0]
    expect(bindId).toBe('emp-test')
    expect(memoriesSent).toEqual([
      { title: '退款转人工', category: '规则', content: '超过 500 元必须转人工' },
    ])
    expect(wrapper.find('.maker-onboard').text()).toContain('记忆 1 条')
    expect(wrapper.find('.maker-onboard').text()).not.toContain('未提供基础记忆或资料')
  })

  it('基准测试页展示六维报告并支持重试', async () => {
    storeState.phase = 'done'
    const sixDim = {
      overall_score: 82.5,
      overall_grade: 'B',
      overall_grade_label: 'B级·良好',
      passed: true,
      dimensions: {
        requirement_clarity: { score: 85, grade: 'A', grade_label: 'A级·优秀', label: '需求理解', reasons: [] },
        pack_compliance: { score: 90, grade: 'A', grade_label: 'A级·优秀', label: '包体合规', reasons: [] },
        code_robustness: { score: 80, grade: 'B', grade_label: 'B级·良好', label: '代码健壮', reasons: [] },
        executability: { score: 80, grade: 'B', grade_label: 'B级·良好', label: '可执行性', reasons: [] },
        workflow_connectivity: { score: 75, grade: 'P', grade_label: '平级·达标', label: '流程贯通', reasons: [] },
        domain_delivery: { score: 85, grade: 'A', grade_label: 'A级·优秀', label: '领域交付', reasons: [] },
      },
    }
    syncTest.mockResolvedValue({
      ok: true,
      stage: 'synced',
      pkg_id: 'emp-test',
      version: '1.0.0',
      bench: { passed: true, overall_score: 88.5, six_dimension: sixDim },
      fhd_install: { ok: true },
    })
    const wrapper = mount(SimpleEmployeeMaker)
    await wrapper.findAll('.maker-tab')[2].trigger('click')
    await wrapper.find('.draft-review-publish-stub').trigger('click')
    await flushPromises()

    expect(syncTest).toHaveBeenCalledTimes(1)
    expect(wrapper.find('.maker-onboard__bench-retry').exists()).toBe(true)

    await wrapper.findAll('.maker-tab')[3].trigger('click')
    expect(wrapper.find('.maker-bench').text()).toContain('总分 82.5')

    await wrapper.find('.maker-bench__run').trigger('click')
    await flushPromises()
    expect(syncTest).toHaveBeenCalledTimes(2)
    expect(wrapper.find('.maker-bench').text()).toContain('通过')

    await wrapper.find('.wb-six-dim-optimize-btn').trigger('click')
    await flushPromises()
    expect(syncTest).toHaveBeenCalledTimes(3)
    expect(wrapper.find('.maker-bench').text()).toContain('已按「需求理解」维度优化员工工作说明')
  })

  it('shows skipped install when host is not configured', async () => {
    storeState.phase = 'done'
    syncTest.mockResolvedValueOnce({
      ok: true,
      stage: 'synced',
      pkg_id: 'emp-test',
      version: '1.0.1',
      bench: { passed: true, overall_score: 75 },
      fhd_install: { skipped: true, reason: '未提供 fhd_base_url 且未配置 FHD_BASE_URL' },
    })
    const wrapper = mount(SimpleEmployeeMaker)
    await wrapper.findAll('.maker-tab')[2].trigger('click')
    await wrapper.find('.draft-review-publish-stub').trigger('click')
    await flushPromises()
    expect(bindKnowledge).not.toHaveBeenCalled()
    expect(syncTest).toHaveBeenCalledWith('emp-test', '')
    const text = wrapper.find('.maker-onboard').text()
    expect(text).toContain('未提供基础记忆或资料')
    expect(text).toContain('宿主安装待处理')
  })

  it('supports self-use host push and .xcemp export without market listing', async () => {
    storeState.phase = 'done'
    storeState.manifest = { id: 'emp-test', version: '1.1.1', name: '售后助手' }
    pushHost.mockResolvedValueOnce({
      ok: true,
      pkg_id: 'emp-test',
      version: '1.1.1',
      host_install: { ok: true },
    })
    exportZip.mockResolvedValueOnce(new Blob(['xcemp']))
    const createUrl = vi.fn(() => 'blob:test')
    const revokeUrl = vi.fn()
    Object.assign(URL, { createObjectURL: createUrl, revokeObjectURL: revokeUrl })
    const clickSpy = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})

    const wrapper = mount(SimpleEmployeeMaker)
    await wrapper.findAll('.maker-tab')[2].trigger('click')
    await wrapper.find('.draft-review-publish-stub').trigger('click')
    await flushPromises()

    await wrapper.findAll('.maker-tab')[3].trigger('click')
    await wrapper.find('.maker-bench__host-input').setValue('http://192.168.1.5:8765')
    await wrapper.find('.maker-bench__push').trigger('click')
    await flushPromises()

    expect(pushHost).toHaveBeenCalledWith('emp-test', 'http://192.168.1.5:8765')
    expect(wrapper.find('.maker-bench__local').text()).toContain('已推送到本机宿主并激活')

    await wrapper.find('.maker-bench__export').trigger('click')
    await flushPromises()

    expect(exportZip).toHaveBeenCalledWith(
      expect.objectContaining({ id: 'emp-test' }),
      'emp-test',
      { standalone: false },
    )
    expect(wrapper.find('.maker-bench__local').text()).toContain('已下载')
    clickSpy.mockRestore()
  })

  it('runs one-click optimize loop reusing the same fixed tasks and real re-benchmark', async () => {
    storeState.phase = 'done'
    const makeSix = (weak: boolean) => ({
      overall_score: weak ? 66 : 76,
      overall_grade: weak ? 'F' : 'P',
      passed: !weak,
      dimensions: {
        requirement_clarity: { label: '需求理解', score: 72 },
        pack_compliance: { label: '包体合规', score: 80 },
        code_robustness: { label: '代码健壮', score: 70 },
        executability: { label: '可执行性', score: 72 },
        workflow_connectivity: { label: '流程贯通', score: weak ? 45 : 74 },
        domain_delivery: { label: '领域交付', score: 72 },
      },
    })
    let benchCalls = 0
    syncTest.mockImplementation(async () => {
      benchCalls += 1
      return {
        ok: true,
        stage: 'synced',
        pkg_id: 'emp-test',
        version: '1.0.0',
        bench: {
          passed: benchCalls > 1,
          overall_score: benchCalls === 1 ? 66 : 78,
          six_dimension: makeSix(benchCalls === 1),
          tasks_result: [{ level: 1, task_id: '1-1', task_desc: '原始考题甲', ok: benchCalls > 1, score: 88 }],
        },
        fhd_install: { skipped: true, reason: '未配置宿主地址' },
      }
    })
    autoFix.mockResolvedValueOnce({
      ok: true,
      version: '1.0.1',
      change_summary: '补充了执行步骤与澄清规则',
    })

    const wrapper = mount(SimpleEmployeeMaker)
    await wrapper.findAll('.maker-tab')[2].trigger('click')
    await wrapper.find('.draft-review-publish-stub').trigger('click')
    await flushPromises()

    await wrapper.findAll('.maker-tab')[3].trigger('click')
    await wrapper.find('.maker-bench__auto').trigger('click')
    await flushPromises()

    expect(autoFix).toHaveBeenCalledTimes(1)
    expect(autoFix).toHaveBeenCalledWith('emp-test')
    expect(benchCalls).toBe(2)
    expect(syncTest.mock.calls[1]?.[4]).toEqual([
      { level: 1, tasks: [{ id: '1-1', task_desc: '原始考题甲' }] },
    ])
    expect(wrapper.find('.maker-bench__autofix').text()).toContain('已达通关标准')
    expect(wrapper.find('.maker-bench__autofix').text()).toContain('第 1 轮')
  })
})
