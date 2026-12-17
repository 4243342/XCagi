<script setup lang="ts">
import 'element-plus/dist/index.css'
import { computed, onActivated, onBeforeUnmount, onDeactivated, onMounted, ref, watch } from 'vue'
import { storeToRefs } from 'pinia'
import { useRoute, useRouter } from 'vue-router'
import {
  ElAlert,
  ElButton,
  ElDialog,
  ElEmpty,
  ElInput,
  ElOption,
  ElSelect,
  ElTabPane,
  ElTabs,
  ElTag,
  ElTimeline,
  ElTimelineItem,
} from 'element-plus'
import agentRunsApi, { type AgentRun, type AgentTaskSummary } from '@/api/agentRuns'
import AgentArtifactDownloadList from '@/components/chat/AgentArtifactDownloadList.vue'
import { getApiBase } from '@/utils/apiBase'
import { AGENT_TERMINAL_STATES, pendingTaskAction } from '@/utils/agentRunExecution'
import { asRecord } from '@/utils/typeGuards'
import { readWithDeadline } from '@/utils/readDeadline'
import { readAgentArtifactDownloads } from '@/utils/agentArtifactDownloads'
import { useAgentTaskCenterStore } from '@/stores/agentTaskCenter'
import { employeeDirectoryScope, fetchEmployeeDirectory, type DirectoryEmployee } from '@/api/employeeDirectory'
import { taskStatusLabel, taskStatusOf } from '@/utils/taskWorkspacePresentation'
import { taskSummariesToTaskItems } from '@/utils/agentTaskWorkspaceModel'
import AgentTaskRuntimePanel from '@/components/chat/AgentTaskRuntimePanel.vue'
import TaskExecutionGraph from './TaskExecutionGraph.vue'
import { isAdminConsoleSpa } from '@/utils/adminConsoleUrl'
import { employeeIdOfTask, taskEmployeeIds } from '@/utils/workflowEmployeeTaskState'

const props = withDefaults(defineProps<{ initialPane?: string; archiveOnly?: boolean }>(), { initialPane: 'flow', archiveOnly: false })
const store = useAgentTaskCenterStore()
const { tasks, compactDetailHeartbeat, selectedTask, selectedTaskId, loading, error, selectedDetailRead, runtime, runtimeConfirmed, actionPending, connected, stale } = storeToRefs(store)
const route = useRoute()
const router = useRouter()
const workspacePath = route.path
const pane = ref(props.initialPane)
const search = ref('')
const filter = ref('all')
const compose = ref(false)
const employees = ref<DirectoryEmployee[]>([])
const employeeId = ref('')
const managementSkill = ref('')
const managementSkills = computed(() => isAdminConsoleSpa()
  ? employees.value.find(row => row.pack_id === employeeId.value)?.management_skills ?? []
  : [])
watch(employeeId, () => { managementSkill.value = '' }, { flush: 'sync' })
const employeeError = ref('')
const taskText = ref('')
const submitting = ref(false)
const submitError = ref('')
const { pendingEmployeeSubmission: pendingSubmission } = storeToRefs(store)
function dispatchScope() {
  return JSON.stringify([employeeDirectoryScope(), getApiBase(), isAdminConsoleSpa()])
}
function restoreSubmission() {
  const saved = pendingSubmission.value
  if (!saved) return
  if (saved.scope !== dispatchScope()) {
    pendingSubmission.value = null
    return
  }
  employeeId.value = saved.employeeId
  managementSkill.value = saved.skill
  taskText.value = saved.task
  submitError.value = '上次派发尚未确认，请先按原编号核对任务。'
}
restoreSubmission()
let dispatchController: AbortController | null = null
let scopeVersion = 0
let workspaceActive = true
let selectionVersion = 0
let directoryRequest = 0
const canSubmit = computed(
  () => !submitting.value && !employeeError.value && !!taskText.value.trim() && employees.value.some((e) => e.pack_id === employeeId.value && e.runtime_ok),
)
const employeeFilter = computed(() => typeof route.query.employee === 'string' ? route.query.employee.trim() : '')
const employeeFilterLabel = computed(() => employees.value.find(e => e.pack_id === employeeFilter.value)?.label || employeeFilter.value)
const selected = computed(() => (selectedTask.value?.task_id === selectedTaskId.value ? selectedTask.value : null))
const selectedStatus = computed(() => taskStatusOf(selected.value))
const selectedUncertain = computed(() => selectedStatus.value === 'unknown' || selectedDetailRead.value.status !== 'ready')
const activeRun = computed(
  () => selected.value?.active_run || selected.value?.runs?.find((r) => r.run_id === selected.value?.active_run_id),
)
const historyId = ref('')
const historyPage = ref<AgentTaskSummary | null>(null)
const historyError = ref('')
const loadingHistory = ref(false)
let historyGeneration = 0
let historyRead: AbortController | undefined
function resetHistory() {
  historyGeneration++
  historyRead?.abort()
  historyRead = undefined
  historyId.value = ''
  historyPage.value = null
  historyError.value = ''
  loadingHistory.value = false
}
watch([selectedTaskId, () => selected.value?.active_run_id, employeeDirectoryScope, stale, error],
  resetHistory, { flush: 'sync' })
