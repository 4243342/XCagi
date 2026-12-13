<template>
  <div class="queued-task-feedback">
    <button v-if="!open && available" :disabled="busy" type="button" class="btn btn-secondary btn-sm" @click="open = true">
      {{ artifactVersion ? '反馈此版本 · ' + artifactVersion.sha256.slice(0, 12) : '补充原任务' }}
    </button>
    <form v-if="open && available" @submit.prevent="submit">
      <label>补充要求
        <textarea v-model="message" rows="2" :aria-invalid="tooLong" :readonly="busy || !!submittedText" />
      </label>
      <p v-if="tooLong" role="alert">补充要求最多 16000 个字符，请缩短后再提交。</p>
      <button type="submit" class="btn btn-primary btn-sm" :disabled="busy || tooLong || !message.trim()">
        {{ checking ? '核对中…' : busy ? '提交中…' : requestId ? '重试此次补充' : '提交补充' }}
      </button>
      <button type="button" class="btn btn-secondary btn-sm" :disabled="busy" @click="open = false">收起</button>
    </form>
    <button v-if="recheckSession?.current()" type="button" class="btn btn-secondary btn-sm" :disabled="busy" @click="recheck">
      {{ busy ? '核对中…' : '重新核对原任务' }}
    </button>
    <p v-if="notice" role="status">{{ notice }}</p>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { agentRunsApi, type AgentRunResponse, type FeedbackArtifactVersion } from '@/api/agentRuns'
import { captureAuthSession } from '@/utils/authSessionCache'
import { readWithDeadline } from '@/utils/readDeadline'
import { createTraceId } from '@/utils/networkStability'
import { taskStatusLabel } from '@/utils/taskWorkspacePresentation'

const props = defineProps<{ runId: string; turnId: string; sessionId: string; scopeKey: string; artifactVersion?: FeedbackArtifactVersion }>()
const open = ref(false)
const busy = ref(false)
const checking = ref(false)
const available = ref(true)
type StatusCheck = {
  current: () => boolean
  notice: string
  outcome: 'pending' | 'acknowledged' | 'conflict' | 'denied' | 'uncertain'
}
// A running snapshot cannot undo these explicit refusals.
const refusalNotices = new Map([
  ['reconciliation_required', '原任务的记录尚需核对，请查看任务详情，勿重复提交。'],
  ['request_limit', '原任务已达到请求上限，请查看原任务的进度和回执。'],
  ['artifact_version_unavailable', '此文件版本已不可用，请刷新原任务并核对文件版本。'],
  ['owner_changed', '任务归属或授权已变化，请核对当前账号和业务范围。'],
  ['run_inactive', '原任务已结束，无法继续补充。'],
])
const recheckSession = ref<StatusCheck>()
const message = ref('')
// The host measures the submitted text in Unicode code points.
const tooLong = computed(() => Array.from(message.value.trim()).length > 16_000)
const submittedText = ref('')
const notice = ref('')
// The parent keys this instance by account, Mod, conversation, turn and run.
// Only the retry ID is retained across reloads. The user's text stays in the form.
const target = [props.scopeKey, props.turnId, props.runId]
if (props.artifactVersion) target.push(props.artifactVersion.run_id, props.artifactVersion.artifact_id, props.artifactVersion.sha256)
const storageKey = 'xcagi_queued_feedback_' + JSON.stringify(target)
const requestId = ref('')
try { requestId.value = sessionStorage.getItem(storageKey) || '' } catch { /* In-memory retry remains available. */ }
const restoredId = requestId.value
const restoredNotice = '上次补充尚未读到回执，重填原文后将先核对原任务。'
let active = true
if (restoredId) {
  notice.value = restoredNotice
  const currentAccount = captureAuthSession()
  recheckSession.value = { current: () => active && currentAccount(), outcome: 'pending', notice: restoredNotice }
}
let feedbackRequest: AbortController | undefined
let statusRead: AbortController | undefined
watch(captureAuthSession(), () => {
  feedbackRequest?.abort()
  statusRead?.abort()
  available.value = busy.value = checking.value = false
  message.value = submittedText.value = notice.value = ''
  recheckSession.value = undefined
}, { flush: 'sync' })
onBeforeUnmount(() => {
  active = false
  feedbackRequest?.abort()
  statusRead?.abort()
})

function remember(id: string) {
  requestId.value = id
  try {
    if (id) sessionStorage.setItem(storageKey, id)
    else sessionStorage.removeItem(storageKey)
  } catch { /* The active form still holds the same request ID. */ }
}

function matchesReceipt(receipt: AgentRunResponse['feedback_receipt'], id: string) {
  const version = props.artifactVersion
  return !!receipt && receipt.request_id === id && typeof receipt.event_id === 'string' && !!receipt.event_id.trim()
    && (version ? receipt.artifact_version?.run_id === version.run_id
      && receipt.artifact_version.artifact_id === version.artifact_id
      && receipt.artifact_version.sha256 === version.sha256 : receipt.artifact_version === undefined)
}

