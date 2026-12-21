import { ref, toRaw, computed, watch, getCurrentScope, onScopeDispose, type Ref } from 'vue'
import {
  readPersistedExcelAnalysisContext,
  persistExcelAnalysisContext,
  resolveExcelFilePathFromAnalysis,
  resolveExcelSheetOptionsFromContext,
  resolveLinkedSheetGridPreview,
  type LinkedExcelSheet,
} from './useChatPersistence'
import { filesToMultimodalRows, type MultimodalAttachmentRow } from '@/utils/multimodalAttachments'
import { createChatArtifactContext, uploadChatArtifactsDetailed } from '@/utils/chatArtifactContext'
import { readWithDeadline } from '@/utils/readDeadline'
import { resolveChatIdentity } from '@/utils/chatStorageKeys'
import { isChatWordAttachment } from '@/utils/documentIntake'
import { uploadChatWordAttachment } from '@/utils/officeEmployeeReadApi'

export interface UseChatExcelContextDeps {
  sessionId: Ref<string>
  addAndSaveMessage: (content: string, role?: 'user' | 'ai' | 'task', extras?: Record<string, unknown>) => Promise<void>
  resolveExcelAnalysisContextForRequest?: () => Record<string, unknown> | null
  getIdentity?: () => string
  captureIsCurrent?: () => () => boolean
}

