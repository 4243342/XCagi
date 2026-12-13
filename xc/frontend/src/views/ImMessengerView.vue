<template>
  <div class="im-messenger">
    <p v-if="isCustomerEnterpriseCs() && (enterpriseCsError || enterpriseCsUnconfirmed)" role="alert">
      {{ enterpriseCsError || '发送结果待核对，请先检查会话，勿重复发送。' }} <router-link to="/settings">检查账号与连接</router-link>
      <button v-if="enterpriseCsUnconfirmed" type="button" @click="confirmCsReconciliation">已核对会话，解除重复发送保护</button>
      <button type="button" :disabled="busy" @click="refreshEnterpriseCsThread()">重新连接</button>
    </p>
    <div class="im-body" :class="{ 'im-body--mobile-list': mobileShowList }">
      <button class="im-mobile-back" @click="mobileShowList = true">‹ 会话列表</button>
      <ConversationSidebar
        :is-admin-customer-service-console="isAdminCustomerServiceConsole"
        :busy="busy"
        :group-busy="groupBusy"
        :group-load-error="groupLoadError"
        :im-connection-class="imConnectionClass"
        :im-connection-label="imConnectionLabel"
        :external-channel-entries="externalChannelEntries"
        :active-external-entry="activeExternalEntry"
        :sidebar-list-items="sidebarListItems"
        :sidebar-item-classes="sidebarItemClasses"
        :sidebar-item-avatar-classes="sidebarItemAvatarClasses"
        :sidebar-item-pin-classes="sidebarItemPinClasses"
        :sidebar-item-shows-pin="sidebarItemShowsPin"
        :sidebar-item-title="sidebarItemTitle"
        :sidebar-item-preview="sidebarItemPreview"
        :sidebar-item-avatar-text="sidebarItemAvatarText"
        :sidebar-item-avatar-src="sidebarItemAvatarSrc"
        :sidebar-item-super-avatar-src="sidebarItemSuperAvatarSrc"
        :sidebar-item-unread="sidebarItemUnread"
        @open-contact-picker="openContactPicker"
        @create-group="createGroupConversation"
        @retry-groups="loadGroupConversations"
        @activate-pinned="mobileShowList = false; activatePinnedEntry($event)"
        @select-sidebar-item="mobileShowList = false; selectSidebarItem($event)"
      />

      <main v-if="activeExternalEntry" class="im-chat im-chat--external-inbox">
        <KellaiCustomerInbox />
      </main>
      <main v-else-if="activeGroupChat" class="im-chat im-chat--group-chat">
        <AiGroupChatView v-if="activeAiGroup" :key="activeAiGroup.id" :group="activeAiGroup" :recovery="groupRecovery" @group-updated="updateGroupConversation" />
      </main>
      <SystemEmployeeChat
        v-else-if="activeSystemEntry"
        :active-system-entry="activeSystemEntry"
        :active-avatar-src="sidebarItemAvatarSrc({ kind: 'pinned', key: activeSystemEntry.id, entry: activeSystemEntry })"
        :super-cli-tools="superCliTools"
        :super-cli-tool-label="superCliToolLabel"
        :system-entry-status-label="systemEntryStatusLabel"
        :system-entry-identity="systemEntryIdentity"
        :system-entry-dispatch="systemEntryDispatch"
        :system-entry-runtime-status="systemEntryRuntimeStatus"
        :system-entry-last-status="systemEntryLastStatus"
        :super-employee-avatar-key="superEmployeeAvatarKey"
        :super-employee-avatar-src="superEmployeeAvatarSrc"
        :pinned-avatar-text="pinnedAvatarText"
        :is-duty-employee-entry="isDutyEmployeeEntry"
        :is-super-employee-entry="isSuperEmployeeEntry"
        :codex-message-role-label="codexMessageRoleLabel"
        :is-codex-streaming-message="isCodexStreamingMessage"
        :format-time="formatTime"
        :codex-visible-messages="codexVisibleMessages"
        :active-duty-employee-messages="activeDutyEmployeeMessages"
        v-model:codex-draft="codexDraft"
        :codex-busy="codexBusy"
        v-model:duty-employee-draft="dutyEmployeeDraft"
        :duty-employee-busy="dutyEmployeeBusy"
        :codex-scroll-el="imChatDomRefs.codexScrollEl"
        :duty-employee-scroll-el="imChatDomRefs.dutyEmployeeScrollEl"
        :codex-input-el="imChatDomRefs.codexInputEl"
        @activate-pinned="mobileShowList = false; activatePinnedEntry($event)"
        @codex-send="onCodexSend"
        @duty-employee-send="onDutyEmployeeSend"
      />
      <ConversationChat
        :key="activeConversationId"
        v-else-if="activeConversationId"
        :active-title="activeTitle"
        :active-avatar-src="activeAvatarSrc"
        :has-more-history="hasMoreHistory"
        :busy="busy || (isCustomerEnterpriseCs() && enterpriseCsUnconfirmed)"
        :messages="messages"
        v-model:draft="draft"
        :is-my-message="isMyMessage"
        :format-time="formatTime"
        :scroll-el="imChatDomRefs.scrollEl"
        :cs-automation="activeCsConversation"
        :cs-customer-state="activeCustomerCsConversation"
        :cs-automation-busy="csAutomationBusy"
        @load-older="loadOlderMessages"
        @send="onSend"
        @change-cs-mode="onChangeCsMode"
      >
        <template #ticket-results><SharedIssueAcceptancePanel v-if="activeCustomerCsConversation" /></template>
      </ConversationChat>
      <main v-else class="im-chat im-chat--empty">
        <i class="fa fa-comment-o" aria-hidden="true"></i>
        <p>选择左侧会话开始聊天</p>
      </main>
    </div>

    <MessengerContactPicker
      :open="contactPickerOpen"
      :keyword="contactKeyword"
      :filtered-contacts="filteredContacts"
      :contacts-loading="contactsLoading"
      @close="closeContactPicker"
      @update:keyword="contactKeyword = $event"
      @select="mobileShowList = false; startChatWith($event)"
    />
  </div>