const historyDetail = computed(() => historyPage.value ?? selected.value)
const slots = computed(() => {
  const task = historyDetail.value
  if (!task?.task_id.startsWith('employee_cron_') || typeof task.history_next !== 'string') return []
  return (task.runs ?? []).slice(0, 20).filter(run => run.run_id && run.user_id === task.user_id
    && typeof run.scheduled_for === 'string' && Number.isFinite(Date.parse(run.scheduled_for)))
})
const historical = computed(() => Boolean(historyId.value))
const observedRun = computed(() => historical.value
  ? slots.value.find(run => run.run_id === historyId.value) : activeRun.value)
function slotStatus(run?: AgentRun) {
  return !run || run.outcome_uncertain ? 'unknown' : run.status || 'unknown'
}
const observedStatus = computed(() => historical.value ? slotStatus(observedRun.value) : selectedStatus.value)
const historyFiles = computed(() => observedRun.value && historical.value
  ? readAgentArtifactDownloads(observedRun.value.artifacts, observedRun.value.run_id) : [])
const historySummary = computed(() => {
  const result = observedRun.value?.final_output
  const text = [result?.summary, result?.message, result?.answer, result?.text, observedRun.value?.error]
    .find(item => typeof item === 'string' && item.trim())
  return typeof text === 'string' ? text : ''
})
async function earlierSlots() {
  const before = historyDetail.value?.history_next
  const current = selected.value
  if (!current || !before || loadingHistory.value || stale.value || error.value) return
  const version = ++historyGeneration
  const controller = new AbortController()
  historyRead = controller
  loadingHistory.value = true
  historyError.value = ''
  try {
    const response = await readWithDeadline(
      signal => agentRunsApi.getTask(current.task_id, before, signal),
      12_000,
      '历史轮次读取超时',
      controller,
    )
    if (version !== historyGeneration) return
    const next = response.data
    if (!response.success || !next || next.task_id !== current.task_id || next.user_id !== current.user_id
      || next.tenant_id !== current.tenant_id || next.active_run_id !== current.active_run_id
      || typeof next.history_next !== 'string' || !next.runs?.length) throw new Error()
    historyPage.value = next
    if (!slots.value.length || slots.value.length !== next.runs.length) throw new Error()
    historyId.value = slots.value[0].run_id
  } catch {
    if (version === historyGeneration) {
      resetHistory()
      historyError.value = '无法核对历史轮次，请刷新原任务。'
      await store.refreshDetail()
    }
  } finally {
    if (historyRead === controller) historyRead = undefined
    if (version === historyGeneration) loadingHistory.value = false
  }
}
const assignedEmployee = computed(() => {
  const id = selected.value ? employeeIdOfTask(selected.value) : ''
  return employees.value.find((employee) => employee.pack_id === id)?.label || id
})
const pendingAction = computed(() => pendingTaskAction(selected.value))
const taskItem = computed(() => {
  const item = selected.value ? taskSummariesToTaskItems([selected.value])[0] : null
  const action = pendingAction.value
  if (item?.payload && action) {
    item.payload.capabilities = { ...asRecord(item.payload.capabilities), [action]: false }
  }
  return item
})
const visibleTasks = computed(() =>
  tasks.value.filter((task) => {
    if (employeeFilter.value && !taskEmployeeIds(task).includes(employeeFilter.value)) return false
    const matches = `${task.title} ${task.task_id}`.toLowerCase().includes(search.value.trim().toLowerCase())
    const status = taskStatusOf(task)
    const active = ['queued', 'planning', 'running', 'retrying'].includes(status)
    const attention = ['blocked', 'failed', 'waiting_user', 'paused', 'unknown'].includes(status)
    return (
      matches &&
      (filter.value === 'all' ||
        (filter.value === 'active' && active) ||
        (filter.value === 'attention' && attention) ||
        (filter.value === 'completed' && status === 'completed'))
    )
  }),
)
const executor = computed(() => runtime.value.executor)
const location = computed(() => selected.value?.workspace_path || '')
let approvalView: AbortController | undefined
function leaveApprovalView() {
  approvalView?.abort()
  approvalView = undefined
}
watch([historyId, selectedTaskId, () => selected.value?.active_run_id], leaveApprovalView, { flush: 'sync' })
async function approveSelected() {
  if (!workspaceActive || historical.value || !selected.value || actionPending.value || approvalView) return
  const controller = new AbortController()
  approvalView = controller
  try {
    await store.controlTask(selected.value.task_id, 'approve', controller.signal)
  } finally {
    if (approvalView === controller) approvalView = undefined
  }
}
const actions = [
  { key: 'approve', label: '审批并执行' },
  { key: 'pause', label: '暂停' },
  { key: 'resume', label: '恢复' },
  { key: 'cancel', label: '取消' },
  { key: 'retry', label: '重试' },
] as const
const pendingLabel = computed(() => actions.find(action => action.key === pendingAction.value)?.label)
function statusType(status: string): 'success' | 'danger' | 'warning' | 'info' | 'primary' {
  if (status === 'completed') return 'success'
  if (status === 'failed') return 'danger'
  if (['blocked', 'waiting_user', 'paused', 'unknown'].includes(status)) return 'warning'
  if (['running', 'planning', 'retrying'].includes(status)) return 'primary'
  return 'info'
}
function time(value?: string) {
  if (!value) return '—'
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? '—' : date.toLocaleString('zh-CN', { hour12: false })
}
async function selectTask(id: string, syncRoute = true) {
  if (!workspaceActive) return
  selectionVersion++
  if (selectedTaskId.value !== id) {
    store.showTaskList()
    selectedTaskId.value = id
  }
  // Query synchronization can wait on navigation guards. Fetch the selected
  // task immediately, sharing an in-flight read even after repeated clicks.
  if (syncRoute && route.query.task !== id) void router.replace({ query: { ...route.query, task: id } })
  await store.refreshDetail()
}
function openEmployeeSurface(name: string) {
  const employee = (selected.value ? employeeIdOfTask(selected.value) : '') || employeeFilter.value
  void router.push({ name, query: { employee: employee || undefined } })
}
async function refresh() {
  resetHistory()
  await Promise.all([store.refresh(), store.refreshDetail()])
}
async function loadEmployees() {
  const version = scopeVersion
  const request = ++directoryRequest
  employeeError.value = ''
  employees.value = []
  try {
    const rows = await fetchEmployeeDirectory({ force: true })
    if (version !== scopeVersion || request !== directoryRequest) return
    employees.value = isAdminConsoleSpa() ? rows.filter(row => row.management_employee === true) : rows
    const requested = String(route.query.employee || '')
    if (!pendingSubmission.value && employees.value.some((e) => e.pack_id === requested && e.runtime_ok)) employeeId.value = requested
  } catch {
    if (version !== scopeVersion || request !== directoryRequest) return
    employees.value = []
    employeeError.value = '员工目录读取失败'
  }
}
function openCompose() {
  restoreSubmission()
  compose.value = true
  void loadEmployees()
  if (route.query.compose) void router.replace({ query: { ...route.query, compose: undefined } })
}
function clearConfirmedSubmission() {
  pendingSubmission.value = null
  compose.value = false
  taskText.value = ''
  submitError.value = ''
}