export function useChatExcelContext(deps: UseChatExcelContextDeps) {
  const { sessionId, addAndSaveMessage } = deps
  const artifacts = createChatArtifactContext()

  const lastExcelAnalysisContext = ref<Record<string, unknown> | null>(null)
  const linkedExcelSheet = ref<LinkedExcelSheet | null>(null)
  const linkedExcelAllSheets = ref(false)
  const multimodalStaging = ref<MultimodalAttachmentRow[]>([])
  const artifactStaging = ref<Array<{ filename: string; artifact_id: string }>>([])
  /** 后端暂不支持、已被跳过的文件（如 .xls）：在输入框明确提示，避免静默丢失。 */
  const unsupportedStaging = ref<string[]>([])
  const multimodalPendingCount = computed(
    () => multimodalStaging.value.length + artifactStaging.value.length,
  )
  const scopeKey = () => JSON.stringify([sessionId.value, (deps.getIdentity || resolveChatIdentity)()])
  let activeScope = scopeKey(), revision = 0
  const uploads = new Set<AbortController>()
  function cancelUploads() {
    for (const controller of uploads) controller.abort()
    uploads.clear()
  }
  async function withUploadDeadline<T>(operation: (signal: AbortSignal) => Promise<T>) {
    const controller = new AbortController()
    uploads.add(controller)
    try {
      return await readWithDeadline(operation, 60_000, '附件处理超时', controller)
    } finally {
      uploads.delete(controller)
    }
  }
  function syncScope() {
    const next = scopeKey()
    if (next === activeScope) return
    activeScope = next
    revision += 1
    cancelUploads()
    artifacts.clearChatArtifactIds()
    lastExcelAnalysisContext.value = readPersistedExcelAnalysisContext(String(sessionId.value || '').trim() || 'default')
    linkedExcelSheet.value = null
    linkedExcelAllSheets.value = false
    multimodalStaging.value = []
    artifactStaging.value = []
    unsupportedStaging.value = []
  }
  watch(scopeKey, syncScope, { flush: 'sync' })
  if (getCurrentScope()) onScopeDispose(() => { revision += 1; cancelUploads() })

  function resolveExcelAnalysisContextForRequest(): Record<string, unknown> | null {
    syncScope()
    if (lastExcelAnalysisContext.value) return lastExcelAnalysisContext.value
    const sid = String(sessionId.value || '').trim() || 'default'
    const restored = readPersistedExcelAnalysisContext(sid)
    if (restored) {
      lastExcelAnalysisContext.value = restored
      return restored
    }
    return null
  }

  const excelSheetOptions = computed(() => {
    const ctx = resolveExcelAnalysisContextForRequest()
    return resolveExcelSheetOptionsFromContext(ctx)
  })

  function injectExcelContextPayload(contextPayload: Record<string, unknown>, contextParts: string[]): boolean {
    const excelCtx = resolveExcelAnalysisContextForRequest()
    if (!excelCtx) return false
    const uploadId = typeof excelCtx.upload_id === 'string' ? excelCtx.upload_id.trim() : ''
    if (uploadId) contextPayload.attachment_upload_ids = [uploadId]
    contextPayload.excel_analysis = excelCtx
    contextParts.push('Excel上下文 1 份')
    const fp = resolveExcelFilePathFromAnalysis(excelCtx)
    if (fp) {
      contextPayload.excel_file_path = fp
    }

    const allSheets = resolveExcelSheetOptionsFromContext(excelCtx)
    if (linkedExcelAllSheets.value && allSheets.length) {
      contextPayload.excel_analysis_select_all_sheets = true
      contextPayload.excel_analysis_selected_sheets = allSheets
      contextParts.push(`已关联全部工作表 ${allSheets.length} 个`)
      const previews = allSheets
        .slice(0, 8)
        .map((sheet) => resolveLinkedSheetGridPreview(excelCtx, sheet))
        .filter(Boolean)
      if (previews.length) {
        contextPayload.excel_linked_grid_previews = previews
        contextParts.push(`真实网格预览 ${previews.length} 份`)
      }
      return true
    }

    if (linkedExcelSheet.value?.sheet_name) {
      contextPayload.excel_analysis_selected_sheet = {
        sheet_name: linkedExcelSheet.value.sheet_name,
        sheet_index: linkedExcelSheet.value.sheet_index,
      }
      contextPayload.preferred_sheet_name = linkedExcelSheet.value.sheet_name
      contextPayload.preferred_sheet_index = linkedExcelSheet.value.sheet_index
      contextParts.push(`已关联表 ${linkedExcelSheet.value.sheet_index}:${linkedExcelSheet.value.sheet_name}`)
      const preview = resolveLinkedSheetGridPreview(excelCtx, linkedExcelSheet.value)
      if (preview) {
        contextPayload.excel_linked_grid_preview = preview
        contextParts.push('真实网格预览 1 份')
      }
    }
    return true
  }

  function consumeMultimodalIntoPlannerContext(contextPayload: Record<string, unknown>, contextParts: string[]) {
    syncScope()
    revision += 1
    cancelUploads()
    // 工件已随 artifact_ids 提交，本轮芯片一并收起；发送失败时仍可从后端工件重新提问。
    artifactStaging.value = []
    unsupportedStaging.value = []
    const rows = multimodalStaging.value
    if (!rows.length) return
    contextPayload.multimodal_attachments = rows.map((r) => ({ ...r }))
    contextParts.push(`多模态附件 ${rows.length} 个`)
    multimodalStaging.value = []
  }

  function captureAttachmentScope() {
    syncScope()
    const capturedScope = activeScope, capturedRevision = revision
    const isCurrent = deps.captureIsCurrent?.() || (() => true)
    return () => capturedRevision === revision && capturedScope === scopeKey() && isCurrent()
  }

  /** 暂存可移除的本轮文件，Word 只使用原件上传凭证。 */
  async function stageArtifactFiles(list: File[]): Promise<number> {
    if (!list.length) return 0
    const isCurrent = captureAttachmentScope()
    const workbooks = list.filter(file => !isChatWordAttachment(file.name))
    const words = list.filter(file => isChatWordAttachment(file.name))
    const remaining = new Set(list)
    const receipts: Parameters<typeof artifacts.addChatArtifacts>[0] = []
    const chips: Array<{ filename: string; artifact_id: string }> = []
    try {
      await withUploadDeadline(async signal => {
        const current = () => !signal.aborted && isCurrent()
        const uploaded = await uploadChatArtifactsDetailed(workbooks, current, rows => receipts.push(...rows), signal)
        if (!current()) return
        for (const row of uploaded) {
          const source = workbooks.find(file => remaining.has(file) && file.name === row.name)
          if (source) remaining.delete(source)
          chips.push({ filename: row.name, artifact_id: row.id })
        }
        for (const file of words) {
          if (!current()) return
          try {
            const receipt = await uploadChatWordAttachment(file, signal)
            if (!current()) return
            receipts.push(receipt)
            remaining.delete(file)
            chips.push({ filename: receipt.name, artifact_id: receipt.uploadId })
          } catch {
            // Keep this file in the skipped list, but allow the next file within the same budget.
          }
        }
      })
    } catch {
      // Already confirmed files remain usable when the rest of the batch times out.
    }
    if (!isCurrent()) return 0
    noteUnsupportedFiles([...remaining].map(file => file.name))
    if (receipts.length) artifacts.addChatArtifacts(receipts)
    artifactStaging.value = [...artifactStaging.value, ...chips].slice(-50)
    retainVisibleReceipts()
    return chips.length
  }

  function removeArtifactFile(artifactId: string) {
    artifactStaging.value = artifactStaging.value.filter((row) => row.artifact_id !== artifactId)
    retainVisibleReceipts()
  }

  const registered = new WeakMap<MultimodalAttachmentRow, string>()
  function retainVisibleReceipts() {
    const visible = new Set(artifactStaging.value.map(row => row.artifact_id))
    for (const row of multimodalStaging.value) {
      const id = registered.get(toRaw(row))
      if (id) visible.add(id)
    }
    artifacts.retainChatArtifacts(visible)
  }
  function removeMultimodalFile(row: MultimodalAttachmentRow) {
    const index = multimodalStaging.value.indexOf(row)
    if (index < 0) return
    multimodalStaging.value.splice(index, 1)
    retainVisibleReceipts()
  }

  function noteUnsupportedFiles(names: string[]) {
    const merged = [...unsupportedStaging.value]
    for (const name of names) {
      const value = String(name || '').trim()
      if (value && !merged.includes(value)) merged.push(value)
    }
    unsupportedStaging.value = merged.slice(-20)
  }

  function dismissUnsupportedFile(name: string) {
    unsupportedStaging.value = unsupportedStaging.value.filter((item) => item !== name)
  }

  async function stageMultimodalFiles(list: File[]) {
    if (!list.length) return
    const isCurrent = captureAttachmentScope()
    let staged = false
    try {
      await withUploadDeadline(async signal => {
        const res = await filesToMultimodalRows(list, { skipUnsupported: list.length > 1, signal })
        if (signal.aborted || !isCurrent()) return
        if (!res.ok) {
          await addAndSaveMessage(`[附件] ${res.error}`, 'ai')
          return
        }
        multimodalStaging.value = [...multimodalStaging.value, ...res.rows].slice(-50)
        retainVisibleReceipts()
        staged = true
        // Register only accepted files, and never carry a late receipt into the next turn.
        const accepted = new Set(res.rows.filter(row => row.kind !== 'video' && row.kind !== 'image').map(row => row.filename))
        const files = list.filter(file => accepted.has(file.webkitRelativePath || file.name))
        if (files.length) void withUploadDeadline(background => uploadChatArtifactsDetailed(
          files, () => !background.aborted && isCurrent(), receipts => {
            const pending = [...res.rows]
            for (const receipt of receipts) {
              const index = pending.findIndex(row => row.filename === receipt.name)
              if (index < 0) continue
              const [row] = pending.splice(index, 1)
              if (!multimodalStaging.value.includes(row)) continue
              registered.set(row, receipt.id)
              artifacts.addChatArtifacts([receipt])
            }
          }, background,
        )).catch(() => {})
        const names = res.rows.slice(0, 5).map((r) => r.filename).join('、')
        const suffix = res.rows.length > 5 ? ` 等 ${res.rows.length} 个文件` : ''
        const sampling = res.rows.some(row => row.analysis_only) ? '大视频仅提交带时间的采样画面，不含声音或原片。' : ''
        await addAndSaveMessage(
          `[附件] 已加入 ${res.rows.length} 个文件（${names}${suffix}），发送下一条消息时将一并提交给模型。${sampling}`,
          'ai',
        )
      })
    } catch {
      if (!staged && isCurrent()) noteUnsupportedFiles(list.map(file => file.name))
    }
  }

  async function onMultimodalFileChange(ev: Event) {
    const el = ev.target as HTMLInputElement | null
    if (!el?.files?.length) return
    // FileList is tied to the input and can become empty as soon as value is
    // reset. Snapshot the File objects first; otherwise image/PDF selection is
    // a silent no-op on Electron/macOS.
    const files = el.files
    const list = Array.from(files, (file, index) => file ?? files.item(index)).filter((file): file is File => !!file)
    el.value = ''
    await stageMultimodalFiles(list)
  }

  async function bindExcelSheetToChat(sheet: LinkedExcelSheet): Promise<void> {
    const name = String(sheet?.sheet_name || '').trim()
    const idx = Number(sheet?.sheet_index || 0)
    if (!name || idx <= 0) return
    linkedExcelAllSheets.value = false
    linkedExcelSheet.value = { sheet_name: name, sheet_index: idx }
    const excelCtx = resolveExcelAnalysisContextForRequest()
    window.dispatchEvent(
      new CustomEvent('xcagi:excel-sheet-context', {
        detail: {
          select_all_sheets: false,
          selected_sheet: linkedExcelSheet.value,
          excel_analysis: excelCtx,
        },
      }),
    )
    window.dispatchEvent(
      new CustomEvent('xcagi:open-assistant-float', {
        detail: {
          feature: 'assistant',
          forceOpen: true,
          task: true,
        },
      }),
    )
    // 仅更新上下文，不插入聊天提示，避免打断会话阅读。
  }

  async function bindAllExcelSheetsToChat(): Promise<void> {
    const excelCtx = resolveExcelAnalysisContextForRequest()
    if (!excelCtx) return
    const allSheets = resolveExcelSheetOptionsFromContext(excelCtx)
    if (!allSheets.length) return
    linkedExcelAllSheets.value = true
    linkedExcelSheet.value = allSheets[0]
    window.dispatchEvent(
      new CustomEvent('xcagi:excel-sheet-context', {
        detail: {
          selected_sheet: linkedExcelSheet.value,
          select_all_sheets: true,
          selected_sheets: allSheets,
          excel_analysis: excelCtx,
        },
      }),
    )
    window.dispatchEvent(
      new CustomEvent('xcagi:open-assistant-float', {
        detail: {
          feature: 'assistant',
          forceOpen: true,
          task: true,
        },
      }),
    )
  }

  return {
    captureChatArtifacts: artifacts.captureChatArtifacts,
    lastExcelAnalysisContext,
    linkedExcelSheet,
    linkedExcelAllSheets,
    multimodalStaging,
    artifactStaging,
    unsupportedStaging,
    multimodalPendingCount,
    stageArtifactFiles,
    removeArtifactFile,
    removeMultimodalFile,
    noteUnsupportedFiles,
    dismissUnsupportedFile,
    excelSheetOptions,
    resolveExcelAnalysisContextForRequest,
    injectExcelContextPayload,
    consumeMultimodalIntoPlannerContext,
    onMultimodalFileChange,
    stageMultimodalFiles,
    bindExcelSheetToChat,
    bindAllExcelSheetsToChat,
    persistExcelAnalysisContextForSession: (sid: string, ctx: Record<string, unknown> | null) => persistExcelAnalysisContext(sid, ctx),
  }
}
