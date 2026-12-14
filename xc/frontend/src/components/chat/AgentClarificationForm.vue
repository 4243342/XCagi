<template>
  <form v-if="currentAccount()" class="agent-clarification" @submit.prevent="submit">
    <p>{{ question.question }}</p>
    <p v-if="question.input_deadline" role="status">
      补答截止 <time :datetime="question.input_deadline.at">{{ deadlineLabel }}</time>
      <span v-if="expired"> · 已到期，请重新核对任务</span>
    </p>
    <template v-if="supported">
      <template v-for="field in question.fields" :key="questionIdentity + field.key">
        <fieldset v-if="field.input_kind === 'workbook_pair'">
          <legend>{{ field.label }}</legend>
          <label v-for="(side, index) in ['左表', '右表']" :key="side">
            {{ side }}
            <input type="file" :accept="field.accept" :disabled="locked || expired" @change="selectWorkbook($event, field, index)" />
          </label>
          <span v-if="uploading" role="status">正在上传工作簿…</span>
          <label v-else><input v-model="confirmed" type="checkbox" :disabled="!filesReady || locked || expired" />已核对左右表顺序</label>
        </fieldset>
        <label v-else>
          {{ field.label }}
        <template v-if="field.input_kind === 'workbook_upload'">
          <input type="file" :accept="field.accept" :disabled="locked || expired" @change="selectWorkbook($event, field)" />
          <span v-if="uploading" role="status">正在上传工作簿…</span>
        </template>
        <select v-else-if="field.options?.length" v-model="answers[field.key]" required :disabled="locked || expired">
          <option :value="undefined" disabled>请选择</option>
          <option v-for="option in field.options" :key="option" :value="option">{{ option }}</option>
        </select>
        <input v-else v-model="answers[field.key]" :type="field.type === 'number' || field.type === 'integer' ? 'number' : 'text'"
          :step="field.type === 'integer' ? 1 : 'any'" required :disabled="locked || expired" />
        </label>
      </template>
      <button class="btn btn-primary btn-sm" type="submit" :disabled="locked || expired || uploading || !canSubmit">
        {{ submitted ? '原步骤已提交补答' : uncertain ? '补答结果待核对' : busy ? '正在提交…' : '补充信息并继续' }}
      </button>
      <button v-if="uncertain" class="btn btn-secondary btn-sm" type="button" :disabled="busy" @click="recheck">
        {{ busy ? '正在核对…' : '核对原任务' }}
      </button>
    </template>
    <p v-else>此问题需要补充明细，请打开任务对话查看。</p>
    <p v-if="error" role="alert">{{ error }}</p>
  </form>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, reactive, ref, watch } from 'vue'
import { readWithDeadline } from '@/utils/readDeadline'
import { captureAuthSession } from '@/utils/authSessionCache'
import { agentRunsApi, type AgentRunResponse } from '@/api/agentRuns'
import { uploadChatArtifactsDetailed } from '@/utils/chatArtifactContext'

interface ClarificationField {
  key: string
  label: string
  type: string
  options?: string[]
  input_kind?: string
  accept?: string
  max_bytes?: number
}
export interface ClarificationQuestion {
  step_id: string
  question: string
  fields: ClarificationField[]
  input_deadline?: { at: string; wait_event: string; binding?: string }
  input_status?: string
}
const props = defineProps<{ runId: string; question: ClarificationQuestion; suspended?: boolean }>()
const emit = defineEmits<{ refresh: [] }>()
const answers = reactive<Record<string, string | number>>({})
const busy = ref(false)
const submitted = ref(false)
const uncertain = ref(false)
const locked = computed(() => props.suspended || busy.value || submitted.value || uncertain.value)
const currentAccount = captureAuthSession()
const uploads: Array<AbortController | undefined> = []
let statusRead: AbortController | undefined
function cancelReads() {
  for (const upload of uploads) upload?.abort()
  statusRead?.abort()
}
const pending = ref([false, false])
const uploading = computed(() => pending.value.some(Boolean))
const uploadIds = ref(['', ''])
const confirmed = ref(false)
const pair = computed(() => props.question.fields.length === 1 && props.question.fields[0].input_kind === 'workbook_pair'
  && props.question.fields[0].type === 'array' && props.question.fields[0].key === 'file_paths')