</template>

<script setup lang="ts">
import { readWithDeadline } from '@/utils/readDeadline'
import { productReadAccountEpoch } from '@/utils/productReadAccountScope'
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue'
import {
  createDirectConversation,
  fetchCsInbox,
  fetchImConversations,
  type ImContact,
  type ImConversationSummary,
  type ImMessage,
} from '@/api/im'
import { authApi } from '@/api/auth'
import { useAccountProfileStore } from '@/stores/accountProfile'
import { useImSounds } from '@/composables/useImSounds'
import { showAppToast } from '@/composables/useAppToast'
import { useXcmaxSync } from '@/composables/useXcmaxSync'
import { isDesktopShell } from '@/utils/desktopShell'
import { useChatSession } from '@/composables/messenger/useChatSession'
import { useContactPicker } from '@/composables/messenger/useContactPicker'
import { useConversationList } from '@/composables/messenger/useConversationList'
import { useCsInboxBridge } from '@/composables/messenger/useCsInboxBridge'
import { useCustomerServiceAutomation } from '@/composables/messenger/useCustomerServiceAutomation'
import { useEnterpriseCsBridge } from '@/composables/messenger/useEnterpriseCsBridge'
import { useSuperEmployeeDispatch } from '@/composables/messenger/useSuperEmployeeDispatch'
import { useImRealtime } from './im-messenger/useImRealtime'
import { useImConversationActions } from './im-messenger/useImConversationActions'
import {
  CODEX_SUPER_EMPLOYEE_ENTRY,
  formatTime,
  isCodexStreamingMessage,
  isDutyEmployeeEntry,
  isSuperEmployeeEntry,
  pinnedAvatarText,
  superEmployeeAvatarKey,
  superEmployeeAvatarSrc,
  systemEntryDispatch,
  systemEntryIdentity,
  systemEntryStatusLabel,
  conversationAvatarSrc,
  type DutyEmployeeEntry,
  type ExternalAppEntry,
  type SystemEmployeeEntry,
} from '@/composables/messenger/useMessengerEntries'
import { useEnterpriseCsRecovery } from '@/utils/enterpriseCsRecovery'
import SharedIssueAcceptancePanel from '@/components/SharedIssueAcceptancePanel.vue'
import KellaiCustomerInbox from '@/components/im/KellaiCustomerInbox.vue'
import MessengerContactPicker from '@/views/im/MessengerContactPicker.vue'
import ConversationSidebar from '@/views/im/ConversationSidebar.vue'
import SystemEmployeeChat from '@/views/im/SystemEmployeeChat.vue'
import ConversationChat from '@/views/im/ConversationChat.vue'

