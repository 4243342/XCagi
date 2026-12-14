import { isAdminConsoleSpa } from '@/utils/adminConsoleUrl'
import { AuthenticatedEventStream } from '@/utils/authenticatedEventStream'
import { watch } from 'vue'
import type { ImMessage } from '@/api/im'
import { apiUrl } from '@/utils/apiBase'
import { getAuthSessionEpoch } from '@/utils/authSessionCache'
import { getRuntimeTenantStorageScopeInput } from '@/utils/tenantStorageScopeRuntime'

const STREAM_PATH = '/api/xcmax/sync/stream'

export const XCMAX_SYNC_IM_MESSAGE_EVENT = 'xcmax:sync:im-message'
export const XCMAX_SYNC_IM_READ_EVENT = 'xcmax:sync:im-read-state'

export type XcmaxSyncChange = {
  id: number
  entity_type: string
  entity_id: string
  operation: string
  payload: Record<string, unknown>
}

export type XcmaxImMessageDetail = {
  conversation_id: number
  message: ImMessage
  change?: XcmaxSyncChange
}

export type XcmaxImReadStateDetail = {
  conversation_id: number
  user_id: number
  last_message_id: number
  change?: XcmaxSyncChange
}

type SsePayload = {
  type?: string
  cursor?: number
  changes?: XcmaxSyncChange[]
  status?: Record<string, unknown>
}

let eventSource: EventSource | AuthenticatedEventStream | null = null
let reconnectTimer: ReturnType<typeof setTimeout> | null = null
let reconnectDelayMs = 3000
let reconnectAttempt = 0
let streamActive = false
let streamCreatedAt = 0
const MAX_SSE_RECONNECTS = 12

let memoryCursor = 0
let memoryKey: string | null = null
let stopScopeWatch: (() => void) | undefined
let activeEndpoint = ''

function endpoint() {
  return apiUrl(STREAM_PATH)
}

function cursorKey(): string | null {
  if (typeof window === 'undefined') return null
  const scope = getRuntimeTenantStorageScopeInput()
  const owner = Number(scope?.localUserId)
  if (!Number.isSafeInteger(owner) || owner <= 0) return null
  const server = new URL(endpoint(), window.location.href).href
  return `xcmax_sync_cursor:${JSON.stringify([server, owner, scope?.tenantId ?? null, scope?.marketUserId ?? null, scope?.accountKind ?? null])}`
}

function readStoredCursor(): number {
  const key = cursorKey()
  const currentCursor = key === memoryKey && activeEndpoint === endpoint() ? memoryCursor : 0
  if (!key) return currentCursor
  try {
    const stored = window.localStorage.getItem(key)
    if (stored === null) return currentCursor
    const n = Number(stored)
    return Number.isSafeInteger(n) && n >= 0 ? n : 0
  } catch {
    return currentCursor
  }
}

function writeStoredCursor(cursor: number): void {
  if (!Number.isSafeInteger(cursor) || cursor < 0) return
  memoryCursor = cursor
  const key = cursorKey()
  memoryKey = key
  if (!key) return
  try {
    window.localStorage.setItem(key, String(cursor))
  } catch {
    /* The active session can still reconnect from its in-memory cursor. */
  }
}

function parseImMessageFromPayload(payload: Record<string, unknown>): ImMessage | null {
  const raw = (payload.message ?? payload) as Record<string, unknown>
  const id = Number(raw.id)
  const conversationId = Number(raw.conversation_id ?? payload.conversation_id)
  const senderUserId = Number(raw.sender_user_id)
  if (!Number.isFinite(id) || id <= 0 || !Number.isFinite(conversationId) || conversationId <= 0) {
    return null
  }
  return {
    id,
    conversation_id: conversationId,
    sender_user_id: Number.isFinite(senderUserId) ? senderUserId : 0,
    sender_display_name: raw.sender_display_name ? String(raw.sender_display_name) : undefined,
    body: String(raw.body ?? ''),
    created_at: raw.created_at ? String(raw.created_at) : null,
  }
}

function parseImReadStateFromPayload(payload: Record<string, unknown>): XcmaxImReadStateDetail | null {
  const conversationId = Number(payload.conversation_id)
  const userId = Number(payload.user_id)
  const lastMessageId = Number(payload.last_read_message_id ?? payload.last_message_id)
  if (
    !Number.isFinite(conversationId) ||
    conversationId <= 0 ||
    !Number.isFinite(userId) ||
    userId <= 0 ||
    !Number.isFinite(lastMessageId) ||
    lastMessageId < 0
  ) {
    return null
  }
  return {
    conversation_id: conversationId,
    user_id: userId,
    last_message_id: lastMessageId,
  }
}

function dispatchImChange(change: XcmaxSyncChange): void {
  if (typeof window === 'undefined') return
  if (change.entity_type === 'im_message') {
    const message = parseImMessageFromPayload(change.payload)
    if (!message) return
    const detail: XcmaxImMessageDetail = {
      conversation_id: message.conversation_id,
      message,
      change,
    }
    window.dispatchEvent(new CustomEvent(XCMAX_SYNC_IM_MESSAGE_EVENT, { detail }))
    return
  }
  if (change.entity_type === 'im_read_state') {
    const readState = parseImReadStateFromPayload(change.payload)
    if (!readState) return
    const detail: XcmaxImReadStateDetail = { ...readState, change }
    window.dispatchEvent(new CustomEvent(XCMAX_SYNC_IM_READ_EVENT, { detail }))
  }
}

