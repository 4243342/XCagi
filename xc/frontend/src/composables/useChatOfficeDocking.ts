/**
 * 解析办公文件：上传后走数据对接 ELT。工作表是可选模板，保存后提交入库审批。
 */
import { computed, getCurrentScope, onScopeDispose, ref, watch } from 'vue'
import { productReadAccountEpoch } from '@/utils/productReadAccountScope'
import { readWithDeadline } from '@/utils/readDeadline'
import api from '@/api/core'
import { isOfficeDockingFileSupported, uploadChatOfficeFile } from '@/utils/officeEmployeeReadApi'
import { uploadChatArtifactsDetailed } from '@/utils/chatArtifactContext'
import { asArray, asRecord, asString } from '@/utils/typeGuards'
import { isTemporaryDocument } from '@/utils/documentIntake'
import { pickOptionalTemplate } from '@/domain/optionalTemplateSelection'
import {
  canConfirmOfficeItem,
  newItemId,
  type ChatOfficeDockingReviewItem,
  type UseChatOfficeDockingDeps,
} from './officeDocking/officeDockingShared'

export type { ChatOfficeDockingReviewItem } from './officeDocking/officeDockingShared'

function blankItem(fileName: string): ChatOfficeDockingReviewItem {
  return {
    id: newItemId(),
    fileName,
    employeeId: 'elt',
    employeeLabel: 'ELT',
    kindLabel: '办公文件',
    status: 'running',
    commitStatus: '',
    intentId: 'pending',
    intentLabel: 'ELT 解析',
    intentSummary: '正在用数据对接解析，工作表模板可选',
    databaseTargetLabel: '',
    databaseAction: '',
    databaseDisabledReason: '',
    selectedKnowledge: false,
    selectedDatabase: false,
    summary: '',
    warnings: [],
    error: '',
    outputFiles: [],
    knowledgeText: '',
    fieldNames: [],
    sampleRows: [],
    rowCount: 0,
    textPreview: '',
    worksheetTemplates: [],
    selectedTemplateIndex: -1,
    pipeline: 'elt',
  }
}