import { fetchAiGroups, createAiGroup, type AiGroup } from '@/api/aiGroups'

import { createGroupChatRecovery } from '@/composables/messenger/groupChatRecovery'
import AiGroupChatView from '@/views/AiGroupChatView.vue'

type CurrentUserPayload = {
  user?: { id?: number }
  account_kind?: string
  market_is_admin?: boolean
}

const mobileShowList = ref(false)
const localUserId = ref<number | null>(null)
const conversations = ref<ImConversationSummary[]>([])
const activeConversationId = ref<number | null>(null)
const activeSystemEntry = ref<SystemEmployeeEntry | null>(null)
const activeExternalEntry = ref<ExternalAppEntry | null>(null)
const activeGroupChat = ref(false)
const groups = ref<AiGroup[]>([])
const activeAiGroupId = ref<string | null>(null)
const groupLoadError = ref('')
const activeAiGroup = computed(() => groups.value.find(group => group.id === activeAiGroupId.value))
const groupRecovery = createGroupChatRecovery()
let chatRevision = 0
watch([activeConversationId, activeSystemEntry, activeExternalEntry, activeAiGroupId, activeGroupChat, mobileShowList],
  () => { chatRevision++ }, { flush: 'sync' })
const groupBusy = ref(false)
let groupRequest: AbortController | undefined
let creationUnconfirmed = false
function retireGroups() {
  groupRecovery.clear()
  groupRequest?.abort()
  groupRequest = undefined
  groupBusy.value = false
  creationUnconfirmed = false
  groupLoadError.value = ''
  groups.value = []
  activeAiGroupId.value = null
  activeGroupChat.value = false
}
watch(productReadAccountEpoch, retireGroups, { flush: 'sync' })
onUnmounted(retireGroups)

function validGroup(group: AiGroup) {
  return typeof group?.id === 'string' && !!group.id.trim() && typeof group.name === 'string'
    && !!group.name.trim() && Array.isArray(group.members)
    && group.members.every(member => typeof member?.employee_id === 'string' && member.employee_id.trim())
}
async function loadGroupConversations() {
  if (groupBusy.value) return
  const request = new AbortController()
  groupRequest = request
  groupBusy.value = true
  try {
    const rows = await readWithDeadline(signal => fetchAiGroups('admin', signal), 15_000, '群聊读取超时', request)
    if (groupRequest !== request) return
    groups.value = rows.filter(validGroup)
    if (groups.value.length !== rows.length) throw new Error('群聊记录不完整')
    creationUnconfirmed = false
    groupLoadError.value = ''
  } catch {
    if (groupRequest === request) groupLoadError.value = creationUnconfirmed
      ? '建群结果未确认，请先核对群列表，避免重复创建' : '群聊读取失败，请重新核对群列表'
  } finally {
    if (groupRequest === request) groupBusy.value = false
  }
}
function updateGroupConversation(group: AiGroup) {
  groups.value = groups.value.map(row => row.id === group.id ? group : row)
}
async function createGroupConversation() {
  if (groupBusy.value || groupLoadError.value) return
  const name = window.prompt('群名称')?.trim()
  if (!name) return
  const started = chatRevision
  const request = new AbortController()
  groupRequest = request
  groupBusy.value = true
  try {
    const group = await readWithDeadline(signal => createAiGroup(name, 'admin', signal), 15_000, '建群超时', request)
    if (groupRequest !== request) return
    if (!group || !validGroup(group)) throw new Error('创建群聊未确认成功')
    groups.value = [group, ...groups.value.filter(row => row.id !== group.id)]
    if (started !== chatRevision) return
    mobileShowList.value = false
    await activatePinnedEntry({ id: `ai-group-${group.id}`, username: group.id, display_name: group.name,
      subtitle: `${group.member_count} 个 AI 成员`, group_id: group.id, is_ai_group_chat_entry: true })
  } catch {
    if (groupRequest !== request) return
    creationUnconfirmed = true
    groupLoadError.value = '建群结果未确认，请先核对群列表，避免重复创建'
  } finally {
    if (groupRequest === request) groupBusy.value = false
  }
}
const dutyEmployees = ref<DutyEmployeeEntry[]>([])
const messages = ref<ImMessage[]>([])
const draft = ref('')
const busy = ref(false)
const hasMoreHistory = ref(false)
const scrollEl = ref<HTMLElement | null>(null)
const isAdminCustomerServiceConsole = ref(false)

