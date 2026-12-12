import { describe, expect, it, vi } from 'vitest'
import { workbench, knowledge, openApiConnectors, customerService, butler } from './workbench'

vi.mock('./shared', () => ({
  req: vi.fn(() => Promise.resolve({})),
  authHeaders: vi.fn(() => ({ Authorization: 'Bearer test' })),
  requestBlob: vi.fn(() => Promise.resolve(new Blob())),
  requestStreamResponse: vi.fn(),
}))

import { req, requestBlob, requestStreamResponse } from './shared'

const mReq = vi.mocked(req)
const mBlob = vi.mocked(requestBlob)

describe('workbench API', () => {
  beforeEach(() => {
    mReq.mockClear()
    mBlob.mockClear()
  })

  it('workbenchResearchContext', async () => {
    await workbench.workbenchResearchContext({ q: 'test' })
    expect(mReq).toHaveBeenCalledWith('/api/workbench/research-context', expect.objectContaining({ method: 'POST' }))
  })

  it('workbenchStartSession', async () => {
    await workbench.workbenchStartSession({ task: 'x' })
    expect(mReq).toHaveBeenCalledWith('/api/workbench/sessions', expect.objectContaining({ method: 'POST' }))
  })

  it('workbenchStartSessionWithFiles', async () => {
    const file = new File(['content'], 'test.txt')
    await workbench.workbenchStartSessionWithFiles({ task: 'x' }, [file])
    expect(mReq).toHaveBeenCalledWith('/api/workbench/sessions', expect.objectContaining({ method: 'POST', body: expect.any(FormData) }))
  })

  it('workbenchStartScriptSession', async () => {
    const file = new File(['code'], 'script.py')
    await workbench.workbenchStartScriptSession({ name: 'test' }, [file])
    expect(mReq).toHaveBeenCalledWith('/api/workbench/script-sessions', expect.objectContaining({ method: 'POST' }))
  })

  it('workbenchGetSession', async () => {
    await workbench.workbenchGetSession('sess-1')
    expect(mReq).toHaveBeenCalledWith('/api/workbench/sessions/sess-1')
  })

  it('streamEmployeeAiDraft', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(() => Promise.resolve(new Response())),
    )
    const res = await workbench.streamEmployeeAiDraft('brief text')
    expect(res).toBeDefined()
    expect(fetch).toHaveBeenCalledWith('/api/workbench/employee-ai/draft', expect.objectContaining({ method: 'POST' }))
  })

  it('refineSystemPrompt', async () => {
    await workbench.refineSystemPrompt({ current_prompt: 'p', instruction: 'i' })
    expect(mReq).toHaveBeenCalledWith('/api/workbench/employee-ai/refine-prompt', expect.objectContaining({ method: 'POST' }))
  })

  it('workbenchEdgeTts', async () => {
    await workbench.workbenchEdgeTts('hello', 'voice1', 1.0)
    expect(mBlob).toHaveBeenCalledWith('/api/workbench/tts/edge', expect.objectContaining({ method: 'POST' }))
  })

  it('listStudioAssets with defaults', async () => {
    await workbench.listStudioAssets()
    expect(mReq).toHaveBeenCalledWith(expect.stringContaining('studio-assets'))
  })

  it('uploadStudioAsset', async () => {
    const file = new File(['data'], 'img.png')
    await workbench.uploadStudioAsset(file, { kind: 'image' })
    expect(mReq).toHaveBeenCalledWith('/api/workbench/studio-assets', expect.objectContaining({ method: 'POST' }))
  })

  it('deleteStudioAsset', async () => {
    await workbench.deleteStudioAsset(42)
    expect(mReq).toHaveBeenCalledWith('/api/workbench/studio-assets/42', expect.objectContaining({ method: 'DELETE' }))
  })

  it('patchStudioAssetMetadata', async () => {
    await workbench.patchStudioAssetMetadata(42, { key: 'val' })
    expect(mReq).toHaveBeenCalledWith('/api/workbench/studio-assets/42', expect.objectContaining({ method: 'PATCH' }))
  })

  it('downloadStudioAssetBlob', async () => {
    await workbench.downloadStudioAssetBlob(42)
    expect(mBlob).toHaveBeenCalledWith('/api/workbench/studio-assets/42/file')
  })
})