async function submit() {
  const text = message.value.trim()
  if (!text || tooLong.value || busy.value || !available.value) return
  const currentAccount = captureAuthSession()
  const current = () => active && currentAccount()
  const id = requestId.value || 'feedback_' + createTraceId()
  // A late receipt or a change of turn can arrive while the form stays open.
  if (requestId.value) {
    busy.value = true
    await readStatus({
      current, outcome: 'pending',
      notice: id === restoredId ? restoredNotice : '尚未确认上次补充，先核对原任务。',
    })
    if (!current() || !available.value || requestId.value !== id) return
  }
  remember(id)
  recheckSession.value = undefined
  submittedText.value = text
  busy.value = true
  let outcome: StatusCheck['outcome'] = 'uncertain'
  try {
    const version = props.artifactVersion
    feedbackRequest = new AbortController()
    // The HTTP timeout may not cover adapter setup or a delayed response body.
    // Preserve this request ID until the matching durable receipt is confirmed.
    const result = await readWithDeadline(
      signal => agentRunsApi.sendQueuedFeedback(props.runId, props.turnId, text, id, version, signal),
      15_000,
      '补充回执等待超时',
      feedbackRequest,
    )
    if (!current()) return
    if (result?.success !== true || result.data?.run_id !== props.runId || !matchesReceipt(result.feedback_receipt, id)) {
      throw new Error('missing_feedback_receipt')
    }
    outcome = 'acknowledged'
    remember('')
    open.value = false
    message.value = submittedText.value = ''
    notice.value = '原任务已收到补充，将在安全检查点读取。'
  } catch (error) {
    if (!current()) return
    const code = (error as { status?: number })?.status
    if (code === 409 || code === 401 || code === 403 || code === 404) {
      available.value = false
      outcome = code === 409 ? 'conflict' : 'denied'
      const data = (error as { data?: { error_code?: string } })?.data
      const refusal = code === 409 && refusalNotices.get(data?.error_code ?? '')
      if (refusal) {
        outcome = 'denied'
        notice.value = refusal
      } else if (code === 409 && data?.error_code === 'feedback_content_conflict') {
        // Only a confirmed mismatch permits correcting a retyped message.
        submittedText.value = ''
        notice.value = '补充内容或文件版本不一致，请核对原文和版本后用原编号重试。'
      } else {
        notice.value = '此次提交未取得反馈回执。'
      }
    } else {
      notice.value = '未读到反馈回执。'
    }
  } finally {
    feedbackRequest = undefined
    if (current()) await readStatus({ current, notice: notice.value, outcome })
  }
}

async function recheck() {
  const check = recheckSession.value
  if (busy.value || !check?.current()) return
  busy.value = true
  await readStatus(check)
}

async function readStatus(check: StatusCheck) {
  const { current } = check
  checking.value = true
  notice.value = check.notice
  try {
    statusRead = new AbortController()
    const lookup = check.outcome === 'pending' || check.outcome === 'uncertain' ? requestId.value : ''
    const latest = await readWithDeadline(
      signal => lookup ? agentRunsApi.getRun(props.runId, signal, lookup) : agentRunsApi.getRun(props.runId, signal),
      12_000,
      '原任务状态读取超时',
      statusRead,
    )
    if (!current()) return
    if (latest?.success !== true || latest.data?.run_id !== props.runId || typeof latest.data.status !== 'string' || !latest.data.status.trim()) {
      throw new Error('missing_run_status')
    }
    recheckSession.value = undefined
    const status = latest.data.status.trim()
    if (check.outcome !== 'denied') {
      const activeRun = status === 'queued' || status === 'running'
      const target = latest.feedback_target
      available.value = activeRun && target?.turn_id === props.turnId && target.session_id === props.sessionId
      if (lookup && latest.feedback_reconciliation_required) {
        available.value = false
        recheckSession.value = check
        notice.value = '原补充记录与回执不一致，请重新核对原任务，暂不重发。'
        return
      }
      if (available.value && lookup && latest.feedback_receipt !== undefined) {
        if (!matchesReceipt(latest.feedback_receipt, lookup)) {
          available.value = false
          recheckSession.value = check
          notice.value = '回执与原补充不一致，请重新核对原任务，暂不重发。'
          return
        }
        remember('')
        open.value = false
        submittedText.value = ''
        if (lookup !== restoredId) message.value = ''
        notice.value = '已核对回执，原编号的补充已收到，未再次发送。'
        if (message.value) notice.value += ' 本次重填内容保留为未发送草稿。'
        return
      }
      if (activeRun && !available.value) notice.value += ' 暂时无法确认原会话和轮次，请重新核对原任务。'
      if (!available.value && !['completed', 'succeeded', 'failed', 'cancelled', 'rejected', 'timed_out', 'skipped'].includes(status)) {
        recheckSession.value = check
      }
      if (available.value && check.outcome === 'uncertain') notice.value += '可用原内容重试。'
      notice.value += ' 当前状态为' + taskStatusLabel(status) + '。'
    }
  } catch (error) {
    if (!current()) return
    const code = (error as { status?: number })?.status
    const denied = check.outcome === 'denied' || [401, 403, 404].includes(Number(code))
    // A failed status read is not a receipt. Keep the original retry identity
    // and allow a separate read without sending the feedback again.
    available.value = available.value && !denied && check.outcome === 'uncertain'
    recheckSession.value = denied ? undefined : check
    notice.value += ' 暂时无法读取原任务状态。'
  } finally {
    statusRead = undefined
    if (current()) busy.value = checking.value = false
  }
}
</script>

<style scoped>
.queued-task-feedback form { display: grid; grid-template-columns: auto auto 1fr; gap: .4rem; }
.queued-task-feedback label { display: grid; gap: .2rem; grid-column: 1 / -1; }
.queued-task-feedback textarea { width: 100%; box-sizing: border-box; }
.queued-task-feedback p { margin: .4rem 0; }
</style>
