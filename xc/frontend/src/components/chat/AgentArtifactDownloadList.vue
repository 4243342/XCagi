<template>
  <div v-if="files.length" class="agent-artifact-downloads" aria-label="下载文件">
    <template v-for="file in files" :key="file.uri">
      <button
        type="button"
        class="btn btn-primary btn-sm"
        :disabled="Boolean(downloadingId)"
        @click.stop="download(file)"
      >{{ downloadingId === file.uri ? '正在下载…' : `下载 ${file.name}` }}</button>
      <slot :file="file" />
    </template>
    <p v-if="downloadError" role="alert">{{ downloadError }}</p>
  </div>
</template>

<script setup lang="ts">
import { onBeforeUnmount, ref, watch } from 'vue'
import agentRunsApi from '@/api/agentRuns'
import { readWithDeadline } from '@/utils/readDeadline'
import { downloadBlob } from '@/utils'
import { ArtifactDownloadIntegrityError, verifiedArtifactDownload, type AgentArtifactDownload } from '@/utils/agentArtifactDownloads'
import { getAuthSessionEpoch } from '@/utils/authSessionCache'
import { readActiveModIdFromStorage } from '@/utils/chatStorageKeys'
import { productReadScopeKey } from '@/utils/productReadAccountScope'

const props = defineProps<{ files: AgentArtifactDownload[]; scope: string }>()
const downloadingId = ref('')
const downloadError = ref('')
let active: AbortController | undefined
function retireDownload(): void {
  active?.abort()
  active = undefined
  downloadingId.value = ''
  downloadError.value = ''
}
const scopeKey = () => JSON.stringify([props.scope, props.files.map(file => [file.uri, file.metadata]),
  getAuthSessionEpoch(), productReadScopeKey(readActiveModIdFromStorage())])
watch(scopeKey, retireDownload, { flush: 'sync' })
onBeforeUnmount(retireDownload)

async function download(file: AgentArtifactDownload): Promise<void> {
  if (downloadingId.value || !props.files.includes(file)) return
  const requestedScope = scopeKey()
  const controller = new AbortController()
  active = controller
  const isCurrent = () => active === controller && requestedScope === scopeKey()
  downloadingId.value = file.uri
  downloadError.value = ''
  try {
    const blob = await readWithDeadline(async signal => {
      const response = await agentRunsApi.downloadArtifact(file.run_id, file.artifact_id, signal)
      signal.throwIfAborted()
      if (!isCurrent()) return
      return verifiedArtifactDownload(response, file)
    }, 120_000, '文件下载超时，请重试。', controller)
    if (blob && isCurrent()) downloadBlob(blob, file.name)
  } catch (error) {
    if (isCurrent()) {
      downloadError.value = error instanceof ArtifactDownloadIntegrityError ? error.message
        : controller.signal.aborted ? '文件下载超时，请重试。' : '下载失败，请重试。'
    }
  } finally {
    if (active === controller) {
      active = undefined
      downloadingId.value = ''
    }
  }
}
</script>