describe('knowledge API', () => {
  beforeEach(() => {
    mReq.mockClear()
  })

  it('knowledgeStatus', async () => {
    await knowledge.knowledgeStatus()
    expect(mReq).toHaveBeenCalledWith('/api/knowledge/status')
  })

  it('knowledgeListDocuments', async () => {
    await knowledge.knowledgeListDocuments()
    expect(mReq).toHaveBeenCalledWith('/api/knowledge/documents')
  })

  it('knowledgeUploadDocument', async () => {
    const file = new File(['text'], 'doc.pdf')
    await knowledge.knowledgeUploadDocument(file, { embeddingProvider: 'openai' })
    expect(mReq).toHaveBeenCalledWith('/api/knowledge/documents', expect.objectContaining({ method: 'POST' }))
  })

  it('knowledgeDeleteDocument', async () => {
    await knowledge.knowledgeDeleteDocument('doc-1')
    expect(mReq).toHaveBeenCalledWith('/api/knowledge/documents/doc-1', expect.objectContaining({ method: 'DELETE' }))
  })

  it('knowledgeExtractText', async () => {
    const file = new File(['text'], 'doc.txt')
    await knowledge.knowledgeExtractText(file)
    expect(mReq).toHaveBeenCalledWith('/api/knowledge/extract-text', expect.objectContaining({ method: 'POST' }))
  })

  it('knowledgeSearch', async () => {
    await knowledge.knowledgeSearch('query', 10)
    expect(mReq).toHaveBeenCalledWith('/api/knowledge/search', expect.objectContaining({ method: 'POST' }))
  })

  it('knowledgeV2Status', async () => {
    await knowledge.knowledgeV2Status()
    expect(mReq).toHaveBeenCalledWith('/api/knowledge/v2/status')
  })

  it('knowledgeV2ListCollections with params', async () => {
    await knowledge.knowledgeV2ListCollections({ ownerKind: 'employee', ownerId: 'e1' })
    expect(mReq).toHaveBeenCalledWith(expect.stringContaining('v2/collections'))
  })

  it('knowledgeV2CreateCollection', async () => {
    await knowledge.knowledgeV2CreateCollection({ name: 'test' })
    expect(mReq).toHaveBeenCalledWith('/api/knowledge/v2/collections', expect.objectContaining({ method: 'POST' }))
  })

  it('knowledgeV2UpdateCollection', async () => {
    await knowledge.knowledgeV2UpdateCollection(1, { name: 'new' })
    expect(mReq).toHaveBeenCalledWith('/api/knowledge/v2/collections/1', expect.objectContaining({ method: 'PATCH' }))
  })

  it('knowledgeV2DeleteCollection', async () => {
    await knowledge.knowledgeV2DeleteCollection(1)
    expect(mReq).toHaveBeenCalledWith('/api/knowledge/v2/collections/1', expect.objectContaining({ method: 'DELETE' }))
  })

  it('knowledgeV2ListDocuments', async () => {
    await knowledge.knowledgeV2ListDocuments(1)
    expect(mReq).toHaveBeenCalledWith('/api/knowledge/v2/collections/1/documents')
  })

  it('knowledgeV2UploadDocument', async () => {
    const file = new File(['data'], 'f.txt')
    await knowledge.knowledgeV2UploadDocument(1, file)
    expect(mReq).toHaveBeenCalledWith('/api/knowledge/v2/collections/1/documents', expect.objectContaining({ method: 'POST' }))
  })

  it('knowledgeV2DeleteDocument', async () => {
    await knowledge.knowledgeV2DeleteDocument(1, 'd1')
    expect(mReq).toHaveBeenCalledWith('/api/knowledge/v2/collections/1/documents/d1', expect.objectContaining({ method: 'DELETE' }))
  })

  it('knowledgeV2ShareCollection', async () => {
    await knowledge.knowledgeV2ShareCollection(1, { grantee_kind: 'user', grantee_id: 'u1' })
    expect(mReq).toHaveBeenCalledWith('/api/knowledge/v2/collections/1/share', expect.objectContaining({ method: 'POST' }))
  })

  it('knowledgeV2Unshare', async () => {
    await knowledge.knowledgeV2Unshare(1, 2)
    expect(mReq).toHaveBeenCalledWith('/api/knowledge/v2/collections/1/share/2', expect.objectContaining({ method: 'DELETE' }))
  })

  it('knowledgeV2Retrieve', async () => {
    await knowledge.knowledgeV2Retrieve({ query: 'test' })
    expect(mReq).toHaveBeenCalledWith('/api/knowledge/v2/retrieve', expect.objectContaining({ method: 'POST' }))
  })
})

