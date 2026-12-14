import { describe, it, expect, beforeEach } from 'vitest'
import {
  buildChatMessagesKey,
  buildChatSessionMetaKey,
  extractSessionIdForActiveMod,
  CHAT_MESSAGES_STORAGE_PREFIX,
  resolveChatStorageScope,
} from './chatStorageKeys'
import { writeActiveExtensionModIdToStorage, readAiSessionIdFromStorage, writeAiSessionIdToStorage } from './xcagiStorageKeys'
import { setTenantStorageScopeCache } from './tenantStorageScope'
import { setRuntimeTenantStorageScopeInput } from './tenantStorageScopeRuntime'
import { persistExcelAnalysisContext, readPersistedExcelAnalysisContext, persistTaskPanelState, readPersistedTaskPanelState } from '@/composables/useChatPersistence'

describe('chatStorageKeys tenant isolation', () => {
  beforeEach(() => {
    localStorage.clear()
    setRuntimeTenantStorageScopeInput({ tenantId: 9 })
    setTenantStorageScopeCache('tenant:9')
    writeActiveExtensionModIdToStorage('taiyangniao-pro', 'tenant:9')
  })

  it('restores current sessions only for their owner and Mod after reopening', () => {
    const cases = [[1, 'a', 'owner-a'], [2, 'a', 'owner-b'], [1, 'b', 'mod-b']] as const
    for (const [owner, mod, sid] of cases) {
      setRuntimeTenantStorageScopeInput({ tenantId: 9, localUserId: owner })
      writeActiveExtensionModIdToStorage(mod)
      expect(readAiSessionIdFromStorage()).toBe('')
      writeAiSessionIdToStorage(' ' + sid + ' ')
    }
    for (const [owner, mod, sid] of cases) {
      setRuntimeTenantStorageScopeInput({ tenantId: 9, localUserId: owner })
      writeActiveExtensionModIdToStorage(mod)
      expect(readAiSessionIdFromStorage()).toBe(sid)
    }
    writeAiSessionIdToStorage(null)
    expect(readAiSessionIdFromStorage()).toBe('')
  })

  it('does not recover tenant-only history while the authenticated owner is unresolved', () => {
    const legacy = buildChatMessagesKey('legacy-session', 'taiyangniao-pro', 'tenant:9')
    const legacyCurrent = legacy.replace('xcagi_chat_messages_', 'ai_session_id_').replace('legacy-session', 'current') + ':local'
    localStorage.setItem(legacy, JSON.stringify([{ content: 'unowned legacy message' }]))
    localStorage.setItem(legacyCurrent, 'legacy-session')
    expect(extractSessionIdForActiveMod(CHAT_MESSAGES_STORAGE_PREFIX, legacy)).toBeNull()
    expect(readAiSessionIdFromStorage()).toBe('')
    expect(localStorage.getItem(legacy)).toContain('unowned legacy message')
    setRuntimeTenantStorageScopeInput({ tenantId: 9, localUserId: 1 })
    expect(extractSessionIdForActiveMod(CHAT_MESSAGES_STORAGE_PREFIX, legacy)).toBeNull()
  })

  it('isolates the same session and Excel context between users within one tenant', () => {
    setRuntimeTenantStorageScopeInput({ tenantId: 9, localUserId: 1 })
    const key = buildChatMessagesKey('same-session', 'm')
    persistExcelAnalysisContext('same-session', { file_path: '/owner-a/test.xlsx' })
    setRuntimeTenantStorageScopeInput({ tenantId: 9, localUserId: 2 })
    expect(buildChatMessagesKey('same-session', 'm')).not.toBe(key)
    expect(extractSessionIdForActiveMod(CHAT_MESSAGES_STORAGE_PREFIX, key, 'm')).toBeNull()
    expect(readPersistedExcelAnalysisContext('same-session')).toBeNull()
    setRuntimeTenantStorageScopeInput({ tenantId: 9, localUserId: 1 })
    expect(readPersistedExcelAnalysisContext('same-session')).toEqual({ file_path: '/owner-a/test.xlsx' })
    setRuntimeTenantStorageScopeInput(null)
    expect(extractSessionIdForActiveMod(CHAT_MESSAGES_STORAGE_PREFIX, key, '', 'local')).toBeNull()
    for (const scope of ['tenant:9', 'user:1', 'session:1', 'platform:admin']) {
      expect(extractSessionIdForActiveMod(CHAT_MESSAGES_STORAGE_PREFIX, `${CHAT_MESSAGES_STORAGE_PREFIX}${scope}:s`, '', 'local')).toBeNull()
    }
  })

  it('embeds tenant and mod in chat message key', () => {
    expect(buildChatMessagesKey('sess-a', 'taiyangniao-pro', 'tenant:9')).toBe('xcagi_chat_messages_tenant:9:mod:taiyangniao-pro:sess-a')
  })

  it('extractSessionIdForActiveMod ignores other tenant keys', () => {
    const otherKey = `${CHAT_MESSAGES_STORAGE_PREFIX}tenant:8:mod:taiyangniao-pro:sess-b`
    expect(extractSessionIdForActiveMod(CHAT_MESSAGES_STORAGE_PREFIX, otherKey, 'taiyangniao-pro', 'tenant:9')).toBeNull()
    const ownKey = buildChatMessagesKey('sess-b', 'taiyangniao-pro', 'tenant:9')
    expect(extractSessionIdForActiveMod(CHAT_MESSAGES_STORAGE_PREFIX, ownKey, 'taiyangniao-pro', 'tenant:9')).toBe('sess-b')
  })

  it('session meta key follows same tenant segment', () => {
    expect(buildChatSessionMetaKey('x', 'm', 'tenant:3')).toBe('xcagi_chat_session_meta_tenant:3:mod:m:x')
  })

  it('falls back to default session id when session id is empty', () => {
    expect(buildChatMessagesKey('', 'taiyangniao-pro', 'tenant:9')).toBe('xcagi_chat_messages_tenant:9:mod:taiyangniao-pro:default')
  })

  it('reads active mod from storage when modId is omitted', () => {
    expect(buildChatMessagesKey('sess-c', undefined, 'tenant:9')).toBe('xcagi_chat_messages_tenant:9:mod:taiyangniao-pro:sess-c')
    expect(buildChatSessionMetaKey('sess-c', undefined, 'tenant:9')).toBe('xcagi_chat_session_meta_tenant:9:mod:taiyangniao-pro:sess-c')
  })

  it('builds a tenant-only key when no mod is active', () => {
    writeActiveExtensionModIdToStorage('', 'tenant:9')
    expect(buildChatMessagesKey('sess-d', undefined, 'tenant:9')).toBe('xcagi_chat_messages_tenant:9:sess-d')
  })

  it('returns null when the key does not start with the prefix', () => {
    expect(extractSessionIdForActiveMod(CHAT_MESSAGES_STORAGE_PREFIX, 'other-prefix:abc', 'm', 'tenant:9')).toBeNull()
  })

  it('extracts session id for a local (unscoped) key without mod', () => {
    expect(
      extractSessionIdForActiveMod(CHAT_MESSAGES_STORAGE_PREFIX, `${CHAT_MESSAGES_STORAGE_PREFIX}session-local`, undefined, 'local'),
    ).toBe('session-local')
  })

  it('returns null when a mod-prefixed key does not match the active mod', () => {
    writeActiveExtensionModIdToStorage('', 'tenant:9')
    expect(
      extractSessionIdForActiveMod(
        CHAT_MESSAGES_STORAGE_PREFIX,
        `${CHAT_MESSAGES_STORAGE_PREFIX}tenant:9:mod:other-mod:sess-x`,
        undefined,
        'tenant:9',
      ),
    ).toBeNull()
  })

  it('returns null when the scoped session id is empty', () => {
    writeActiveExtensionModIdToStorage('', 'tenant:9')
    expect(
      extractSessionIdForActiveMod(CHAT_MESSAGES_STORAGE_PREFIX, `${CHAT_MESSAGES_STORAGE_PREFIX}tenant:9:`, undefined, 'tenant:9'),
    ).toBeNull()
  })

  it('resolves the active mod from storage when activeModId is omitted', () => {
    const key = buildChatMessagesKey('sess-e', 'taiyangniao-pro', 'tenant:9')
    expect(extractSessionIdForActiveMod(CHAT_MESSAGES_STORAGE_PREFIX, key, undefined, 'tenant:9')).toBe('sess-e')
  })

  it('resolves runtime scope when no scope argument is provided', () => {
    setRuntimeTenantStorageScopeInput({ tenantId: 9, localUserId: 1 })
    writeActiveExtensionModIdToStorage('', 'tenant:9')
    const key = `${CHAT_MESSAGES_STORAGE_PREFIX}tenant:9:owner:1:sess-noscope`
    expect(extractSessionIdForActiveMod(CHAT_MESSAGES_STORAGE_PREFIX, key, undefined)).toBe('sess-noscope')
  })

  it('returns null for an explicit empty activeModId against a mod key', () => {
    expect(
      extractSessionIdForActiveMod(CHAT_MESSAGES_STORAGE_PREFIX, `${CHAT_MESSAGES_STORAGE_PREFIX}tenant:9:mod:xyz:sess`, '', 'tenant:9'),
    ).toBeNull()
  })

  it('returns null for an explicit empty activeModId against an empty session', () => {
    expect(
      extractSessionIdForActiveMod(CHAT_MESSAGES_STORAGE_PREFIX, `${CHAT_MESSAGES_STORAGE_PREFIX}tenant:9:`, '', 'tenant:9'),
    ).toBeNull()
  })

  it('returns null when scoped tenant segment does not match', () => {
    expect(
      extractSessionIdForActiveMod(CHAT_MESSAGES_STORAGE_PREFIX, `${CHAT_MESSAGES_STORAGE_PREFIX}tenant:8:sess-z`, 'm', 'tenant:9'),
    ).toBeNull()
  })
})