async function checkSubmission() {
  const id = pendingSubmission.value?.taskId
  if (!id || submitting.value || pendingSubmission.value?.scope !== dispatchScope()) return
  const version = scopeVersion
  const selection = selectionVersion
  const current = () => workspaceActive && selection === selectionVersion
    && version === scopeVersion && pendingSubmission.value?.taskId === id && pendingSubmission.value.scope === dispatchScope()
  const controller = new AbortController()
  dispatchController = controller
  submitting.value = true
  try {
    const recovered = await store.recoverSubmittedTask(id, controller, current)
    if (!current()) return
    if (!recovered) {
      submitError.value = '尚未查到原任务的有效回执，派发结果仍待确认。'
      return
    }
    selectionVersion++
    clearConfirmedSubmission()
    if (route.query.task !== id) void router.replace({ query: { ...route.query, task: id } })
  } catch (error) {
    if (current()) submitError.value = error instanceof Error && error.message.includes('超时')
      ? '原任务读取超时，请按原编号核对。' : '原任务暂时无法核对，请稍后再查。'
  } finally {
    if (dispatchController === controller) dispatchController = null
    if (version === scopeVersion) submitting.value = false
  }
}

async function submit() {
  if (!canSubmit.value) return
  const version = scopeVersion
  if (managementSkill.value && !managementSkills.value.some(skill => skill.id === managementSkill.value)) return
  const params = { employee_id: employeeId.value, task: taskText.value.trim(),
    ...(managementSkill.value ? { input: { management_skill_id: managementSkill.value } } : {}) }
  const saved = pendingSubmission.value
  const scope = dispatchScope()
  if (saved && (saved.scope !== scope || saved.task !== params.task
      || saved.employeeId !== employeeId.value || saved.skill !== managementSkill.value)) {
    submitError.value = '上次提交结果尚未确认，请先刷新任务列表；请勿更换内容后重复提交。'
    return
  }
  const selection = selectionVersion
  const previouslyUnconfirmed = !!pendingSubmission.value
  pendingSubmission.value ||= {
    taskId: `employee-${crypto.randomUUID()}`, scope,
    employeeId: employeeId.value, task: params.task, skill: managementSkill.value,
  }
  const id = pendingSubmission.value.taskId
  const controller = new AbortController()
  dispatchController = controller
  submitting.value = true
  submitError.value = ''
  try {
    // Bound only the wait for admission. Aborting the HTTP request does not
    // cancel a task already accepted by the host or authorize a new ID.
    const response = await readWithDeadline(signal => agentRunsApi.createTask({
      task_id: id,
      title: params.task.slice(0, 80),
      message: params.task,
      tool_id: 'employee',
      action: 'execute',
      params,
      runtime_context: {
        source: isAdminConsoleSpa() ? 'admin_employee_workspace' : 'desktop_employee_workbench',
        client_surface: isAdminConsoleSpa() ? 'admin_console' : 'enterprise_desktop',
      },
    }, signal), 30_000, '派发回执等待超时，请先核对原任务', controller)
    if (version !== scopeVersion || pendingSubmission.value?.taskId !== id || scope !== dispatchScope()) return
    if (response?.success !== true || typeof response.data?.run_id !== 'string' || !response.data.run_id.trim()
      || (response.execution && (response.execution.task_id !== id || response.execution.run_id !== response.data.run_id))) {
      throw new Error(response?.message || '任务提交未确认')
    }
    clearConfirmedSubmission()
    void store.refresh()
    if (workspaceActive && selection === selectionVersion) await selectTask(id)
  } catch (reason) {
    if (version !== scopeVersion || pendingSubmission.value?.taskId !== id || scope !== dispatchScope()) return
    const status = Number((reason as { status?: number })?.status || 0)
    if (!previouslyUnconfirmed && [400, 401, 403, 404, 422].includes(status)) pendingSubmission.value = null
    submitError.value = `${reason instanceof Error ? reason.message : '提交未确认'}${pendingSubmission.value ? '。再次提交将核对同一任务。' : ''}`
  } finally {
    if (dispatchController === controller) dispatchController = null
    if (version === scopeVersion) submitting.value = false
  }
}
function backToList() {
  selectionVersion++
  store.showTaskList()
  void router.replace({ query: { ...route.query, task: undefined } })
}
function openConversation() {
  if (!selected.value) return
  void router.push({
    name: 'task-workspace',
    params: { taskId: selected.value.task_id },
    query: { conversation: selected.value.conversation_id || selected.value.task_id },
  })
}
// An active task may never return to the latest 200 entries. Use the existing
// list or compact-stream heartbeat, rate-limited across SSE bursts, without another polling timer.
let lastDetailCheckAt = 0
watch(selectedDetailRead, read => {
  if (read.status === 'ready' || read.retryOutsideList) lastDetailCheckAt = Date.now()
}, { immediate: true, flush: 'sync' })
// Partial lists can still trigger an independent detail read without marking the list verified.
watch([tasks, compactDetailHeartbeat], () => {
  const now = Date.now()
  const detail = selected.value
  if (!workspaceActive || document.visibilityState === 'hidden' || historical.value || loadingHistory.value
    || actionPending.value || (selectedDetailRead.value.status !== 'ready' && !selectedDetailRead.value.retryOutsideList) || !detail
    || AGENT_TERMINAL_STATES.has(detail.status) || now - lastDetailCheckAt < 15_000
    || tasks.value.some(row => row.task_id === detail.task_id)) return
  void store.refreshOutsideList()
})