describe('openApiConnectors API', () => {
  beforeEach(() => {
    mReq.mockClear()
  })

  it('openApiListConnectors', async () => {
    await openApiConnectors.openApiListConnectors()
    expect(mReq).toHaveBeenCalledWith('/api/openapi-connectors/')
  })

  it('openApiGetConnector', async () => {
    await openApiConnectors.openApiGetConnector(1)
    expect(mReq).toHaveBeenCalledWith('/api/openapi-connectors/1')
  })

  it('openApiImportConnector', async () => {
    await openApiConnectors.openApiImportConnector({ url: 'http://x' })
    expect(mReq).toHaveBeenCalledWith('/api/openapi-connectors/import', expect.objectContaining({ method: 'POST' }))
  })

  it('openApiDeleteConnector', async () => {
    await openApiConnectors.openApiDeleteConnector(1)
    expect(mReq).toHaveBeenCalledWith('/api/openapi-connectors/1', expect.objectContaining({ method: 'DELETE' }))
  })

  it('openApiSaveCredentials', async () => {
    await openApiConnectors.openApiSaveCredentials(1, 'bearer', { token: 'x' })
    expect(mReq).toHaveBeenCalledWith('/api/openapi-connectors/1/credentials', expect.objectContaining({ method: 'PUT' }))
  })

  it('openApiDeleteCredentials', async () => {
    await openApiConnectors.openApiDeleteCredentials(1)
    expect(mReq).toHaveBeenCalledWith('/api/openapi-connectors/1/credentials', expect.objectContaining({ method: 'DELETE' }))
  })

  it('openApiToggleOperation', async () => {
    await openApiConnectors.openApiToggleOperation(1, 'op1', true)
    expect(mReq).toHaveBeenCalledWith('/api/openapi-connectors/1/operations/op1', expect.objectContaining({ method: 'PATCH' }))
  })

  it('openApiTestOperation', async () => {
    await openApiConnectors.openApiTestOperation(1, 'op1', {})
    expect(mReq).toHaveBeenCalledWith('/api/openapi-connectors/1/operations/op1/test', expect.objectContaining({ method: 'POST' }))
  })

  it('openApiPublishWorkflowNode', async () => {
    await openApiConnectors.openApiPublishWorkflowNode(1, {})
    expect(mReq).toHaveBeenCalledWith('/api/openapi-connectors/1/publish-workflow-node', expect.objectContaining({ method: 'POST' }))
  })

  it('openApiListLogs', async () => {
    await openApiConnectors.openApiListLogs(1, 10, 0)
    expect(mReq).toHaveBeenCalledWith(expect.stringContaining('logs'))
  })
})

