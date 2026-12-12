import { createHash } from 'node:crypto'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import agentRunsApi from '@/api/agentRuns'
import * as downloads from '@/utils'
import { readAgentArtifactDownloads } from '@/utils/agentArtifactDownloads'
import { updateProductReadAccountScope } from '@/utils/productReadAccountScope'
import AgentArtifactDownloadList from './AgentArtifactDownloadList.vue'

enableAutoUnmount(afterEach)
const content = 'verified result'
const checksum = (bytes: string) => createHash('sha256').update(bytes).digest('hex')
const file = {
  run_id: 'run-child', artifact_id: 'xlsx_verified', artifact_type: 'file' as const,
  name: 'result.xlsx', uri: '/api/agent/runs/run-child/artifacts/xlsx_verified',
  metadata: { sha256: checksum(content), size_bytes: content.length },
}
function response(bytes = content): Response {
  return new Response(bytes, { headers: {
    'Content-Type': 'application/octet-stream',
    'X-Artifact-SHA256': checksum(bytes), 'X-Artifact-Size': String(bytes.length),
  } })
}

describe('verified artifact delivery', () => {
  afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals() })

  it('retains the verified checksum and byte count through the file projection', () => {
    expect(readAgentArtifactDownloads([file])).toEqual([file])
  })

  it('does not silently overwrite the expected run or malformed integrity metadata', () => {
    expect(readAgentArtifactDownloads([{ ...file, run_id: 'different' }], 'run-child')).toEqual([])
    expect(readAgentArtifactDownloads([{ ...file, metadata: { sha256: 'invalid' } }])).toEqual([])
    expect(readAgentArtifactDownloads([{ ...file, metadata: { ...file.metadata, size_bytes: -1 } }])).toEqual([])
  })

  it('saves only the bytes matching the original receipt', async () => {
    const download = vi.spyOn(agentRunsApi, 'downloadArtifact').mockResolvedValue(response())
    const save = vi.spyOn(downloads, 'downloadBlob').mockImplementation(() => {})
    const wrapper = mount(AgentArtifactDownloadList, { props: { files: [file], scope: 'turn-1' } })
    await wrapper.get('button').trigger('click')
    await vi.waitFor(() => expect(save).toHaveBeenCalledOnce())
    expect(download).toHaveBeenCalledExactlyOnceWith(file.run_id, file.artifact_id, expect.any(AbortSignal))
    expect(save.mock.calls[0]?.[0].size).toBe(content.length)
    expect(save.mock.calls[0]?.[1]).toBe(file.name)
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
  })

  it.each(['changed bytes', 'wrong size', 'wrong transport digest', 'missing digest'])('rejects %s before creating a download', async failure => {
    const selected = failure === 'missing digest' ? { ...file, metadata: undefined }
      : failure === 'wrong size' ? { ...file, metadata: { ...file.metadata, size_bytes: 1 } } : file
    const reply = response(failure === 'changed bytes' ? 'changed result' : content)
    if (failure === 'wrong transport digest') reply.headers.set('X-Artifact-SHA256', 'invalid')
    if (failure === 'missing digest') reply.headers.delete('X-Artifact-SHA256')
    vi.spyOn(agentRunsApi, 'downloadArtifact').mockResolvedValue(reply)
    const save = vi.spyOn(downloads, 'downloadBlob').mockImplementation(() => {})
    const wrapper = mount(AgentArtifactDownloadList, { props: { files: [selected], scope: 'turn-1' } })
    await wrapper.get('button').trigger('click')
    await vi.waitFor(() => expect(wrapper.find('[role="alert"]').exists()).toBe(true))
    expect(save).not.toHaveBeenCalled()
  })

  it('validates an older history row against the current server checksum', async () => {
    vi.spyOn(agentRunsApi, 'downloadArtifact').mockResolvedValue(response())
    const save = vi.spyOn(downloads, 'downloadBlob').mockImplementation(() => {})
    const wrapper = mount(AgentArtifactDownloadList, { props: { files: [{ ...file, metadata: undefined }], scope: 'turn-1' } })
    await wrapper.get('button').trigger('click')
    await vi.waitFor(() => expect(save).toHaveBeenCalledOnce())
  })

  it.each([content, 'changed result'])('checks LAN HTTP bytes without WebCrypto: %s', async bytes => {
    vi.stubGlobal('crypto', undefined)
    vi.spyOn(agentRunsApi, 'downloadArtifact').mockResolvedValue(response(bytes))
    const save = vi.spyOn(downloads, 'downloadBlob').mockImplementation(() => {})
    const wrapper = mount(AgentArtifactDownloadList, { props: { files: [file], scope: 'turn-1' } })
    await wrapper.get('button').trigger('click')
    if (bytes === content) {
      await vi.waitFor(() => expect(save).toHaveBeenCalledOnce())
      expect(save.mock.calls[0]?.[0].size).toBe(content.length)
    } else {
      await vi.waitFor(() => expect(wrapper.find('[role="alert"]').exists()).toBe(true))
      expect(save).not.toHaveBeenCalled()
    }
  })

  it.each(['account', 'receipt', 'unmount'])('discards an in-flight download after %s changes', async change => {
    let resolve!: (reply: Response) => void
    const pending = vi.spyOn(agentRunsApi, 'downloadArtifact').mockReturnValue(new Promise(done => { resolve = done }))
    const save = vi.spyOn(downloads, 'downloadBlob').mockImplementation(() => {})
    const wrapper = mount(AgentArtifactDownloadList, { props: { files: [file], scope: 'turn-1' } })
    await wrapper.get('button').trigger('click')
    if (change === 'account') updateProductReadAccountScope({ localUserId: 'another-owner' })
    if (change === 'receipt') await wrapper.setProps({ files: [{ ...file, metadata: { ...file.metadata, sha256: checksum('changed') } }] })
    if (change === 'unmount') wrapper.unmount()
    expect(pending.mock.calls[0][2]?.aborted).toBe(true)
    resolve(response())
    await flushPromises()
    expect(save).not.toHaveBeenCalled()
  })

  it.each(['headers', 'bytes'])('releases all buttons after stalled %s and discards late bytes', async phase => {
    vi.useFakeTimers()
    try {
      let late!: () => void
      const first = response()
      const firstReply = phase === 'headers'
        ? new Promise<Response>(resolve => { late = () => resolve(first) })
        : Promise.resolve(first)
      if (phase === 'bytes') {
        vi.spyOn(first, 'arrayBuffer').mockImplementation(() => new Promise<ArrayBuffer>(resolve => {
          late = () => resolve(new TextEncoder().encode(content).buffer)
        }))
      }
      const download = vi.spyOn(agentRunsApi, 'downloadArtifact')
        .mockReturnValueOnce(firstReply).mockResolvedValueOnce(response())
      const save = vi.spyOn(downloads, 'downloadBlob').mockImplementation(() => {})
      const other = {...file, artifact_id: 'other', uri: file.uri + '-other', name: 'other.xlsx'}
      const wrapper = mount(AgentArtifactDownloadList, {props: {files: [file, other], scope: 'turn-1'}})
      const buttons = wrapper.findAll('button')
      await buttons[0].trigger('click')
      await flushPromises()
      await vi.advanceTimersByTimeAsync(120_001)
      expect(wrapper.get('[role=alert]').text()).toContain('超时')
      expect(download).toHaveBeenCalledOnce()
      expect(download.mock.calls[0][2]?.aborted).toBe(true)
      expect(buttons[1].attributes('disabled')).toBeUndefined()
      await buttons[1].trigger('click')
      await flushPromises()
      late()
      await flushPromises()
      expect(save).toHaveBeenCalledExactlyOnceWith(expect.any(Blob), other.name)
    } finally { vi.useRealTimers() }
  })
})
