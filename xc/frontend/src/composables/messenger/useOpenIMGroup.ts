import { readWithDeadline } from '@/utils/readDeadline'
import { computed, onUnmounted, reactive, ref, watch } from 'vue'
import type { MessageItem, ConversationItem, WSEvent, getSDK as GetSDK } from '@openim/wasm-client-sdk'
import { apiFetch } from '@/utils/apiBase'
import { productReadAccountEpoch } from '@/utils/productReadAccountScope'
import type { AiGroupMessage } from '@/api/aiGroups'

type Session = { enabled: boolean; userID: string; token: string; platformID: number;
  apiAddr: string; wsAddr: string; groupID: string; senders: Record<string, string>; groups?: Record<string, string> }
type SDK = ReturnType<typeof GetSDK>
export const openimGroupUnread = reactive<Record<string, number>>({})
let runtime: Promise<typeof import('@openim/wasm-client-sdk')> | undefined
let sdk: SDK | undefined
let owner = ''
let ownerToken = ''
let connection: Promise<void> = Promise.resolve()
const groupIDs = new Map<string, string>()
let leaving: Promise<void> | undefined

// One SDK instance serves every group. Keep its operations serialized even
// after a page stops waiting, and share a pending logout across reconnects.
function queueLogout() {
  if (leaving) return leaving
  owner = ownerToken = ''
  leaving = connection = connection.catch(() => undefined).then(async () => {
    if (sdk) await sdk.logout().catch(() => undefined)
  }).finally(() => { leaving = undefined })
  return leaving
}

class SessionWaitTimeout extends Error {}

async function waitForSession(operation: Promise<void>, signal: AbortSignal) {
  const deadline = new AbortController()
  const cancel = () => deadline.abort(signal.reason)
  signal.addEventListener('abort', cancel, { once: true })
  try {
    await readWithDeadline(() => operation, 8000, '即时消息会话等待超时', deadline)
  } catch (cause) {
    if (deadline.signal.aborted && !signal.aborted) throw new SessionWaitTimeout()
    throw cause
  } finally {
    signal.removeEventListener('abort', cancel)
  }
}

async function loadRuntime() {
  if (!runtime) {
    runtime = new Promise<void>((resolve, reject) => {
      const script = document.createElement('script')
      script.src = `${import.meta.env.BASE_URL}openim/wasm_exec.js`
      const timer = setTimeout(() => { script.remove(); reject(new Error('消息组件加载超时')) }, 15_000)
      script.onload = () => { clearTimeout(timer); resolve() }
      script.onerror = () => { clearTimeout(timer); script.remove(); reject(new Error('消息组件加载失败')) }
      document.head.append(script)
    }).then(() => import('@openim/wasm-client-sdk')).catch(error => { runtime = undefined; throw error })
  }
  return runtime
}

const unreadVersions = new Map<string, number>()

function unread(items: ConversationItem[], before?: Map<string, number>) {
  if (!owner || !Array.isArray(items)) return
  for (const item of items) {
    const id = groupIDs.get(item?.groupID)
    if (!id || !Number.isSafeInteger(item.unreadCount) || item.unreadCount < 0) continue
    if (before && before.get(id) !== unreadVersions.get(id)) continue
    unreadVersions.set(id, (unreadVersions.get(id) ?? 0) + 1)
    openimGroupUnread[id] = item.unreadCount
  }
}

watch(productReadAccountEpoch, () => {
  owner = ''
  ownerToken = ''
  groupIDs.clear()
  unreadVersions.clear()
  for (const key of Object.keys(openimGroupUnread)) delete openimGroupUnread[key]
  void queueLogout()
})

export function decodeGroupMessage(item: MessageItem, groupId: string, session: Session): AiGroupMessage | null {
  if (item?.groupID !== session.groupID || item.customElem?.extension !== 'xcagi-group-v1') return null
  try {
    const row = JSON.parse(item.customElem.data) as AiGroupMessage
    if (!row.id || typeof row.body !== 'string' || row.group_id !== groupId) return null
    if (session.senders[item.sendID] !== row.sender_id) return null
    if ((row.role === 'user') !== (item.sendID === session.userID)) return null
    return row
  } catch { return null }
}