export function useChatOfficeDocking(deps: UseChatOfficeDockingDeps) {
  const officeDockingInputRef = ref<HTMLInputElement | null>(null)
  const officeDockingProcessing = ref(false)
  const officeDockingPanelOpen = ref(false)
  const officeDockingReviewItems = ref<ChatOfficeDockingReviewItem[]>([])
  const officeDockingPendingCount = computed(() => officeDockingReviewItems.value.filter(canConfirmOfficeItem).length)

  let revision = 0
  const requests = new Set<AbortController>()
  async function bounded<T>(operation: (signal: AbortSignal) => Promise<T>, message: string, timeout = 60_000) {
    const controller = new AbortController()
    requests.add(controller)
    try {
      return await readWithDeadline(operation, timeout, message, controller)
    } finally {
      requests.delete(controller)
    }
  }
  watch([productReadAccountEpoch, () => deps.scopeKey?.value], clearOfficeDockingReview, { flush: 'sync' })
  if (getCurrentScope()) onScopeDispose(clearOfficeDockingReview)

  function triggerOfficeDocking() {
    if (officeDockingProcessing.value) return
    officeDockingInputRef.value?.click()
  }

  function touchItems() {
    officeDockingReviewItems.value = [...officeDockingReviewItems.value]
  }

  async function analyzeFile(file: File, batch: number): Promise<void> {
    const item = blankItem(file.name)
    officeDockingReviewItems.value = [...officeDockingReviewItems.value, item]
    officeDockingPanelOpen.value = true
    if (!isOfficeDockingFileSupported(file.name)) {
      item.status = 'error'
      item.error = isTemporaryDocument(file.name) ? 'Excel 临时锁文件，已跳过' : '不支持的办公文件'
      touchItems()
      return
    }
    // 额外登记后端工件（失败静默）：不阻塞 ELT 解析流程。
    void bounded(signal => uploadChatArtifactsDetailed(
      [file], () => batch === revision && !signal.aborted, undefined, signal,
    ), '附件登记超时').catch(() => undefined)
    try {
      const upload = await bounded(signal => uploadChatOfficeFile(file, signal), '文件上传超时')
      if (batch !== revision) return
      item.upload = upload
      if (upload.attachment_warning) item.warnings.push(upload.attachment_warning)
      const body = asRecord(await bounded(signal => api.post('/api/platform-shell/office/confirm', {
        intent: 'elt_parse',
        file_path: upload.file_path,
        workspace_root: upload.workspace_root,
        source_name: file.name,
        template_index: -1,
      }, { signal, retry: false }), '文件解析超时', 120_000))
      if (batch !== revision) return
      const data = asRecord(body.data)
      if (body.success === false) throw new Error(asString(body.message || data.summary) || '解析失败')
      item.worksheetTemplates = asArray<Record<string, unknown>>(data.templates).map((row) => ({
        id: asString(row.id || row.sheet || row.label),
        label: asString(row.label || row.sheet || row.id),
        sheet: asString(row.sheet || row.label || row.id),
      })).filter((row) => row.id)
      item.selectedTemplateIndex = -1
      item.rowCount = Number(data.row_count) || 0
      item.fieldNames = asArray(data.headers).map((field) => asString(field)).filter(Boolean)
      item.summary = asString(data.summary) || '已用 ELT 解析，工作表模板可选'
      item.intentSummary = '保存后提交入库审批，通过后才写入'
      item.status = 'ready'
      item.pipeline = 'elt'
      const sheets = item.worksheetTemplates.map((template, index) => ({
        sheet_name: template.label,
        sheet_index: index + 1,
      }))
      deps.stageExcelAnalysisContext({
        file_name: file.name,
        ...(upload.upload_id ? { upload_id: upload.upload_id } : {}),
        file_path: upload.file_path,
        summary: item.summary,
        fields: item.fieldNames,
        sheets,
      })
    } catch (err) {
      if (batch !== revision) return
      item.status = 'error'
      item.error = err instanceof Error ? err.message : '解析失败'
    }
    touchItems()
  }

  async function onOfficeDockingFileChange(event: Event): Promise<void> {
    const input = event.target as HTMLInputElement | null
    const files = Array.from(input?.files || [])
    if (input) input.value = ''
    if (!files.length || officeDockingProcessing.value) return
    const batch = revision
    officeDockingProcessing.value = true
    try {
      for (const file of files) {
        if (batch !== revision) return
        await analyzeFile(file, batch)
      }
    } finally {
      if (batch === revision) {
        officeDockingProcessing.value = false
        touchItems()
      }
    }
  }

  function toggleOfficeDockingTarget() {
    /* 入库目标由 ELT 审批决定，不再在这里改写路径。 */
  }

  function pickOfficeWorksheetTemplate(id: string, index: number) {
    const item = officeDockingReviewItems.value.find((row) => row.id === id)
    if (!item || !canConfirmOfficeItem(item)) return
    if (index < 0) {
      item.selectedTemplateIndex = -1
      touchItems()
      return
    }
    const next = pickOptionalTemplate(item.worksheetTemplates?.length || 0, index, false)
    if (next === null) return
    item.selectedTemplateIndex = next
    touchItems()
  }

  async function confirmOfficeDockingReview(): Promise<void> {
    const batch = revision
    const ready = officeDockingReviewItems.value.filter((item) => canConfirmOfficeItem(item) && item.upload?.file_path)
    if (!ready.length) return
    for (const item of ready) {
      item.commitStatus = 'committing'
      item.error = ''
    }
    touchItems()
    for (const item of ready) {
      if (batch !== revision) return
      try {
        const body = asRecord(await bounded(signal => api.post('/api/platform-shell/office/confirm', {
          intent: 'elt_save',
          file_path: item.upload?.file_path,
          workspace_root: item.upload?.workspace_root,
          source_name: item.fileName,
          template_index: item.selectedTemplateIndex ?? -1,
          expected_sheet: item.worksheetTemplates?.[item.selectedTemplateIndex ?? -1]?.sheet,
        }, { signal, retry: false }), '保存回执超时', 120_000))
        if (batch !== revision) return
        const data = asRecord(body.data)
        // 生产/配方版式走模版库，不提交业务入库审批；保存后供智能对话生成实际生产表。
        if (asString(data.pipeline) === 'template') {
          const ingest = asRecord(data.template_ingest)
          if (body.success !== false && data.status === 'ingested' && ingest.ingested === true) {
            item.commitStatus = 'committed'
            item.summary = `已保存为模版：${asString(data.template_name) || item.fileName}。可在智能对话中用于生成客户实际生产表。`
          } else if (data.status === 'failed' && ingest.ingested === false) {
            item.commitStatus = 'failed'
            item.error = asString(ingest.message) || '模版保存失败'
            item.summary = item.error
          } else {
            item.commitStatus = 'unknown'
            item.summary = '模版保存回执待核验，请查看模版库中的原记录。'
          }
          await bounded(() => deps.addAndSaveMessage(item.summary, 'ai'), '聊天记录保存超时', 15_000)
          touchItems()
          continue
        }
        const ingest = asRecord(data.auto_ingest || data)
        if (body.success === false || ingest.status !== 'awaiting_approval'
          || typeof ingest.batch_id !== 'string' || !ingest.batch_id.trim()
          || typeof ingest.approval_request_id !== 'string' || !ingest.approval_request_id.trim()) {
          item.commitStatus = 'unknown'
          item.summary = '入库审批回执待核验，请查看原审批记录。'
          touchItems()
          continue
        }
        item.commitStatus = 'committed'
        item.summary = `已提交审批：数据对接入库：${item.fileName}。通过后才会写入。`
        await bounded(() => deps.addAndSaveMessage(item.summary, 'ai'), '聊天记录保存超时', 15_000)
      } catch (err) {
        if (batch !== revision) return
        if (item.commitStatus === 'committing') {
          const rejected = [400, 401, 403, 404, 409, 413, 415, 422].includes(Number(asRecord(err).status))
          item.commitStatus = rejected ? 'failed' : 'unknown'
          item.error = rejected && err instanceof Error ? err.message : '提交结果待核验，请查看原记录。'
        } else {
          item.error = '结果提示未能保存到聊天记录。'
        }
      }
      touchItems()
    }
  }

  function clearOfficeDockingReview() {
    revision++
    for (const request of requests) request.abort()
    requests.clear()
    officeDockingProcessing.value = false
    officeDockingReviewItems.value = []
    officeDockingPanelOpen.value = false
  }

  return {
    officeDockingInputRef,
    officeDockingProcessing,
    officeDockingPanelOpen,
    officeDockingReviewItems,
    officeDockingPendingCount,
    triggerOfficeDocking,
    onOfficeDockingFileChange,
    toggleOfficeDockingTarget,
    pickOfficeWorksheetTemplate,
    confirmOfficeDockingReview,
    clearOfficeDockingReview,
  }
}