it('does not reopen the previous owner history during a same-tenant identity gap', () => {
  localStorage.clear()
  sessionStorage.clear()
  setRuntimeTenantStorageScopeInput({ tenantId: 9, localUserId: 1 })
  writeActiveExtensionModIdToStorage('m', 'tenant:9')
  writeAiSessionIdToStorage('owner-a-session')
  persistExcelAnalysisContext('same-session', { file_path: '/owner-a/private.xlsx' })
  const oldKey = buildChatMessagesKey('owner-a-session', 'm')
  setRuntimeTenantStorageScopeInput({ tenantId: 9 })
  expect(resolveChatStorageScope()).toBe('tenant:9:owner-pending')
  expect(readAiSessionIdFromStorage()).toBe('')
  expect(extractSessionIdForActiveMod(CHAT_MESSAGES_STORAGE_PREFIX, oldKey, 'm')).toBeNull()
  expect(readPersistedExcelAnalysisContext('same-session')).toBeNull()
  writeAiSessionIdToStorage('unresolved')
  persistExcelAnalysisContext('same-session', { file_path: '/unknown.xlsx' })
  expect(readAiSessionIdFromStorage()).toBe('')
  setRuntimeTenantStorageScopeInput({ tenantId: 9, localUserId: 2 })
  expect(readAiSessionIdFromStorage()).toBe('')
  expect(readPersistedExcelAnalysisContext('same-session')).toBeNull()
  setRuntimeTenantStorageScopeInput({ tenantId: 9, localUserId: 1 })
  expect(readAiSessionIdFromStorage()).toBe('owner-a-session')
  expect(readPersistedExcelAnalysisContext('same-session')).toEqual({ file_path: '/owner-a/private.xlsx' })
})

it('does not cache task cards under a temporary unresolved account', () => {
  sessionStorage.clear()
  const panel = { taskList: [], activeTaskId: '', expandedTaskIds: [], taskFilter: 'all' as const,
    currentTask: { type: 'shipment_generate', title: '发货预览' }, savedAt: 1 }
  setRuntimeTenantStorageScopeInput({ tenantId: 9, localUserId: 1 })
  persistTaskPanelState('shared', panel)
  setRuntimeTenantStorageScopeInput({ tenantId: 9 })
  persistTaskPanelState('shared', panel)
  expect(readPersistedTaskPanelState('shared')).toBeNull()
  expect(sessionStorage.length).toBe(1)
  setRuntimeTenantStorageScopeInput({ tenantId: 9, localUserId: 2 })
  expect(readPersistedTaskPanelState('shared')).toBeNull()
  setRuntimeTenantStorageScopeInput({ tenantId: 9, localUserId: 1 })
  expect(readPersistedTaskPanelState('shared')).toEqual(panel)
})