describe('customerService API', () => {
  beforeEach(() => {
    mReq.mockClear()
  })

  it('customerServiceChat', async () => {
    await customerService.customerServiceChat({ message: 'hi' })
    expect(mReq).toHaveBeenCalledWith('/api/customer-service/chat', expect.objectContaining({ method: 'POST' }))
  })

  it('posts a customer decision to the original issue with the complete request', async () => {
    const body = { decision: 'resolved', note: '已复测原链接。', idempotency_key: 'decision-77' } as const
    await customerService.customerServiceIssueDecision(77, body)
    expect(mReq).toHaveBeenCalledWith('/api/customer-service/issues/77/decision', expect.objectContaining({
      method: 'POST', body: JSON.stringify(body),
    }))
  })

  it('customerServiceSessions', async () => {
    await customerService.customerServiceSessions()
    expect(mReq).toHaveBeenCalledWith('/api/customer-service/sessions', expect.objectContaining({ timeoutMs: 15_000 }))
  })

  it('customerServiceSessionDetail', async () => {
    await customerService.customerServiceSessionDetail(1)
    expect(mReq).toHaveBeenCalledWith('/api/customer-service/sessions/1', expect.objectContaining({ timeoutMs: 15_000 }))
  })

  it('customerServiceTickets with status', async () => {
    await customerService.customerServiceTickets('open')
    expect(mReq).toHaveBeenCalledWith(expect.stringContaining('tickets?status=open'), expect.objectContaining({ timeoutMs: 15_000 }))
  })

  it('customerServiceTicketDetail', async () => {
    await customerService.customerServiceTicketDetail(1)
    expect(mReq).toHaveBeenCalledWith('/api/customer-service/tickets/1', expect.objectContaining({ timeoutMs: 15_000 }))
  })

  it('customerServiceTicketTranscript', async () => {
    await customerService.customerServiceTicketTranscript(1)
    expect(mReq).toHaveBeenCalledWith('/api/customer-service/tickets/1?include_transcript=true', { timeoutMs: 15_000 })
  })

  it('reads an older transcript page and a separately authenticated screenshot', async () => {
    const { signal } = new AbortController()
    await customerService.customerServiceTicketTranscript(1, 31, signal)
    await customerService.customerServiceTicketTranscriptImage(1, 24, signal)
    expect(mReq).toHaveBeenCalledWith(
      '/api/customer-service/tickets/1?include_transcript=true&transcript_before_id=31',
      { timeoutMs: 15_000, signal },
    )
    expect(mBlob).toHaveBeenCalledWith(
      '/api/customer-service/tickets/1?transcript_image_message_id=24', { method: 'GET', signal },
    )
  })

  it('customerServiceActions', async () => {
    await customerService.customerServiceActions(1)
    expect(mReq).toHaveBeenCalledWith(expect.stringContaining('actions'), expect.objectContaining({ timeoutMs: 15_000 }))
  })

  it('customerServiceStandards', async () => {
    await customerService.customerServiceStandards()
    expect(mReq).toHaveBeenCalledWith('/api/customer-service/standards', expect.objectContaining({ timeoutMs: 15_000 }))
  })

  it('customerServiceCreateStandard', async () => {
    await customerService.customerServiceCreateStandard({ name: 's1' })
    expect(mReq).toHaveBeenCalledWith('/api/customer-service/standards', expect.objectContaining({ method: 'POST' }))
  })

  it('customerServiceUpdateStandard', async () => {
    await customerService.customerServiceUpdateStandard(1, { name: 's2' })
    expect(mReq).toHaveBeenCalledWith('/api/customer-service/standards/1', expect.objectContaining({ method: 'PUT' }))
  })

  it('customerServiceIntegrations', async () => {
    await customerService.customerServiceIntegrations()
    expect(mReq).toHaveBeenCalledWith('/api/customer-service/integrations')
  })

  it('customerServiceCreateIntegration', async () => {
    await customerService.customerServiceCreateIntegration({ type: 'slack' })
    expect(mReq).toHaveBeenCalledWith('/api/customer-service/integrations', expect.objectContaining({ method: 'POST' }))
  })

  it('customerServiceUpdateIntegration', async () => {
    await customerService.customerServiceUpdateIntegration(1, { type: 'wechat' })
    expect(mReq).toHaveBeenCalledWith('/api/customer-service/integrations/1', expect.objectContaining({ method: 'PUT' }))
  })
})