// If the task does reappear, compare against its last detail immediately.
watch(() => ({
  summary: tasks.value.find((t) => t.task_id === selectedTaskId.value),
  detail: selected.value,
}), ({ summary: next }, prior) => {
  const previous = prior.summary ?? prior.detail
  if (!workspaceActive || !next || next === prior.summary || next.task_id !== previous?.task_id) return
  const changedRun = next.active_run_id !== previous.active_run_id || next.attempt !== previous.attempt
  // Progress alone must not hide the read error and its retry button.
  const changedState = next.status !== previous.status || next.updated_at !== previous.updated_at
  if (changedRun || (changedState && selectedDetailRead.value.status !== 'failed')) {
    void store.refreshDetail()
  }
})
watch(
  () => route.query.task,
  (id, previous) => {
    if (!workspaceActive || route.path !== workspacePath) return
    if (typeof id === 'string' && id) {
      if (id !== selectedTaskId.value) void selectTask(id, false)
    } else if (previous && selectedTaskId.value) {
      selectionVersion++
      store.showTaskList()
    }
  },
)
watch(() => route.query.compose, (value) => {
  if (workspaceActive && route.path === workspacePath && value === '1') openCompose()
})
watch(employeeDirectoryScope, () => {
  scopeVersion += 1
  dispatchController?.abort()
  pendingSubmission.value = null
  compose.value = false
  employeeId.value = ''
  taskText.value = ''
  submitting.value = false
  submitError.value = ''
  void loadEmployees()
}, { flush: 'sync' })
watch(employeeFilter, () => {
  if (!workspaceActive || route.path !== workspacePath || route.query.task || route.query.compose === '1') return
  const next = visibleTasks.value[0]?.task_id
  if (next) void selectTask(next, false)
  else { store.showTaskList() }
})
onMounted(async () => {
  const version = scopeVersion
  const initialSelection = selectionVersion
  store.start()
  if (route.query.compose === '1') openCompose()
  else void loadEmployees()
  if (typeof route.query.task === 'string' && route.query.task) void selectTask(route.query.task)
  await store.refresh()
  if (!workspaceActive || version !== scopeVersion || initialSelection !== selectionVersion) return
  const previous = visibleTasks.value.some(task => task.task_id === selectedTaskId.value) ? selectedTaskId.value : ''
  const id = previous || visibleTasks.value[0]?.task_id
  // A late default selection must not replace a pending navigation away while
  // the next route is still loading its component.
  if (id) await selectTask(id, false)
  else { store.showTaskList() }
})
function leaveWorkspace() {
  workspaceActive = false
  leaveApprovalView()
  dispatchController?.abort()
  if (historyRead) resetHistory()
  selectionVersion++
}
onBeforeUnmount(() => {
  scopeVersion++
  dispatchController?.abort()
  leaveWorkspace()
})
onDeactivated(leaveWorkspace)
onActivated(() => {
  if (workspaceActive) return
  workspaceActive = true
  restoreSubmission()
  if (typeof route.query.task === 'string' && route.query.task && route.query.task !== selectedTaskId.value) {
    void selectTask(route.query.task)
  }
  void refresh()
})
</script>