export async function markGroupRead(client: Pick<SDK, 'markConversationMessageAsRead'>, id: string) {
  try {
    const result = await client.markConversationMessageAsRead(id)
    if (result?.errCode && result.errCode !== 10303) throw result
  } catch (failure) {
    // The pinned SDK reports an already-read conversation as 10303.
    if ((failure as { errCode?: number } | null)?.errCode !== 10303) throw failure
  }
}

export function useOpenIMGroup(receive: (rows: AiGroupMessage[]) => void) {
  const connected = ref(false)
  const interrupted = ref(false)
  const active = ref(false)
  const error = ref('')
  const unreadError = ref('')
  const readError = ref('')
  const connectionError = ref('')
  const hasOlder = ref(false)
  let session: Session | undefined
  let localGroup = ''
  let conversationID = ''
  let oldest = ''
  const visitedCursors = new Set<string>()
  let browsingHistory = false
  let olderRead: Promise<void> | undefined
  let latestRequest = 0
  let acceptedLatest = 0
  let readMarker = 0
  let generation = 0
  let unsubscribe = () => {}
  let connecting: AbortController | undefined

  function retire() {
    generation++
    connecting?.abort()
    unsubscribe()
    unsubscribe = () => {}
    session = undefined
    localGroup = conversationID = oldest = ''
    visitedCursors.clear()
    browsingHistory = false
    olderRead = undefined
    connected.value = interrupted.value = hasOlder.value = false
  }

  async function acknowledge(client: SDK, current: () => boolean) {
    const marker = ++readMarker
    const id = conversationID
    try {
      await readWithDeadline(() => markGroupRead(client, id), 5000, '已读同步超时')
      if (current() && marker === readMarker) readError.value = ''
    } catch {
      if (current() && marker === readMarker) readError.value = '已读状态同步失败，请重新连接'
    }
  }

  async function history(older = false) {
    if (!older) return readPage(false)
    if (olderRead) return olderRead
    // Preserve the cursor before waiting. A reconnect may return an end page
    // while the first older read is offline or still in flight.
    if (oldest && hasOlder.value) browsingHistory = true
    const pending = readPage(true)
    olderRead = pending
    try { await pending }
    finally { if (olderRead === pending) olderRead = undefined }
  }

  async function readPage(older: boolean) {
    if (!sdk || !session || !conversationID) return
    const captured = generation
    const client = sdk
    // A newer, validated latest page supersedes an earlier refresh, never
    // a request for older history. Failed refreshes do not win this race.
    const request = older ? 0 : ++latestRequest
    const superseded = () => captured !== generation || (!older && request < acceptedLatest)
    const page = await readWithDeadline(() => client.getAdvancedHistoryMessageList({
      conversationID, startClientMsgID: older ? oldest : '', count: 100, viewType: 0,
    }), 15_000, '历史消息读取超时').catch(cause => {
      if (!superseded()) throw cause
    })
    if (superseded()) return
    if (page?.errCode || page?.data?.errCode || typeof page?.data?.isEnd !== 'boolean'
      || !Array.isArray(page.data.messageList)
      || (page.data.messageList.length && !page.data.messageList.some(item => item?.groupID === session?.groupID))) {
      throw new Error('历史消息加载失败')
    }
    const cursor = page.data.messageList.find(item =>
      item?.groupID === session?.groupID && typeof item.clientMsgID === 'string' && item.clientMsgID.trim(),
    )?.clientMsgID
    if (older && !page.data.isEnd && (!cursor || visitedCursors.has(cursor))) throw new Error('历史消息加载失败')
    if (!older) acceptedLatest = request
    receive(page.data.messageList.map(item => decodeGroupMessage(item, localGroup, session!))
      .filter((row): row is AiGroupMessage => row !== null))
    if (captured !== generation) return
    // Reconnects refresh the newest messages independently of older pagination.
    // With no usable first cursor, let the user retry from the newest page.
    // Never discard an existing position when a refresh lacks a cursor.
    if (older || (!browsingHistory && (!oldest || page.data.isEnd || cursor))) {
      // A new latest page starts a chain. Background refreshes during pagination
      // must never forget a previous position or a cycle can consume pages forever.
      if (older) browsingHistory = true
      else visitedCursors.clear()
      if (cursor) visitedCursors.add(cursor)
      hasOlder.value = !page.data.isEnd
      oldest = cursor || ''
    }
    error.value = ''
    if (document.visibilityState === 'visible') await acknowledge(client, () => !superseded())
  }

  async function start(groupId: string): Promise<boolean> {
    const captured = ++generation
    connecting?.abort()
    const controller = new AbortController()
    connecting = controller
    try {
      return await readWithDeadline(
        signal => connect(groupId, captured, signal), 30_000, '即时消息连接超时', controller,
      )
    } catch (cause) {
      if (captured !== generation) return true
      retire()
      active.value = false
      if (cause instanceof SessionWaitTimeout) {
        error.value = '即时消息会话等待超时，已切换为主机消息同步'
        return false
      }
      throw cause
    } finally {
      if (connecting === controller) connecting = undefined
    }
  }

  async function connect(groupId: string, captured: number, signal: AbortSignal): Promise<boolean> {
    unsubscribe()
    session = undefined
    localGroup = conversationID = oldest = ''
    visitedCursors.clear()
    browsingHistory = false
    olderRead = undefined
    hasOlder.value = interrupted.value = false
    active.value = false
    connected.value = false
    connectionError.value = readError.value = unreadError.value = error.value = ''
    const epoch = productReadAccountEpoch.value
    // Retire the old platform session before the host issues its replacement token.
    await waitForSession(queueLogout(), signal)
    if (captured !== generation || epoch !== productReadAccountEpoch.value) return true
    const response = await apiFetch(`/api/admin/ai-groups/${encodeURIComponent(groupId)}/transport`, { method: 'POST', signal })
    if (!response.ok) throw Object.assign(new Error('消息服务连接失败，请重新连接'), { status: response.status })
    const data = await response.json() as Session
    if (captured !== generation || epoch !== productReadAccountEpoch.value) return true
    if (!data.enabled) return false
    active.value = true
    session = data
    localGroup = groupId
    let module: Awaited<ReturnType<typeof loadRuntime>>
    try {
      // Probe the existing CSP before the SDK swallows asynchronous WASM failures.
      await WebAssembly.compile(Uint8Array.of(0, 97, 115, 109, 1, 0, 0, 0))
      if (captured !== generation) return true
      module = await loadRuntime()
      const { getSDK, CbEvents } = module
      if (captured !== generation) return true
      if (!sdk) {
        const base = `${import.meta.env.BASE_URL}openim/`
        sdk = getSDK({ coreWasmPath: `${base}openIM.wasm`, sqlWasmPath: `${base}sql-wasm.wasm` })
        sdk.on(CbEvents.OnConversationChanged, event => unread(event.data))
        sdk.on(CbEvents.OnNewConversation, event => unread(event.data))
      }
    } catch {
      if (captured !== generation || epoch !== productReadAccountEpoch.value) return true
      unsubscribe()
      session = undefined
      active.value = false
      connected.value = false
      error.value = '即时消息连接不可用，已切换为主机消息同步'
      return false
    }
    const { CbEvents } = module
    const login: Promise<void> = connection.catch(() => undefined).then(async () => {
      if (epoch !== productReadAccountEpoch.value || captured !== generation) return
      if (owner === data.userID && ownerToken === data.token) return
      owner = ''
      ownerToken = ''
      await sdk!.login({ userID: data.userID, token: data.token, platformID: data.platformID,
        apiAddr: data.apiAddr, wsAddr: data.wsAddr, isLogStandardOutput: false, logLevel: 0 })
      if (epoch !== productReadAccountEpoch.value || captured !== generation) {
        // A newer selection already serialized its own logout after this login.
        if (connection === login) void queueLogout()
        return
      }
      owner = data.userID
      ownerToken = data.token
    })
    connection = login
    await waitForSession(login, signal)
    if (captured !== generation || epoch !== productReadAccountEpoch.value) return true
    groupIDs.set(data.groupID, groupId)
    for (const [remote, local] of Object.entries(data.groups || {})) groupIDs.set(remote, local)
    const onMessage = (event: WSEvent<MessageItem>) => {
      if (captured !== generation || epoch !== productReadAccountEpoch.value) return
      const row = decodeGroupMessage(event.data, groupId, data)
      if (!row) return
      receive([row])
      if (!current() || !conversationID || document.visibilityState !== 'visible') return
      void acknowledge(sdk!, current)
    }
    const current = () => captured === generation && epoch === productReadAccountEpoch.value
    const refresh = () => {
      if (!current() || !connected.value) return
      void history().catch(() => {
        if (current()) error.value = '历史消息同步失败，请重新连接'
      })
    }
    const reconnect = () => {
      if (!current()) return
      connectionError.value = ''
      connected.value = true
      interrupted.value = false
      refresh()
    }
    const disconnect = () => {
      if (!current()) return
      interrupted.value = true
      connected.value = false
      connectionError.value = '即时消息连接中断，可重新连接'
    }
    const expired = () => {
      if (!current()) return
      retire()
      owner = ownerToken = ''
      connectionError.value = '消息连接已失效，请重新连接'
    }
    sdk.on(CbEvents.OnRecvNewMessage, onMessage)
    sdk.on(CbEvents.OnConnectSuccess, reconnect)
    sdk.on(CbEvents.OnConnecting, disconnect)
    sdk.on(CbEvents.OnConnectFailed, disconnect)
    sdk.on(CbEvents.OnKickedOffline, expired)
    sdk.on(CbEvents.OnUserTokenExpired, expired)
    sdk.on(CbEvents.OnUserTokenInvalid, expired)
    const visibility = () => { if (document.visibilityState === 'visible') refresh() }
    document.addEventListener('visibilitychange', visibility)
    unsubscribe = () => {
      sdk?.off(CbEvents.OnRecvNewMessage, onMessage)
      sdk?.off(CbEvents.OnConnectSuccess, reconnect)
      sdk?.off(CbEvents.OnConnecting, disconnect)
      sdk?.off(CbEvents.OnConnectFailed, disconnect)
      sdk?.off(CbEvents.OnKickedOffline, expired)
      sdk?.off(CbEvents.OnUserTokenExpired, expired)
      sdk?.off(CbEvents.OnUserTokenInvalid, expired)
      document.removeEventListener('visibilitychange', visibility)
    }
    const conversation = await sdk.getOneConversation({ sourceID: data.groupID, sessionType: 3 })
    if (!current()) return true
    const id = conversation.data?.conversationID
    if (conversation.errCode || typeof id !== 'string' || !id.trim()) throw new Error('群会话读取失败，请重新连接')
    conversationID = id
    const before = new Map(unreadVersions)
    const client = sdk
    try {
      const conversations = await readWithDeadline(() => client.getAllConversationList(), 5000, '未读数量同步超时')
      if (!current()) return true
      if (conversations?.errCode) throw Object.assign(new Error('未读数量读取失败'), { errCode: conversations.errCode })
      if (!Array.isArray(conversations?.data)) throw new Error('未读数量不可用')
      unread(conversations.data, before)
    } catch (cause) {
      if (!current()) return true
      const failure = cause as { status?: number; errCode?: number } | null
      if (failure?.status === 401 || failure?.status === 403 || failure?.errCode) throw cause
      unreadError.value = '未读数量暂未同步，可重新连接'
    }
    await history()
    if (!current()) return true
    connected.value = !connectionError.value
    return true
  }
  watch(productReadAccountEpoch, () => {
    retire()
    active.value = false
    connectionError.value = '账号已切换，请重新打开会话'
  }, { flush: 'sync' })
  onUnmounted(retire)
  return { start, history, retire, interrupted, connected, active, error: computed(() => connectionError.value || error.value || readError.value || unreadError.value), hasOlder }
}
