import { ref } from 'vue'
import { api } from '@/api'
import { apiUrl } from '@/utils/apiBase'
import { AuthenticatedEventStream } from '@/utils/authenticatedEventStream'
import { appAlert } from '@/utils/appDialog'

export function useXcmaxSync({ recentErrors }) {
  const syncing = ref(false)
  const syncStatus = ref(statusSnapshot())
  let statusRevision = 0
  function statusSnapshot(data = {}, state = 'unknown') {
    const peer = data.peer_configured === false ? '未配对'
      : data.last_pull_ok === false ? '拉取失败' : data.last_pull_ok === true ? '上次拉取成功' : '尚未确认'
    return { state, peer, peerConfigured: data.peer_configured, lastPullOk: data.last_pull_ok,
      lastPullAt: data.last_pull_at ? new Date(data.last_pull_at).toLocaleString() : null,
      healthy: data.healthy, localCursor: data.local_cursor, remoteCursor: data.remote_cursor,
      outboxCount: data.outbox_count, outboxFailedCount: data.outbox_failed_count,
      inboxPendingCount: data.inbox_pending_count, lastReceivedAt: data.last_received_at, conflictCount: data.conflict_count }
  }
  const conflicts = ref([])

  async function loadSyncStatus() {
    const revision = ++statusRevision
    syncStatus.value = statusSnapshot({}, 'loading')
    try {
      const r = await api.get('/api/xcmax/sync/status')
      if (!r?.success || typeof r?.data?.healthy !== 'boolean' || r.data.note) throw new Error('同步状态不可用')
      if (revision === statusRevision) syncStatus.value = statusSnapshot(r.data, 'ready')
    } catch {
      if (revision === statusRevision) syncStatus.value = statusSnapshot({}, 'error')
    }
  }

  async function triggerPush() {
    if (syncing.value) return
    syncing.value = true
    try {
      const res = await api.post('/api/xcmax/sync/push', {})
      const d = res?.data
      if (!d || d.note || ![d.sent, d.failed, d.total_pending].every(isCount)
        || d.sent + d.failed > d.total_pending) {
        throw new Error('同步推送回执未确认')
      }
      await loadSyncStatus()
      if (res.success !== true || d.failed || d.sent !== d.total_pending) {
        const unattempted = d.total_pending - d.sent - d.failed
        const message = `本批推送未完成：已确认 ${d.sent} 条，失败 ${d.failed} 条，未尝试 ${unattempted} 条`
        recentErrors.value.unshift({ time: new Date().toLocaleTimeString(), message })
        await appAlert(message)
        return
      }
      await appAlert(`本批推送完成：已确认 ${d.sent} 条`)
    } catch (e) {
      recentErrors.value.unshift({ time: new Date().toLocaleTimeString(), message: `同步推送失败: ${e.message}` })
      await appAlert('推送失败: ' + (e.message || '未知错误'))
    } finally {
      syncing.value = false
    }
  }

  const isCount = value => Number.isInteger(value) && value >= 0

  async function triggerPull() {
    if (syncing.value) return
    syncing.value = true
    try {
      const res = await api.post('/api/xcmax/sync/pull', {})
      const d = res?.data
      if (!d?.pull || typeof d.pull !== 'object' || 'error' in d.pull || !isCount(d.pull.pulled)) {
        throw new Error('远端同步拉取未确认')
      }
      await loadSyncStatus()
      const apply = d.apply
      if (res.success !== true || apply?.errors !== 0 || !isCount(apply.applied) || !isCount(apply.conflicts)) {
        const applied = isCount(apply?.applied) ? `已应用 ${apply.applied} 条` : '应用数待核对'
        const conflicts = isCount(apply?.conflicts) ? `冲突 ${apply.conflicts} 条` : '冲突数待核对'
        const message = `远端已获取 ${d.pull.pulled} 条，本地应用未完成（${applied}，${conflicts}）`
        recentErrors.value.unshift({ time: new Date().toLocaleTimeString(), message })
        await appAlert(message)
        return
      }
      await appAlert(`拉取完成：获取 ${d.pull.pulled} 条，应用 ${apply.applied} 条，冲突 ${apply.conflicts} 条`)
    } catch (e) {
      recentErrors.value.unshift({ time: new Date().toLocaleTimeString(), message: `拉取失败: ${e.message}` })
      await appAlert('拉取失败: ' + (e.message || '未知错误'))
    } finally {
      syncing.value = false
    }
  }

  async function loadConflicts() {
    try {
      const r = await api.get('/api/xcmax/sync/conflicts', { limit: 50 })
      if (r?.success) conflicts.value = r.data || []
    } catch { conflicts.value = [] }
  }

  async function resolveConflict(id, action) {
    try {
      const res = await api.post(`/api/xcmax/sync/conflicts/${id}/resolve`, { action })
      if (res?.success) {
        conflicts.value = conflicts.value.filter(c => c.id !== id)
        await loadSyncStatus()
      }
    } catch (e) {
      recentErrors.value.unshift({ time: new Date().toLocaleTimeString(), message: `解决冲突失败: ${e.message}` })
    }
  }

  let syncEventSource = null
  let syncStreamReconnectTimer = null
  let syncStreamReconnectDelay = 3000
  let syncStreamActive = false
  let syncStreamCreatedAt = 0

  function startSyncStream() {
    if (syncEventSource) return
    syncStreamActive = true
    const cursorParam = syncStatus.value.localCursor ?? 0
    const url = apiUrl(`/api/xcmax/sync/stream?view=status&since_cursor=${cursorParam}`)
    const source = new AuthenticatedEventStream(url)
    syncEventSource = source
    syncStreamCreatedAt = Date.now()
    source.addEventListener('message', (e) => {
      if (source !== syncEventSource || !syncStreamActive) return
      try {
        const data = JSON.parse(e.data)
        if (data?.type === 'connected') {
          syncStreamReconnectDelay = 3000
        }
        if (data?.type === 'error') {
          ++statusRevision
          syncStatus.value = statusSnapshot({}, 'error')
        }
        if (data?.type === 'heartbeat' && typeof data?.status?.healthy === 'boolean') {
          ++statusRevision
          syncStatus.value = data.status.note ? statusSnapshot({}, 'error') : statusSnapshot(data.status, 'ready')
        }
      } catch { /* Ignore malformed events or an already closed stream. */ }
    })
    source.addEventListener('stream.unauthorized', () => {
      if (source !== syncEventSource || !syncStreamActive) return
      stopSyncStream()
      syncStatus.value = statusSnapshot({}, 'error')
    })
    source.onerror = () => {
      if (source !== syncEventSource || !syncStreamActive) return
      ++statusRevision
      syncStatus.value = statusSnapshot({}, 'error')
      const es = syncEventSource
      syncEventSource = null
      if (es) {
        try { es.close() } catch { /* Ignore malformed events or an already closed stream. */ }
      }
      if (!syncStreamActive) return
      if (syncStreamReconnectTimer != null) return
      syncStreamReconnectTimer = window.setTimeout(() => {
        syncStreamReconnectTimer = null
        if (syncStreamActive) startSyncStream()
      }, syncStreamReconnectDelay)
      syncStreamReconnectDelay = Math.min(syncStreamReconnectDelay * 2, 30000)
    }
  }

  function stopSyncStream() {
    ++statusRevision
    syncStatus.value = statusSnapshot()
    syncStreamActive = false
    if (syncStreamReconnectTimer != null) {
      clearTimeout(syncStreamReconnectTimer)
      syncStreamReconnectTimer = null
    }
    const age = Date.now() - syncStreamCreatedAt
    if (age < 2000 && syncEventSource) {
      const es = syncEventSource
      syncEventSource = null
      setTimeout(() => { try { es.close() } catch { /* Ignore malformed events or an already closed stream. */ } }, 500)
    } else {
      syncEventSource?.close()
      syncEventSource = null
    }
  }

  return {
    syncing,
    syncStatus,
    conflicts,
    loadSyncStatus,
    triggerPush,
    triggerPull,
    loadConflicts,
    resolveConflict,
    startSyncStream,
    stopSyncStream,
  }
}