function handleSseData(raw: string): void {
  let data: SsePayload
  try {
    data = JSON.parse(raw) as SsePayload
  } catch {
    return
  }
  if (data.type === 'connected') {
    reconnectDelayMs = 3000
    reconnectAttempt = 0
    return
  }
  if (data.type === 'heartbeat') {
    if (typeof data.cursor === 'number' && data.cursor >= 0) {
      writeStoredCursor(data.cursor)
    }
    return
  }
  if (!Array.isArray(data.changes) || !data.changes.length) return
  if (typeof data.cursor === 'number' && data.cursor >= 0) {
    writeStoredCursor(data.cursor)
  } else {
    const lastId = data.changes[data.changes.length - 1]?.id
    if (typeof lastId === 'number' && lastId >= 0) {
      writeStoredCursor(lastId)
    }
  }
  for (const change of data.changes) {
    dispatchImChange(change)
  }
}

function scheduleReconnect(): void {
  if (!streamActive || reconnectTimer != null) return
  if (reconnectAttempt >= MAX_SSE_RECONNECTS) return
  reconnectAttempt += 1
  reconnectTimer = setTimeout(() => {
    reconnectTimer = null
    if (streamActive) openEventSource()
  }, reconnectDelayMs)
  reconnectDelayMs = Math.min(reconnectDelayMs * 2, 30_000)
}

function openEventSource(): void {
  const admin = isAdminConsoleSpa()
  if (typeof window === 'undefined' || (!admin && typeof EventSource === 'undefined') || eventSource) return
  const server = endpoint()
  if (server !== activeEndpoint) memoryCursor = 0
  activeEndpoint = server
  const cursor = readStoredCursor()
  const url = `${server}?since_cursor=${cursor}&view=account`
  const source = admin ? new AuthenticatedEventStream(url) : new EventSource(url, { withCredentials: true })
  eventSource = source
  streamCreatedAt = Date.now()
  const onMessage = (e: MessageEvent) => {
    if (eventSource !== source) return
    if (endpoint() !== activeEndpoint) {
      restartStream()
      return
    }
    handleSseData(String(e.data ?? ''))
  }
  if (source instanceof AuthenticatedEventStream) {
    source.addEventListener('message', onMessage as EventListener)
    source.addEventListener('stream.unauthorized', () => {
      if (eventSource !== source) return
      eventSource = null
      source.close()
    })
  } else {
    source.onmessage = onMessage
  }
  source.onerror = () => {
    if (eventSource !== source) return
    eventSource = null
    try {
      source.close()
    } catch {
      /* ignore */
    }
    scheduleReconnect()
  }
}

function closeEventSource(): void {
  if (reconnectTimer != null) {
    clearTimeout(reconnectTimer)
    reconnectTimer = null
  }
  reconnectDelayMs = 3000
  reconnectAttempt = 0
  const age = Date.now() - streamCreatedAt
  if (age < 2000 && eventSource) {
    const es = eventSource
    eventSource = null
    setTimeout(() => {
      try {
        es.close()
      } catch {
        /* ignore */
      }
    }, 500)
    return
  }
  if (eventSource) {
    try {
      eventSource.close()
    } catch {
      /* ignore */
    }
    eventSource = null
  }
}

function restartStream(): void {
  closeEventSource()
  memoryCursor = 0
  openEventSource()
}

export function useXcmaxSync() {
  function start(): void {
    if (streamActive) {
      if (endpoint() !== activeEndpoint) restartStream()
      return
    }
    streamActive = true
    memoryCursor = 0
    stopScopeWatch = watch([cursorKey, getAuthSessionEpoch], restartStream, { flush: 'sync' })
    openEventSource()
  }

  function stop(): void {
    streamActive = false
    stopScopeWatch?.()
    stopScopeWatch = undefined
    memoryCursor = 0
    closeEventSource()
  }

  function onImMessage(handler: (detail: XcmaxImMessageDetail) => void): () => void {
    const listener = (evt: Event) => {
      handler((evt as CustomEvent<XcmaxImMessageDetail>).detail)
    }
    window.addEventListener(XCMAX_SYNC_IM_MESSAGE_EVENT, listener as EventListener)
    return () => window.removeEventListener(XCMAX_SYNC_IM_MESSAGE_EVENT, listener as EventListener)
  }

  function onImReadState(handler: (detail: XcmaxImReadStateDetail) => void): () => void {
    const listener = (evt: Event) => {
      handler((evt as CustomEvent<XcmaxImReadStateDetail>).detail)
    }
    window.addEventListener(XCMAX_SYNC_IM_READ_EVENT, listener as EventListener)
    return () => window.removeEventListener(XCMAX_SYNC_IM_READ_EVENT, listener as EventListener)
  }

  return {
    start,
    stop,
    readCursor: readStoredCursor,
    onImMessage,
    onImReadState,
  }
}