const { playIncoming, playOutgoing } = useImSounds()
const {
  activeCustomerCsConversation,
  isCustomerEnterpriseCs,
  refreshEnterpriseCsThread,
  enterpriseCsError,
  enterpriseCsSendError,
  enterpriseCsUnconfirmed,
  startEnterpriseCsPolling,
  stopEnterpriseCsPolling,
} = useEnterpriseCsBridge({
  enabled: isDesktopShell(),
  conversations,
  activeConversationId,
  messages,
  playIncoming,
  scrollEl,
})
useEnterpriseCsRecovery({ draft, error: enterpriseCsSendError, uncertain: enterpriseCsUnconfirmed,
  conversationId: activeConversationId, active: () => isCustomerEnterpriseCs() })
function confirmCsReconciliation(): void {
  if (!window.confirm('请先核对会话中是否已有原消息。解除保护后再次发送可能产生重复消息；是否已核对并继续？')) return
  enterpriseCsUnconfirmed.value = false
  enterpriseCsSendError.value = ''
}
const { refreshCsInbox, startCsInboxPolling, stopCsInboxPolling } = useCsInboxBridge({
  enabled: isAdminCustomerServiceConsole,
  conversations,
  activeConversationId,
  messages,
  playIncoming,
  scrollEl,
})
const { onImMessage, onImReadState } = useXcmaxSync()

function closeOverlappingAssistantFloat(): void {
  const emitClose = () => {
    try {
      window.dispatchEvent(new CustomEvent('xcagi:close-assistant-float'))
      window.dispatchEvent(new CustomEvent('xcagi:close-floating-chat'))
      window.dispatchEvent(new CustomEvent('xcagi:suppress-floating-chat'))
    } catch {
      /* ignore non-browser / post-teardown environments */
    }
  }
  try {
    emitClose()
    window.setTimeout(emitClose, 0)
    window.setTimeout(emitClose, 250)
  } catch {
    /* ignore non-browser test environments */
  }
}

function restoreOverlappingAssistantFloat(): void {
  try {
    window.dispatchEvent(new CustomEvent('xcagi:restore-floating-chat'))
  } catch {
    /* ignore non-browser test environments */
  }
}

const { wsConnected, wsConnecting, imApiReachable, activeTitle, isMyMessage, imConnectionClass, imConnectionLabel } = useChatSession({
  conversations,
  activeConversationId,
  localUserId,
})

const {
  contactPickerOpen,
  contacts,
  contactKeyword,
  filteredContacts,
  contactsLoading,
  loadContacts,
  openContactPicker,
  closeContactPicker,
} = useContactPicker({ imApiReachable })

const {
  codexVisibleMessages,
  codexDraft,
  codexBusy,
  activeDutyEmployeeMessages,
  dutyEmployeeDraft,
  dutyEmployeeBusy,
  codexScrollEl,
  dutyEmployeeScrollEl,
  codexInputEl,
  activatePinnedEntry,
  loadCodexConversation,
  loadDutyEmployees,
  onCodexSend,
  onDutyEmployeeSend,
  systemEntryRuntimeStatus,
  systemEntryLastStatus,
  codexMessageRoleLabel,
  stopCodexPolling,
  stopCodexTypewriter,
} = useSuperEmployeeDispatch({
  activeAiGroupId,
  activeSystemEntry,
  activeExternalEntry,
  activeConversationId,
  activeGroupChat,
  messages,
  hasMoreHistory,
  localUserId,
  isAdminCustomerServiceConsole,
  imApiReachable,
  dutyEmployees,
  closeContactPicker,
  startChatWith,
  closeOverlappingAssistantFloat,
  restoreOverlappingAssistantFloat,
})

