import { reactive } from 'vue'

/** 自动审批仍受服务端的逐项执行策略约束；full 为产品所有者显式授权的全权限自动。 */
export type ApprovalMode = 'manual' | 'auto' | 'full'

export interface ApprovalModeState {
  enabled: boolean
  mode: ApprovalMode
}

const STORAGE_KEY = 'xcagi_approval_mode'

function readState(): ApprovalModeState {
  try {
    const raw = localStorage.getItem(STORAGE_KEY)
    if (raw) {
      const parsed = JSON.parse(raw) as { enabled?: unknown; mode?: unknown } | null
      // A saved preference cannot renew a retired owner's authorization.
      if (parsed?.mode === 'manual' || parsed?.mode === 'auto') {
        return {
          enabled: parsed.enabled === true,
          mode: parsed.mode,
        }
      }
    }
  } catch {
    // 非浏览器环境 / 隐私模式
  }
  return { enabled: false, mode: 'manual' }
}

/** 模块级单例：跨组件共享同一审批状态。 */
const state = reactive<ApprovalModeState>(readState())
let confirmationRevision = 0

function persist(): void {
  try {
    if (state.mode === 'full') localStorage.removeItem(STORAGE_KEY)
    else localStorage.setItem(STORAGE_KEY, JSON.stringify(state))
  } catch {
    // 忽略配额 / 隐私模式错误
  }
}

/**
 * 全局审批模式（Xiaox 风格）：开关 + 手动/自动/全权限自动三档。
 * 审批记录仍由后端写入审批工作台，本层只控制前端是否自动确认。
 */
export function useApprovalMode() {
  function setEnabled(enabled: boolean): void {
    confirmationRevision++
    if (!enabled && state.mode === 'full') state.mode = 'manual'
    state.enabled = enabled
    persist()
  }

  function setMode(mode: ApprovalMode): void {
    confirmationRevision++
    state.mode = mode
    persist()
  }

  function invalidateFullConfirmation(): void {
    confirmationRevision++
    if (state.mode === 'full') setEnabled(false)
  }

  function beginFullConfirmation(): () => void {
    const revision = ++confirmationRevision
    return () => {
      if (revision !== confirmationRevision || !state.enabled) return
      setMode('full')
    }
  }

  function approvalContext(): Record<string, string> {
    const { enabled, mode } = state
    return enabled && (mode === 'auto' || mode === 'full') ? { chat_approval_mode: mode } : {}
  }

  return { state, setEnabled, setMode, beginFullConfirmation, invalidateFullConfirmation, approvalContext }
}