<template>
  <section class="employee-workspace" aria-label="员工任务工作台" data-page-ready="true">
    <header class="workspace-toolbar">
      <div>
        <h2>员工工作台</h2>
        <span class="workspace-runtime"
          ><i :class="{ online: runtimeConfirmed && runtime.running }" />{{ !runtimeConfirmed ? '执行服务状态待确认' : runtime.running ? '执行服务已启动' : '执行服务未启动'
          }}<template v-if="runtimeConfirmed && executor"> · {{ executor.host }}</template> · {{ stale ? '状态待核对' : connected ? '实时同步' : '定时核对' }}</span
        >
      </div>
      <div class="workspace-toolbar-actions">
        <el-button @click="openEmployeeSurface('workflow-employee-space')">员工空间</el-button>
        <el-button @click="openEmployeeSurface(isAdminConsoleSpa() ? 'duty-roster-graph' : 'workflow-employee-stitch-full')">员工图谱</el-button>
        <el-button :loading="loading" @click="refresh">刷新</el-button>
        <el-button v-if="!archiveOnly" type="primary" @click="openCompose">新建任务</el-button>
      </div>
    </header>
    <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon />
    <el-alert v-else-if="stale" title="正在核对最新任务状态；连接恢复后自动同步。" type="warning" :closable="false" show-icon />
    <div class="workspace-layout" :class="{ 'has-selection': selectedTaskId }">
      <aside class="workspace-list" aria-label="任务列表">
        <div class="workspace-list-tools">
          <el-button v-if="employeeFilter" text @click="router.replace({ query: { ...route.query, employee: undefined, task: undefined } })">{{ employeeFilterLabel }} · 查看全部员工</el-button>
          <el-input v-model="search" placeholder="搜索任务" clearable aria-label="搜索任务" />
          <el-select v-model="filter" aria-label="任务状态筛选">
            <el-option label="全部任务" value="all" /><el-option label="进行中" value="active" />
            <el-option label="需处理" value="attention" /><el-option label="执行完成" value="completed" />
          </el-select>
        </div>
        <div class="workspace-task-scroll">
          <button
            v-for="task in visibleTasks"
            :key="task.task_id"
            class="workspace-task"
            :class="{ selected: task.task_id === selectedTaskId }"
            :aria-current="task.task_id === selectedTaskId ? 'true' : undefined"
            @click="selectTask(task.task_id)"
          >
            <strong>{{ task.title }}</strong>
            <span
              ><el-tag :type="statusType(taskStatusOf(task))" size="small" effect="light">{{
                taskStatusOf(task) === 'completed' ? '执行完成' : taskStatusLabel(taskStatusOf(task))
              }}</el-tag
              ><small>{{ time(task.updated_at) }}</small></span
            >
          </button>
          <el-empty
            v-if="!visibleTasks.length"
            :description="loading ? '正在读取任务' : search || filter !== 'all' ? '没有匹配任务' : '暂无任务'"
            :image-size="64"
          />
        </div>
        <footer>{{ visibleTasks.length }} 个可见任务<template v-if="runtimeConfirmed"> · {{ runtime.active_count }} 个执行中</template></footer>
      </aside>
      <main class="workspace-detail">
        <template v-if="selected && (selectedDetailRead.status === 'ready' || selectedDetailRead.status === 'refreshing')">
          <header class="workspace-task-header">
            <el-button
              class="workspace-mobile-back"
              text
              @click="backToList"
              >返回任务列表</el-button
            >
            <div class="workspace-task-heading">
              <h3>{{ selected.title }}</h3>
              <small v-if="selectedDetailRead.status === 'refreshing'" role="status">正在更新详情</small>
              <el-tag :type="statusType(observedStatus)">{{
                observedStatus === 'completed' ? '执行完成' : taskStatusLabel(observedStatus)
              }}</el-tag>
            </div>
            <div v-if="slots.length" class="workspace-history">
              <label>历次运行
                <select v-model="historyId" aria-label="历次运行" :disabled="loadingHistory || stale || !!error"
                  @change="!historyId && resetHistory()">
                  <option value="">当前轮次 {{ time(selected.runs?.find(r => r.run_id === selected?.active_run_id)?.scheduled_for) }}</option>
                  <option v-for="run in slots.filter(row => row.run_id !== selected?.active_run_id)" :key="run.run_id" :value="run.run_id">
                    {{ time(run.scheduled_for) }} · {{ taskStatusLabel(slotStatus(run)) }} · {{ run.run_id }}
                  </option>
                </select>
              </label>
              <button v-if="historyDetail?.history_next" type="button" :disabled="loadingHistory || stale || !!error" @click="earlierSlots">更早的轮次</button>
              <span v-if="historical">历史轮次只读</span>
            </div>
            <p v-if="historyError" role="alert">{{ historyError }}</p>
            <div v-if="!historical" class="workspace-facts">
              <span v-if="assignedEmployee">执行员工 <strong>{{ assignedEmployee }}</strong></span>
              <span
                >工作目录 <strong>{{ location || '未记录' }}</strong></span
              ><span
                >执行节点 <strong>{{ selected.execution?.lease_owner || '未记录' }}</strong></span
              >
            </div>
            <div v-if="!historical" class="workspace-controls">
              <small v-if="pendingLabel" role="status">{{ pendingLabel }}请求已提交，等待执行</small>
              <template v-for="action in actions" :key="action.key"
                ><el-button
                  v-if="selected.capabilities?.[action.key] && (!archiveOnly || action.key === 'cancel')"
                  :loading="actionPending === action.key"
                  :disabled="!!actionPending || pendingAction === action.key || !!error || stale || selectedUncertain"
                  size="small"
                  @click="action.key === 'approve' ? approveSelected() : store.controlTask(selected.task_id, action.key)"
                  >{{ action.label }}</el-button
                ></template
              >
              <el-button size="small" @click="openConversation">任务对话</el-button>
            </div>
          </header>
          <el-tabs v-model="pane" class="workspace-tabs">
            <el-tab-pane label="执行流程" name="flow">
              <TaskExecutionGraph v-if="observedRun?.steps?.length" :steps="observedRun.steps" :run-id="observedRun.run_id" />
              <el-empty v-else description="尚未生成执行步骤" :image-size="80" />
            </el-tab-pane>
            <el-tab-pane :label="`执行记录 ${observedRun?.events?.length || 0}`" name="events">
              <div class="workspace-pane-scroll">
                <el-timeline v-if="observedRun?.events?.length"
                  ><el-timeline-item
                    v-for="event in [...observedRun.events].reverse()"
                    :key="event.event_id"
                    :timestamp="time(event.created_at)"
                    ><strong>{{ event.message || event.event_type }}</strong></el-timeline-item
                  ></el-timeline
                ><el-empty v-else description="暂无执行记录" :image-size="80" />
              </div>
            </el-tab-pane>
            <el-tab-pane :label="`结果与产物 ${observedRun?.artifacts?.length || 0}`" name="results">
              <div class="workspace-pane-scroll">
                <section v-if="historical" aria-label="历史运行结果">
                  <p>{{ observedRun?.run_id }} · {{ taskStatusLabel(observedStatus) }}</p>
                  <p>{{ historySummary || '原轮次未提供可核对的结果摘要。' }}</p>
                  <AgentArtifactDownloadList v-if="historyFiles.length" :key="historyId"
                    :files="historyFiles" :scope="historyId" />
                  <p v-else>原轮次未提供可核验的附件。</p>
                  <p v-if="historyFiles.length && historyFiles.length !== observedRun?.artifacts?.length">部分附件无法核对。</p>
                </section>
                <AgentTaskRuntimePanel
                  v-else-if="taskItem"
                  :task="taskItem"
                  :control-state="{ needsVerification: Boolean(archiveOnly || error || actionPending || stale || selectedUncertain) }"
                  @open="openConversation"
                  @refresh="refresh"
                  @approve="approveSelected"
                  @pause="store.controlTask(selected.task_id, 'pause')"
                  @resume="store.controlTask(selected.task_id, 'resume')"
                  @cancel="store.controlTask(selected.task_id, 'cancel')"
                  @retry="store.controlTask(selected.task_id, 'retry')"
                />
              </div>
            </el-tab-pane>
          </el-tabs>
        </template>
        <el-empty
          v-else-if="selectedTaskId && selectedDetailRead.status === 'failed'"
          :description="selectedDetailRead.message || '任务详情读取失败，请刷新核对'"
          :image-size="100"
        >
          <el-button @click="backToList">返回任务列表</el-button>
          <el-button type="primary" @click="store.refreshDetail()">重新读取详情</el-button>
        </el-empty>
        <el-empty v-else :description="selectedTaskId ? (selectedDetailRead.status === 'loading' ? '正在读取任务详情' : '任务详情尚未核实') : '选择任务，查看工作空间与执行流程'" :image-size="100">
          <el-button v-if="selectedTaskId" @click="backToList">返回任务列表</el-button>
          <el-button v-if="selectedTaskId && selectedDetailRead.status !== 'loading'" type="primary" @click="store.refreshDetail()">读取详情</el-button>
          <el-button v-if="!selectedTaskId && !archiveOnly" type="primary" @click="openCompose">新建任务</el-button>
        </el-empty>
      </main>
    </div>
    <el-dialog
      v-model="compose"
      title="新建员工任务"
      width="520px"
      :close-on-click-modal="!submitting"
      :close-on-press-escape="!submitting"
      :show-close="!submitting"
      append-to-body
    >
      <form class="workspace-compose" @submit.prevent="submit">
        <template v-if="employeeError">
          <el-alert :title="employeeError" type="error" :closable="false" />
          <el-button native-type="button" @click="loadEmployees">重试读取员工目录</el-button>
        </template>
        <label
          >执行员工<el-select
            v-model="employeeId"
            filterable
            placeholder="选择员工"
            aria-label="执行员工"
            :disabled="submitting || !!pendingSubmission"
            ><el-option
              v-for="employee in employees"
              :key="employee.pack_id"
              :value="employee.pack_id"
              :label="employee.label"
              :disabled="!employee.runtime_ok"
              ><span>{{ employee.label }}</span
              ><small class="employee-option-area">{{ employee.runtime_ok ? employee.department : (employee.prompt_only ? '仅对话' : '不可执行') }}</small></el-option
            ></el-select
          ></label
        >
        <label v-if="managementSkills.length">执行技能
          <el-select v-model="managementSkill" clearable placeholder="员工本职工作" aria-label="执行技能"
            :disabled="submitting || !!pendingSubmission">
            <el-option v-for="skill in managementSkills" :key="skill.id" :value="skill.id" :label="skill.label" />
          </el-select>
        </label>
        <label
          >任务<el-input
            v-model="taskText"
            type="textarea"
            :rows="5"
            maxlength="2000"
            show-word-limit
            placeholder="填写任务和验收要求"
            aria-label="任务要求"
            :disabled="submitting || !!pendingSubmission"
        /></label>
        <div class="workspace-target" v-if="executor">
          <span>执行位置</span><strong>{{ executor.host }}</strong
          ><code>{{ executor.workspace_root }}</code>
        </div>
        <el-alert v-if="submitError" :title="submitError" type="error" :closable="false" />
        <p v-if="pendingSubmission && submitError">原任务编号 <code>{{ pendingSubmission.taskId }}</code></p>
        <div class="workspace-compose-actions">
          <el-button v-if="pendingSubmission" :disabled="submitting" @click="checkSubmission">核对原任务</el-button>
          <el-button :disabled="submitting" @click="compose = false">关闭</el-button
          ><el-button type="primary" native-type="submit" :loading="submitting" :disabled="!canSubmit">{{
            pendingSubmission ? '按原编号重试' : '派发任务'
          }}</el-button>
        </div>
      </form>
    </el-dialog>
  </section>
</template>
<style scoped src="./EmployeeWorkspaceLoopConsole.css"></style>