const { selectConversation, onSend, loadHistoryPage } = useImConversationActions({
  enterpriseCsError: enterpriseCsSendError,
  enterpriseCsUnconfirmed,
  localUserId,
  conversations,
  activeConversationId,
  activeSystemEntry,
  activeExternalEntry,
  activeGroupChat,
  messages,
  draft,
  busy,
  hasMoreHistory,
  dutyEmployeeDraft,
  isCustomerEnterpriseCs,
  refreshEnterpriseCsThread,
  startEnterpriseCsPolling,
  stopEnterpriseCsPolling,
  refreshCsInbox,
  startCsInboxPolling,
  stopCsInboxPolling,
  restoreOverlappingAssistantFloat,
  stopCodexPolling,
  stopCodexTypewriter,
  scrollToBottom,
  loadConversations,
  playOutgoing,
})

const {
  existingDedicatedConversation,
  externalChannelEntries,
  sidebarListItems,
  superCliTools,
  superCliToolLabel,
  sidebarItemClasses,
  sidebarItemAvatarClasses,
  sidebarItemPinClasses,
  sidebarItemShowsPin,
  sidebarItemTitle,
  sidebarItemPreview,
  sidebarItemAvatarText,
  sidebarItemAvatarSrc,
  sidebarItemSuperAvatarSrc,
  sidebarItemUnread,
  selectSidebarItem,
} = useConversationList({
  groups,
  activeAiGroupId,
  conversations,
  contacts,
  dutyEmployees,
  activeConversationId,
  activeSystemEntry,
  activeExternalEntry,
  activeGroupChat,
  isAdminCustomerServiceConsole,
  selectConversation,
  activatePinnedEntry,
})

/** 会话头部头像与列表一致：账号池持久化头像，企业专属客服使用管理端小C头像。 */
const activeAvatarSrc = computed(() => {
  const conv = conversations.value.find((c) => c.id === activeConversationId.value)
  return conv ? conversationAvatarSrc(conv) : null
})

// 以普通对象包装传给子组件的 DOM ref，避免模板顶层 ref 自动解包导致 `:scroll-el="scrollEl"`
// 传入的是 scrollEl.value（null）而非 Ref 对象本身。子组件用 `:ref` 回填这些 Ref 对象。
const imChatDomRefs = {
  scrollEl,
  codexScrollEl,
  dutyEmployeeScrollEl,
  codexInputEl,
}

// WebSocket / 实时消息处理拆分至 ./im-messenger/useImRealtime.ts（行为与拆分前一致）
const { applyIncomingMessage, applyReadState, connectWs, disconnectWs } = useImRealtime({
  isCustomerEnterpriseCs,
  localUserId,
  conversations,
  activeConversationId,
  messages,
  wsConnected,
  wsConnecting,
  scrollEl,
  loadConversations,
  playIncoming,
})

let offSyncMessage: (() => void) | null = null
let offSyncRead: (() => void) | null = null

async function startChatWith(contact: ImContact): Promise<void> {
  const existing = contact.is_enterprise_dedicated_cs ? existingDedicatedConversation(contact) : undefined
  if (existing) {
    await selectConversation(existing.id)
    closeContactPicker()
    return
  }
  busy.value = true
  try {
    const conv = await createDirectConversation(contact.id)
    closeContactPicker()
    await loadConversations()
    await selectConversation(conv.id)
  } catch (error) {
    showAppToast(error instanceof Error ? error.message : '发起会话失败', 'error')
  } finally {
    busy.value = false
  }
}

async function resolveLocalUserId(): Promise<number | null> {
  try {
    const me = await authApi.getCurrentUser()
    const data = me?.data as CurrentUserPayload | undefined
    isAdminCustomerServiceConsole.value = Boolean(!isDesktopShell() && data?.account_kind === 'admin' && data?.market_is_admin)
    const id = Number(data?.user?.id)
    return Number.isFinite(id) && id > 0 ? id : null
  } catch {
    return null
  }
}

let listRequest: AbortController | undefined