describe('butler API', () => {
  beforeEach(() => {
    mReq.mockClear()
  })

  it.each(['headers', 'body', 'intake', 'json'])('ends a stalled public %s request even when abort is ignored', async phase => {
    vi.useFakeTimers()
    try {
      const cancel = vi.fn()
      const response = new Response(new ReadableStream({ cancel }), { headers: { 'Content-Type': 'text/event-stream' } })
      let connect!: (value: Response) => void
      if (phase === 'intake' || phase === 'json') mReq.mockReturnValueOnce(new Promise(() => {}))
      else vi.mocked(requestStreamResponse).mockReturnValueOnce(phase === 'body' ? Promise.resolve(response)
        : new Promise<Response>(resolve => { connect = resolve }))
      const content = vi.fn()
      const pending = phase === 'intake' ? butler.agentCorpIntakeFill({ message: '预填' })
        : butler.agentCorpChat({ messages: [] }, undefined, phase === 'json' ? undefined : content)
      const failed = vi.fn()
      void pending.catch(failed)
      await vi.advanceTimersByTimeAsync(phase === 'intake' ? 12_000 : phase === 'json' ? 100_000 : 105_000)
      expect(failed).toHaveBeenCalledWith(expect.objectContaining({ status: 408 }))
      if (phase === 'headers') connect(response)
      await vi.advanceTimersByTimeAsync(0)
      if (phase === 'headers' || phase === 'body') expect(cancel).toHaveBeenCalledOnce()
      expect(content).not.toHaveBeenCalled()
    } finally { vi.useRealTimers() }
  })

  it('delivers UTF-8 body deltas before the result, across fragmented and combined SSE frames', async () => {
    let send!: ReadableStreamDefaultController<Uint8Array>
    const stream = new ReadableStream<Uint8Array>({ start(controller) { send = controller } })
    vi.mocked(requestStreamResponse).mockResolvedValueOnce(new Response(stream, {
      headers: { 'Content-Type': 'text/event-stream' },
    }))
    const encoder = new TextEncoder()
    const frame = (event: unknown) => 'data: ' + JSON.stringify(event) + '\r\n\r\n'
    const previews: string[] = []
    let sawFirst!: () => void
    const first = new Promise<void>(resolve => { sawFirst = resolve })
    const answer = butler.agentCorpChat({ messages: [] }, undefined, text => {
      previews.push(text)
      sawFirst()
    })
    const bytes = encoder.encode(frame({ type: 'delta', text: '你好' }))
    const split = bytes.indexOf(encoder.encode('你')[0]) + 1
    send.enqueue(bytes.slice(0, split))
    send.enqueue(bytes.slice(split))
    await first
    expect(previews).toEqual(['你好'])
    const result = { content: '你好，欢迎。', success: true }
    send.enqueue(encoder.encode(frame({ type: 'reset' }) + frame({ type: 'delta', text: '您好' })
      + frame({ type: 'delta', text: '，欢迎。' }) + frame({ type: 'result', result })))
    send.close()
    await expect(answer).resolves.toEqual(result)
    expect(previews).toEqual(['你好', '', '您好', '您好，欢迎。'])
  })

  it('aborts the public fetch when the visitor stops a turn', async () => {
    const controller = new AbortController()
    let transportSignal!: AbortSignal
    vi.mocked(requestStreamResponse).mockImplementationOnce(async (_path, options) =>
      new Promise((_resolve, reject) => {
        transportSignal = options!.signal!
        transportSignal.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')))
      }))
    const answer = butler.agentCorpChat({ messages: [] }, undefined, vi.fn(), controller.signal)
    expect(transportSignal.aborted).toBe(false)
    controller.abort()
    await expect(answer).rejects.toMatchObject({ name: 'AbortError' })
    expect(transportSignal.aborted).toBe(true)
  })

  it('treats EOF after a delta as an incomplete reply', async () => {
    vi.mocked(requestStreamResponse).mockResolvedValueOnce(new Response('data: {"type":"delta","text":"部分正文"}\n\n', {
      headers: { 'Content-Type': 'text/event-stream' },
    }))
    const onContent = vi.fn()
    await expect(butler.agentCorpChat({ messages: [] }, undefined, onContent)).rejects.toMatchObject({ status: 503 })
    expect(onContent).toHaveBeenCalledWith('部分正文')
  })

  it('agentButlerChat', async () => {
    await butler.agentButlerChat({ messages: [], request_id: 'butler-turn-1' })
    expect(mReq).toHaveBeenCalledWith('/api/agent/butler/chat', expect.objectContaining({ method: 'POST' }))
  })

  it('agentButlerChatStream', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(() => Promise.resolve(new Response())),
    )
    const res = await butler.agentButlerChatStream({ messages: [], request_id: 'butler-turn-1' })
    expect(res).toBeDefined()
    expect(fetch).toHaveBeenCalledWith('/api/agent/butler/chat/stream', expect.objectContaining({ method: 'POST' }))
  })

  it('listButlerSkills', async () => {
    await butler.listButlerSkills()
    expect(mReq).toHaveBeenCalledWith('/api/agent/butler/skills')
  })

  it('recordButlerAction', async () => {
    await butler.recordButlerAction({ route: '/', action: 'click', risk: 'low', status: 'success' })
    expect(mReq).toHaveBeenCalledWith('/api/agent/butler/actions', expect.objectContaining({ method: 'POST' }))
  })

  it('updateButlerSkillActive', async () => {
    await butler.updateButlerSkillActive(1, true)
    expect(mReq).toHaveBeenCalledWith('/api/agent/butler/skills/1', expect.objectContaining({ method: 'PATCH' }))
  })

  it('butlerOrchestrateStart', async () => {
    await butler.butlerOrchestrateStart({ target_type: 'mod', target_id: 'm1', brief: 'test' })
    expect(mReq).toHaveBeenCalledWith('/api/agent/butler/orchestrate', expect.objectContaining({ method: 'POST' }))
  })

  it('butlerAllHandsReportStartSession', async () => {
    await butler.butlerAllHandsReportStartSession({ employee_ids: ['e1'] })
    expect(mReq).toHaveBeenCalledWith('/api/agent/butler/all-hands-report/sessions', expect.objectContaining({ method: 'POST' }))
  })

  it('butlerAllHandsReport', async () => {
    await butler.butlerAllHandsReport({ employee_ids: ['e1'] })
    expect(mReq).toHaveBeenCalledWith('/api/agent/butler/all-hands-report', expect.objectContaining({ method: 'POST' }))
  })
})