const filesReady = computed(() => uploadIds.value.every(Boolean) && uploadIds.value[0] !== uploadIds.value[1])
const needsWorkbook = computed(() => props.question.fields.some(field => field.input_kind === 'workbook_upload'))
const canSubmit = computed(() => pair.value ? confirmed.value && filesReady.value : !needsWorkbook.value || !!uploadIds.value[0])
const uploadAttempts = [0, 0]
const error = ref('')
const localElapsed = ref(false)
const deadlineMs = computed(() => Date.parse(props.question.input_deadline?.at ?? ''))
const deadlineLabel = computed(() => Number.isFinite(deadlineMs.value)
  ? new Date(deadlineMs.value).toLocaleString() : props.question.input_deadline?.at)
const expired = computed(() => props.question.input_status === 'input_expired' || localElapsed.value)
let timer: ReturnType<typeof setTimeout> | undefined
function updateClock() {
  clearTimeout(timer)
  const remaining = deadlineMs.value - Date.now()
  localElapsed.value = Number.isFinite(remaining) && remaining <= 0
  if (Number.isFinite(remaining) && remaining > 0) timer = setTimeout(updateClock, Math.min(remaining, 2147483647))
}
watch(deadlineMs, updateClock, { immediate: true })
const supported = computed(() => {
  const { fields, step_id } = props.question
  if (typeof step_id !== 'string' || !step_id.trim() || !Array.isArray(fields) || !fields.length) return false
  if (!fields.every(field => typeof field?.key === 'string' && field.key.trim() &&
    (field.options == null || (Array.isArray(field.options) && field.options.every(value => typeof value === 'string'))))) return false
  if (new Set(fields.map(field => field.key)).size !== fields.length) return false
  return pair.value || fields.every(field => ['string', 'number', 'integer'].includes(field.type))
})
const questionIdentity = computed(() => JSON.stringify([props.runId, props.question.step_id, props.question.question, props.question.fields, props.question.input_deadline]))
let revision = 0
watch([questionIdentity, currentAccount], () => {
  revision++
  cancelReads()
  uncertain.value = false
  pending.value = [false, false]
  uploadIds.value = ['', '']
  confirmed.value = false
  busy.value = false
  Object.keys(answers).forEach(key => delete answers[key])
  submitted.value = false
  error.value = ''
})
onBeforeUnmount(() => { clearTimeout(timer); revision++; cancelReads() })
async function selectWorkbook(event: Event, field: ClarificationField, index = 0) {
  if (locked.value || !currentAccount()) return
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  const attempt = ++uploadAttempts[index]
  uploads[index]?.abort()
  const activeRevision = revision
  const current = () => attempt === uploadAttempts[index] && activeRevision === revision && currentAccount()
  pending.value[index] = false
  uploadIds.value[index] = ''
  confirmed.value = false
  delete answers[field.key]
  error.value = ''
  if (!file || expired.value) return
  if (input.files?.length !== 1 || !/\.xlsx$/i.test(file.name) || file.size === 0
    || !field.max_bytes || file.size > field.max_bytes) {
    input.value = ''
    error.value = '请选择一份符合大小限制的 XLSX 工作簿'
    return
  }
  pending.value[index] = true
  try {
    const controller = new AbortController()
    uploads[index] = controller
    const rows = await readWithDeadline(
      signal => uploadChatArtifactsDetailed([file], current, () => {}, signal),
      60_000, '工作簿上传超时', controller,
    )
    if (!current() || expired.value) return
    if (rows.length !== 1 || !rows[0].uploadId) throw new Error()
    if (pair.value && rows[0].uploadId === uploadIds.value[1 - index]) throw new Error()
    uploadIds.value[index] = rows[0].uploadId
    if (!pair.value) answers[field.key] = rows[0].uploadId
  } catch {
    if (current()) {
      input.value = ''
      error.value = '工作簿上传失败，请重新选择'
    }
  } finally {
    if (current()) pending.value[index] = false
  }
}
function checkReceipt(response: AgentRunResponse, readback = false) {
  const run = response?.data
  const matches = response?.success === true && run?.run_id === props.runId && Array.isArray(run.steps)
    ? run.steps.filter(item => item?.step_id === props.question.step_id)
    : []
  const step = matches.length === 1 && matches[0].tool_id === 'clarify' ? matches[0] : undefined
  if (step?.status === 'completed' && step.output?.answer_confirmed === true) {
    submitted.value = true
    uncertain.value = false
    error.value = ''
    emit('refresh')
    return
  }
  const question = run?.final_output?.clarification as ClarificationQuestion | undefined
  if (readback && step && run) {
    const stopped = run.status === 'paused' ? '原任务已暂停，请恢复原任务后再核对。'
      : run.status === 'cancelled' ? '原任务已取消，请查看原任务记录。'
        : question?.step_id === props.question.step_id && question.input_status === 'input_expired'
          ? '补答已到期，请重新核对原任务。' : ''
    if (stopped) {
      uncertain.value = true
      error.value = stopped
      emit('refresh')
      return
    }
  }
  if (readback && step?.status === 'waiting_user' && run?.status === 'waiting_user') {
    if (question?.step_id === props.question.step_id && question.input_status !== 'input_expired'
        && question.question === props.question.question && JSON.stringify(question.fields) === JSON.stringify(props.question.fields)
        && question.input_deadline?.wait_event === props.question.input_deadline?.wait_event
        && question.input_deadline?.binding === props.question.input_deadline?.binding
        && question.input_deadline?.at === props.question.input_deadline?.at) {
      uncertain.value = false
      error.value = '原任务仍在等待此问题，请核对内容后再提交。'
      return
    }
  }
  uncertain.value = true
  error.value = '尚未核实本次补答，请核对原任务，勿重复提交。'
}
async function recheck() {
  if (!uncertain.value || busy.value || !currentAccount()) return
  const activeRevision = revision
  busy.value = true
  statusRead = new AbortController()
  try {
    const result = await readWithDeadline(signal => agentRunsApi.getRun(props.runId, signal), 15_000, '核对超时', statusRead)
    if (activeRevision === revision && currentAccount()) checkReceipt(result, true)
  } catch {
    if (activeRevision === revision && currentAccount()) error.value = '暂时无法读取原任务，请稍后重新核对。'
  } finally {
    if (activeRevision === revision) busy.value = false
  }
}
async function submit() {
  updateClock()
  if (!currentAccount() || expired.value || locked.value || uploading.value || !supported.value || !canSubmit.value) return
  const parameters: Record<string, unknown> = {}
  for (const field of props.question.fields) {
    if (pair.value) {
      parameters[field.key] = [...uploadIds.value]
      continue
    }
    const value = answers[field.key]
    if (value === undefined || String(value).trim() === '') { error.value = `请填写${field.label}`; return }
    if (field.options?.length) {
      if (typeof value !== 'string' || !field.options.includes(value)) { error.value = `请选择${field.label}`; return }
      parameters[field.key] = value
    } else if (field.type === 'string') parameters[field.key] = String(value).trim()
    else {
      const number = Number(value)
      if (!Number.isFinite(number) || (field.type === 'integer' && !Number.isInteger(number))) { error.value = `请检查${field.label}`; return }
      parameters[field.key] = number
    }
  }
  const activeRevision = revision
  busy.value = true
  error.value = ''
  try {
    const response = await agentRunsApi.answerClarification(props.runId, {
      step_id: props.question.step_id, parameters, ...(needsWorkbook.value ? { file_upload_id: uploadIds.value[0] } : {}),
    })
    if (activeRevision !== revision || !currentAccount()) return
    if (response?.success === false) error.value = response.message || '补答未通过，请检查输入'
    else checkReceipt(response)
  } catch (cause) {
    if (activeRevision !== revision || !currentAccount()) return
    const status = (cause as { status?: number })?.status
    uncertain.value = status !== 400 && status !== 422
    error.value = uncertain.value ? '补答结果尚未确认，请核对原任务，勿重复提交。'
      : cause instanceof Error ? cause.message : '补答未通过，请检查输入'
  } finally { if (activeRevision === revision) busy.value = false }
}
</script>

<style scoped>
.agent-clarification { padding: 12px; border: 1px solid var(--border-color, #ddd); border-radius: 8px; }
label { display: flex; flex-direction: column; gap: 4px; margin-bottom: 12px; }
input, select { padding: 8px; border: 1px solid var(--border-color, #ddd); border-radius: 4px; }
[role=alert] { color: var(--danger-color, #b42318); }
</style>