async function loadConversations(): Promise<void> {
  const user = localUserId.value
  if (!user || !imViewActive) return
  const epoch = productReadAccountEpoch.value
  listRequest?.abort()
  const request = new AbortController()
  listRequest = request
  const current = () => imViewActive && request === listRequest &&
    user === localUserId.value && epoch === productReadAccountEpoch.value
  // Background updates must never acquire or release the message sender's busy flag.
  let published = false
  const buffered: ImConversationSummary[] = []
  function appendPage(more: ImConversationSummary[]) {
    if (!current() || (!published && request.signal.aborted)) return
    if (!published) {
      buffered.push(...more)
      return
    }
    const seen = new Set(conversations.value.map(item => item.id))
    const extra = more.filter(item => !seen.has(item.id))
    if (extra.length) conversations.value = [...conversations.value, ...extra]
  }
  try {
    const regular = await readWithDeadline(
      () => fetchImConversations({ firstPageOnly: true, onMore: appendPage }),
      30_000, '加载会话超时，请刷新重试', request,
    )
    if (!current()) return
    let inbox: ImConversationSummary[] = []
    if (isAdminCustomerServiceConsole.value) {
      try {
        inbox = await readWithDeadline(() => fetchCsInbox(), 15_000, '加载客服收件箱超时', request)
      } catch (error) {
        if (!current()) return
        console.warn('加载客服收件箱失败', error)
      }
    }
    if (!current()) return
    const seen = new Set(regular.map(c => c.id))
    conversations.value = [...inbox.filter(c => !seen.has(c.id)), ...regular]
    published = true
    if (buffered.length) appendPage(buffered)
    imApiReachable.value = true
    if (window.xcagiDesktop?.setBadge) {
      const total = conversations.value.reduce((sum, c) => sum + (c.unread_count || 0), 0)
      void Promise.resolve(window.xcagiDesktop.setBadge(total)).catch(error => {
        if (current()) console.warn('更新未读角标失败', error)
      })
    }
  } catch (error) {
    if (current()) showAppToast(error instanceof Error ? error.message : '加载会话失败', 'error')
  }
}

const { activeCsConversation, csAutomationBusy, onChangeCsMode } = useCustomerServiceAutomation({
  conversations,
  activeConversationId,
  reloadConversations: loadConversations,
})


async function loadOlderMessages(): Promise<void> {
  const id = activeConversationId.value
  const scrollContainer = scrollEl.value
  await loadHistoryPage(async older => {
    const previousScrollHeight = scrollContainer?.scrollHeight ?? 0
    const previousScrollTop = scrollContainer?.scrollTop ?? 0
    messages.value = [...older, ...messages.value]
    await nextTick()
    if (activeConversationId.value === id && scrollEl.value === scrollContainer && scrollContainer) {
      scrollContainer.scrollTop = previousScrollTop + scrollContainer.scrollHeight - previousScrollHeight
    }
  })
}

function scrollToBottom(): void {
  const el = scrollEl.value
  if (el) el.scrollTop = el.scrollHeight
}

function knownLocalUserId(): number | null {
  try {
    const id = Number(useAccountProfileStore().localUserId)
    return Number.isFinite(id) && id > 0 ? id : null
  } catch {
    return null
  }
}

let imViewActive = false
onMounted(() => {
  imViewActive = true
  const knownId = knownLocalUserId()
  if (knownId) localUserId.value = knownId
  const contactsPromise = loadContacts()
  const identityPromise = resolveLocalUserId()
  void (async () => {
    if (!localUserId.value || !isDesktopShell()) {
      const id = await identityPromise
      if (!imViewActive) return
      if (id) localUserId.value = id
    } else {
      void identityPromise.then((id) => { if (imViewActive && id) localUserId.value = id })
    }
    if (!localUserId.value) {
      showAppToast('请先登录后使用信息功能', 'warning')
      return
    }
    offSyncMessage = onImMessage(({ conversation_id, message }) => {
      applyIncomingMessage(message, conversation_id)
    })
    offSyncRead = onImReadState(({ conversation_id, user_id, last_message_id }) => {
      applyReadState(conversation_id, user_id, last_message_id)
    })
    connectWs()
    const initialLoads = [contactsPromise, loadConversations(), loadDutyEmployees()]
    if (isAdminCustomerServiceConsole.value) {
      closeOverlappingAssistantFloat()
      activeSystemEntry.value = CODEX_SUPER_EMPLOYEE_ENTRY
      initialLoads.push(loadCodexConversation(), loadGroupConversations())
    }
    await Promise.all(initialLoads)
  })()
})

onUnmounted(() => {
  imViewActive = false
  listRequest?.abort()
  restoreOverlappingAssistantFloat()
  stopCodexPolling()
  stopCodexTypewriter(true)
  stopEnterpriseCsPolling()
  stopCsInboxPolling()
  offSyncMessage?.()
  offSyncMessage = null
  offSyncRead?.()
  offSyncRead = null
  disconnectWs()
})
</script>

<style scoped src="./im-messenger/im-messenger.css"></style>
