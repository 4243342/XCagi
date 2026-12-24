/// <reference types="vite/client" />

declare module '*.vue' {
  import type { DefineComponent } from 'vue'
  const component: DefineComponent<Record<string, never>, Record<string, never>, unknown>
  export default component
}

interface Window {
  xcagiAdminControl?: { reception: (data: Record<string, string>) => Promise<Record<string, string>>; wechatReception?: (data: Record<string, unknown>) => Promise<Record<string, unknown>>; wechatEvent?: (cb: (payload: Record<string, unknown>) => void) => () => void; confirm: (nonce: string) => Promise<string> }
  xcagiDesktopAssistant?: {
    setExpanded: (expanded: boolean) => Promise<void>
    moveWindow: (x: number, y: number) => Promise<void>
    openMain: () => Promise<void>
    openProducts: (query: string) => Promise<{ ok: boolean }>
    onShow: (callback: () => void) => () => void
    onHide: (callback: () => void) => () => void
  }
  xcagiDesktop?: {
    platform: NodeJS.Platform
    versions: Record<string, string>
    confirmLocalControl?: (nonce: string) => Promise<string>
    adminCenter?: (action: 'open' | 'local' | 'close' | 'reset') => Promise<{ ok: boolean }>
    onAdminCenterFailed?: (callback: () => void) => () => void
    getAppIdentity?: () => Promise<{
      name?: string
      version?: string
      isPackaged?: boolean
      install?: {
        appPath?: string | null
        canonicalAppPath?: string | null
        isCanonical?: boolean
        canSelfUpdate?: boolean
        reason?: string
      }
    }>
    clipboardWriteText?: (text: string) => Promise<{ ok: boolean }>
    getDataDir: () => Promise<string>
    /** One-shot, local-only renderer entry hint from Electron's persisted cookie store. */
    consumeBootstrapSessionHint?: () => Promise<boolean>
    checkForUpdates: () => Promise<unknown>
    getUpdateStatus?: () => Promise<{ type: string; data?: unknown } | null>
    downloadUpdate: () => Promise<unknown>
    installUpdate: () => Promise<void>
    onUpdateEvent: (callback: (event: unknown) => void) => () => void
    /** 后端健康状态事件：unhealthy / restarting / ready。 */
    onBackendHealth?: (callback: (state: string) => void) => () => void
    getPairingQrPayload?: () => Promise<string | null>
    showNotification: (title: string, body: string) => Promise<void>
    setBadge: (count: number) => Promise<void>
    getAutoLaunch?: () => Promise<boolean>
    setAutoLaunch?: (enabled: boolean) => Promise<{ ok: boolean; reason?: string }>
    /** 本机文件（只读）授权：原生目录/文件选择与 macOS 权限探测。 */
    chooseDirectory?: () => Promise<{ canceled: boolean; paths: string[] }>
    chooseFiles?: () => Promise<{ canceled: boolean; paths: string[] }>
    getFullDiskAccessStatus?: () => Promise<{
      status: 'granted' | 'denied' | 'unknown' | 'not_required'
    }>
    openPrivacySettings?: () => Promise<{ ok: boolean; reason?: string }>
    /** @returns pending xcagi:// deep link URL once, or null. */
    consumeDeepLink?: () => Promise<string | null>
    onDeepLink?: (callback: (url: string) => void) => () => void
    onVoiceInvoke?: (callback: () => void) => () => void
    onWorkspaceCommand?: (callback: (command: 'palette' | 'chat' | 'new-chat' | 'new-task' | 'sessions' | 'tasks') => void) => () => void
    onAssistantProductSearch?: (callback: (query: string) => void | Promise<void>) => () => void
  }
  handleAutoAction?: (action: unknown, userMessage?: string) => void
}
