<template>
  <div class="aigc">
    <!-- 左：群列表 -->
    <aside v-if="!group" class="aigc-list">
      <div class="aigc-list__head">
        <span>群聊</span>
        <button class="aigc-icon-btn" title="创建群聊" :disabled="creating || createUnconfirmed || loadingGroups" @click="onCreateGroup">＋</button>
      </div>
      <div v-if="createUnconfirmed" class="aigc-error" role="alert">
        建群结果未确认，请先核对群列表。
        <button class="aigc-text-btn" :disabled="loadingGroups" @click="loadGroups()">核对群列表</button>
      </div>
      <div class="aigc-list__body">
        <button
          v-for="g in groups"
          :key="g.id"
          class="aigc-group"
          :class="{ 'is-active': activeGroup && activeGroup.id === g.id }"
          @click="selectGroup(g)"
        >
          <GroupAvatar :name="g.name" :members="g.members" />
          <div class="aigc-group__main">
            <div class="aigc-group__name">{{ g.name }}</div>
            <div class="aigc-group__sub">
              {{ g.last_message_preview || (g.member_count ? `${g.member_count} 个 AI 成员` : '还没有成员，进群把 AI 拉进来') }}
            </div>
          </div>
        </button>
        <div v-if="listFailed" class="aigc-empty" role="alert">
          {{ groups.length ? '部分群聊无法核对' : '群列表加载失败' }} <button class="aigc-text-btn" @click="loadGroups()">重试</button>
        </div>
        <div v-else-if="!groups.length" class="aigc-empty">{{ loadingGroups ? '加载中…' : '暂无群聊' }}</div>
      </div>
    </aside>

    <!-- 右：会话 -->
    <section class="aigc-chat" v-if="activeGroup">
      <div v-if="chatError || transport.error.value" class="aigc-error" role="alert">
        {{ chatError || transport.error.value }}
        <button class="aigc-text-btn" :disabled="sending" @click="selectGroup(activeGroup)">重新连接</button>
        <button v-if="reviewReady && sessionAvailable" class="aigc-text-btn aigc-reviewed" @click="acknowledgeReview">已核对，恢复编辑</button>
      </div>

      <p v-if="olderFailed" class="aigc-error" role="status">历史消息加载失败，请再次加载更早消息。</p>
      <p v-if="receiptError" class="aigc-error" role="status">{{ receiptError }}</p>
      <div v-if="needsMemberCheck && !showMembers" class="aigc-error" role="alert">
        请先确认群成员，再发送消息。
        <button class="aigc-text-btn aigc-member-check" :disabled="editing" @click="updateMembers()">核对群成员</button>
      </div>
      <MatureChat :room-id="activeGroup.id" :title="activeGroup.name"
        :subtitle="`${activeGroup.member_count} 个 AI 成员${transport.active.value ? (transport.connected.value ? ' · 已连接' : ' · 连接中') : ''}`"
        :rows="chatRows" v-model:draft="input" :disabled="membersLocked || needsReview || !sessionAvailable"
        :busy-label="sending ? sendingLabel : editing ? '正在更新群成员…' : needsMemberCheck ? '请先核对群成员' : reviewReady ? '请先核对群消息' : needsReview ? '请先重新连接并核对群消息' : '正在连接…'" :has-more="transport.hasOlder.value" :placeholder="inputPlaceholder"
        @send="send" @load-older="loadOlder">
        <template #avatar><GroupAvatar :name="activeGroup.name" :members="activeGroup.members" /></template>
        <template #actions>
          <button class="aigc-text-btn" :class="{ 'is-active': dispatchMode }" :aria-pressed="dispatchMode" :disabled="sending" @click="dispatchMode = !dispatchMode">派工</button>
          <button class="aigc-text-btn" :aria-expanded="showMembers" @click="showMembers = !showMembers">群成员</button>
        </template>
      </MatureChat>
    </section>
    <section class="aigc-chat aigc-chat--empty" v-else>
      <div class="aigc-empty">选择左侧的群开始聊天</div>
    </section>

    <!-- 群成员抽屉 -->
    <aside class="aigc-members" v-if="showMembers && activeGroup">
      <div class="aigc-members__head">群成员（{{ activeGroup.member_count }}）<button class="aigc-text-btn" @click="showMembers = false">关闭</button></div>
      <div v-if="memberNotice || needsMemberCheck" class="aigc-error" role="alert">
        {{ memberNotice || '成员变更结果未确认。' }}
        <button v-if="needsMemberCheck" class="aigc-text-btn aigc-member-check" :disabled="editing" @click="updateMembers()">核对群成员</button>
      </div>
      <div v-for="mem in activeGroup.members" :key="mem.employee_id" class="aigc-member">
        <div class="aigc-member__main">
          <div class="aigc-member__avatar">
            <img
              v-if="memberAvatarSrc(mem)"
              class="aigc-member__avatar-img"
              :src="memberAvatarSrc(mem) || undefined"
              alt=""
              decoding="async"
              draggable="false"
            />
            <template v-else>{{ (mem.name || 'AI').slice(0, 1) }}</template>
          </div>
          <span class="aigc-member__name">{{ mem.name }}</span>
        </div>
        <button class="aigc-text-btn aigc-text-btn--danger" :disabled="membersLocked" @click="updateMembers(mem.employee_id)">移出</button>
      </div>
      <div class="aigc-members__head">添加 AI 成员</div>
      <div v-if="catalogFailed" class="aigc-error" role="alert">
        员工列表加载失败 <button class="aigc-text-btn" @click="loadEmployees()">重试</button>
      </div>
      <div v-else-if="catalogBusy" class="aigc-empty">正在读取员工列表…</div>
      <div v-else-if="!addableEmployees.length" class="aigc-empty aigc-empty--sm">没有可添加的 AI 员工</div>
      <button v-for="e in addableEmployees" :key="e.employee_id" class="aigc-member aigc-member--add" :disabled="membersLocked" @click="updateMembers(e)">
        <div class="aigc-member__main">
          <div class="aigc-member__avatar">
            <img
              v-if="pickEmployeeAvatarSrc(e)"
              class="aigc-member__avatar-img"
              :src="pickEmployeeAvatarSrc(e) || undefined"
              alt=""
              decoding="async"
              draggable="false"
            />
            <template v-else>{{ (e.name || 'AI').slice(0, 1) }}</template>
          </div>
          <span class="aigc-member__name">{{ e.name }}</span>
        </div>
        <span class="aigc-member__add">＋</span>
      </button>
    </aside>
  </div>
</template>

<script setup lang="ts">
import { readWithDeadline } from '@/utils/readDeadline';
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { productReadAccountEpoch } from '@/utils/productReadAccountScope';
import MatureChat from '@/components/im/MatureChat.vue';
import GroupAvatar from '@/components/im/GroupAvatar.vue';
import { employeeAvatarUrl } from '@/utils/employeeAvatar';
import {
  addAiGroupMember,
  createAiGroup,
  fetchAiGroupMessages,
  fetchAiGroups,
  postAiGroupMessage,
  removeAiGroupMember,
  type AiGroup,
  type AiGroupMember,
  type AiGroupMessage,
} from '@/api/aiGroups';
import { resolveSuperEmployeeAvatarSrc } from '@/constants/superEmployeeAvatars';
import { apiFetch } from '@/utils/apiBase';
import { groupSendingLabel, resolveAiGroupMessageUi } from '@/utils/aiGroupMessageUi';
import { checkedGroupMessages, useAiGroupResultRefresh, validGroupMessage } from '@/composables/messenger/useAiGroupResultRefresh';
import { createGroupChatRecovery } from '@/composables/messenger/groupChatRecovery';
import { useOpenIMGroup } from '@/composables/messenger/useOpenIMGroup';

type PickEmployee = AiGroupMember;

const props = defineProps<{ group?: AiGroup; recovery?: ReturnType<typeof createGroupChatRecovery> }>();
const recovery = props.recovery ?? createGroupChatRecovery();
const { drafts, denied: deniedGroups, membership: uncertainGroups, interrupted } = recovery;
const emit = defineEmits<{ (event: 'group-updated', group: AiGroup): void }>();
const groups = ref<AiGroup[]>([]);
const loadingGroups = ref(true);
const listFailed = ref(false);
let listRead: AbortController | undefined;
const activeGroup = ref<AiGroup | null>(null);
const messages = ref<AiGroupMessage[]>([]);
const employees = ref<PickEmployee[]>([]);
const input = ref('');
const sending = ref(false);
const review = ref<'none' | 'reconnect' | 'check'>('none');
const needsReview = computed(() => review.value !== 'none');
const reviewReady = computed(() => review.value === 'check');
const loading = ref(false);
const sessionReady = ref(false);
const recoveringHost = ref(false);
let selection = 0;
const showMembers = ref(false);
const dispatchMode = ref(false);
const chatError = ref('');
const olderFailed = ref(false);
const creating = ref(false);
const createUnconfirmed = ref(false);
const catalogBusy = ref(false);
const catalogFailed = ref(false);
const editing = ref(false);
const memberNotice = ref('');
const needsMemberCheck = computed(() => uncertainGroups.has(activeGroup.value?.id || ''));
const membersLocked = computed(() => editing.value || sending.value || needsMemberCheck.value);
let creation: AbortController | undefined;
let membership: AbortController | undefined;
let catalog: AbortController | undefined;
function retireDirectory() {
  creation?.abort();
  catalog?.abort();
  creation = catalog = undefined;
  creating.value = createUnconfirmed.value = catalogBusy.value = catalogFailed.value = false;
}
let pending: AbortController | undefined;
function retireSelection() {
  selection++;
  recoveringHost.value = false;
  olderFailed.value = false;
  membership?.abort();
  membership = undefined;
  editing.value = false;
  memberNotice.value = '';
  pending?.abort();
  pending = undefined;
}
function saveDraft(id: string) {
  if (sending.value) return;
  if (input.value || dispatchMode.value) drafts.set(id, { text: input.value, dispatch: dispatchMode.value });
  else drafts.delete(id);
}
onBeforeUnmount(() => {
  if (activeGroup.value) saveDraft(activeGroup.value.id);
  retireSelection();
  retireDirectory();
  listRead?.abort();
  listRead = undefined;
});
function mergeMessages(incoming: AiGroupMessage[]) {
  const id = activeGroup.value?.id;
  if (!id) return;
  const rows = incoming.filter(row => validGroupMessage(row, id));
  const existing = messages.value.filter(m => !m.id.startsWith('local-') || !rows.some(row => row.role === 'user' && row.body === m.body));
  messages.value = [...new Map([...existing, ...rows].map(row => [row.id, row])).values()]
    .sort((a, b) => (a.created_at ?? '').localeCompare(b.created_at ?? ''));
}
const transport = useOpenIMGroup(mergeMessages);
const sessionAvailable = computed(() => sessionReady.value && !loading.value
  && (!transport.active.value || transport.connected.value));
function accessDenied(error: unknown) {
  const status = (error as { status?: number } | null)?.status;
  return status === 401 || status === 403;
}
function pauseGroup() {
  if (!activeGroup.value) return;
  deniedGroups.add(activeGroup.value.id);
  recoveringHost.value = false;
  sessionReady.value = false;
  transport.retire();
  if (sending.value) {
    retireSelection();
    input.value = drafts.get(activeGroup.value.id)?.text ?? input.value;
    messages.value = messages.value.filter(m => !m.id.startsWith('local-'));
    sending.value = false;
  }
  chatError.value = '群聊已暂停，请核对登录状态和访问权限后重新连接';
}
const receiptError = useAiGroupResultRefresh(() => activeGroup.value?.id || '',
  () => !loading.value && (recoveringHost.value || (sessionReady.value
    && (sessionAvailable.value || transport.interrupted.value))), rows => {
    mergeMessages(rows);
    if (recoveringHost.value) {
      sessionReady.value = true;
      recoveringHost.value = false;
      chatError.value = '';
    }
  }, pauseGroup);
watch(productReadAccountEpoch, () => {
  retireSelection();
  listRead?.abort();
  loadingGroups.value = listFailed.value = false;
  retireDirectory();
  recovery.clear();
  dispatchMode.value = false;
  activeGroup.value = null; groups.value = []; messages.value = []; input.value = ''; employees.value = [];
  loading.value = false; sending.value = false; sessionReady.value = false;
}, { flush: 'sync' });
const chatRows = computed(() => messages.value.map(m => ({ id: m.id, body: m.body,
  mine: m.role === 'user', sender: m.sender_name, avatar: messageAvatarSrc(m), at: m.created_at,
  label: messageUi(m).badge,
})));
async function loadOlder() {
  const selected = selection;
  try {
    await transport.history(true);
    if (selected === selection) olderFailed.value = false;
  } catch {
    if (selected === selection) olderFailed.value = true;
  }
}

const addableEmployees = computed(() => {
  const inGroup = new Set((activeGroup.value?.members || []).map((m: AiGroupMember) => m.employee_id));
  return employees.value.filter((e) => !inGroup.has(e.employee_id));
});

const inputPlaceholder = computed(() =>
  dispatchMode.value ? '派工给群成员（@成员 可点对点派工）' : '发群消息（@成员 可单独点名）',
);

const sendingLabel = computed(() => groupSendingLabel(dispatchMode.value));

function messageUi(m: AiGroupMessage) {
  return resolveAiGroupMessageUi(m.kind, m.status, m.body, m.payload);
}

function withBaseUrl(path: string): string {
  const raw = String(path || '').trim();
  if (!raw) return '';
  if (/^(https?:|data:|blob:|\/)/i.test(raw)) return raw;
  const base = String(import.meta.env.BASE_URL || '/');
  return `${base.replace(/\/$/, '')}/${raw.replace(/^\//, '')}`;
}

function memberAvatarSrc(member: AiGroupMember): string | null {
  const resolved = resolveSuperEmployeeAvatarSrc(member.employee_id, member.avatar) || employeeAvatarUrl(member.employee_id);
  return resolved ? withBaseUrl(resolved) : null;
}

function pickEmployeeAvatarSrc(employee: PickEmployee): string | null {
  const resolved = resolveSuperEmployeeAvatarSrc(employee.employee_id, employee.avatar);
  return resolved ? withBaseUrl(resolved) : null;
}

function messageAvatarSrc(message: AiGroupMessage): string | null {
  const resolved = resolveSuperEmployeeAvatarSrc(message.sender_id, message.sender_avatar);
  return resolved ? withBaseUrl(resolved) : null;
}

function readableGroups(rows: AiGroup[]): AiGroup[] {
  const counts = new Map<string, number>();
  for (const row of rows) {
    if (typeof row?.id === 'string') counts.set(row.id, (counts.get(row.id) ?? 0) + 1);
  }
  return rows.filter(row => typeof row?.id === 'string' && row.id.trim() && counts.get(row.id) === 1
    && typeof row.name === 'string' && Array.isArray(row.members)
    && row.members.every(member => typeof member?.employee_id === 'string' && member.employee_id.trim()));
}

async function loadGroups(): Promise<void> {
  const epoch = productReadAccountEpoch.value;
  listRead?.abort();
  const controller = new AbortController();
  listRead = controller;
  loadingGroups.value = true;
  listFailed.value = false;
  const current = () => epoch === productReadAccountEpoch.value && controller === listRead;
  try {
    const rows = await readWithDeadline(signal => fetchAiGroups('admin', signal), 15_000, '群列表加载超时', controller);
    if (!current()) return;
    const readable = readableGroups(rows);
    groups.value = readable;
    listFailed.value = readable.length !== rows.length;
    if (!listFailed.value) createUnconfirmed.value = false;
    if (!activeGroup.value && readable.length) void selectGroup(readable[0]);
  } catch {
    if (current()) listFailed.value = true;
  } finally {
    if (current()) loadingGroups.value = false;
  }
}

async function selectGroup(g: AiGroup): Promise<void> {
  const previous = activeGroup.value?.id;
  if (previous !== g.id || sending.value) {
    if (previous) saveDraft(previous);
    const draft = drafts.get(g.id);
    input.value = draft?.text ?? '';
    dispatchMode.value = draft?.dispatch ?? false;
  }
  retireSelection();
  const selected = selection;
  sessionReady.value = false;
  review.value = 'none';
  loading.value = true;
  sending.value = false;
  activeGroup.value = g;
  messages.value = [];
  chatError.value = '';
  try {
    const readHost = async () => {
      pending = new AbortController();
      const rows = await readWithDeadline(
        signal => fetchAiGroupMessages(g.id, 'admin', signal), 15_000, '群消息读取超时', pending,
      );
      if (selected === selection) mergeMessages(checkedGroupMessages(rows, g.id));
    };
    const checkHost = deniedGroups.has(g.id) || interrupted.has(g.id);
    if (checkHost) {
      transport.retire();
      await readHost();
      if (selected !== selection) return;
    }
    const enabled = await transport.start(g.id);
    if (selected !== selection) return;
    if (!enabled && !checkHost) {
      // Only retry the initial host GET. Access checks and uncertain dispatches
      // still require an explicit reconnect, never a replay of the original send.
      try { await readHost(); }
      catch (error) {
        if (selected !== selection) return;
        const status = (error as { status?: number } | null)?.status;
        if (status && status < 500 && status !== 408) throw error;
        recoveringHost.value = true;
        chatError.value = '群消息加载失败，将自动重试。也可手动重新连接。';
        return;
      }
    }
    if (selected !== selection) return;
    deniedGroups.delete(g.id);
    if (interrupted.has(g.id)) {
      review.value = 'check';
      chatError.value = '发送结果尚未确认，请核对群消息，避免重复派工';
    }
    sessionReady.value = true;
  } catch (error) {
    if (selected !== selection) return;
    if (accessDenied(error)) pauseGroup();
    else chatError.value = '消息加载失败，请重新连接';
  } finally {
    if (selected === selection) loading.value = false;
  }
}

function acknowledgeReview() {
  if (!activeGroup.value || !sessionAvailable.value || !reviewReady.value) return;
  interrupted.delete(activeGroup.value.id);
  review.value = 'none';
  chatError.value = '';
}

async function send(): Promise<void> {
  const text = input.value.trim();
  const g = activeGroup.value;
  if (!text || !g || membersLocked.value || needsReview.value || !sessionAvailable.value) return;
  const selected = selection;
  drafts.set(g.id, { text, dispatch: dispatchMode.value });
  interrupted.add(g.id);
  input.value = '';
  messages.value = [
    ...messages.value,
    { id: `local-${messages.value.length}`, group_id: g.id, role: 'user', sender_id: 'user', sender_name: '我', sender_avatar: '', body: text, created_at: new Date().toISOString() },
  ];
  sending.value = true;
  chatError.value = '';
  try {
    pending = new AbortController();
    const res = await readWithDeadline(
      signal => postAiGroupMessage(g.id, text, [], 'admin', { dispatch: dispatchMode.value, signal }),
      90_000, '发送结果等待超时', pending,
    );
    if (selected !== selection) return;
    if (!res.messages.length || (res.group && res.group.id !== g.id) || res.messages.some(row => !validGroupMessage(row, g.id))) {
      throw new Error('缺少当前群消息回执');
    }
    interrupted.delete(g.id);
    drafts.delete(g.id);
    messages.value = messages.value.filter((m) => !m.id.startsWith('local-'));
    mergeMessages(res.messages);
    if (res.group) {
      emit('group-updated', res.group);
      activeGroup.value = res.group;
      groups.value = groups.value.map((x) => (x.id === res.group!.id ? res.group! : x));
    }
  } catch (error) {
    if (selected !== selection) return;
    messages.value = messages.value.filter((m) => !m.id.startsWith('local-'));
    input.value = text;
    if (accessDenied(error)) {
      interrupted.delete(g.id);
      return pauseGroup();
    }
    review.value = 'reconnect';
    chatError.value = '发送结果尚未确认，请重新连接核对消息，避免重复派工';
  } finally {
    if (selected === selection) sending.value = false;
  }
}

async function onCreateGroup(): Promise<void> {
  if (creating.value || createUnconfirmed.value || loadingGroups.value) return;
  const name = window.prompt('群名称')?.trim();
  if (!name) return;
  const controller = new AbortController();
  creation = controller;
  creating.value = true;
  try {
    const group = await readWithDeadline(signal => createAiGroup(name, 'admin', signal), 15_000, '建群超时', controller);
    if (creation !== controller) return;
    if (!group?.id) throw new Error('缺少建群回执');
    await loadGroups();
  } catch {
    if (creation === controller) createUnconfirmed.value = true;
  } finally {
    if (creation === controller) creating.value = false;
  }
}

// A missing receipt must never turn a membership check into a second write.
async function updateMembers(change?: PickEmployee | string): Promise<void> {
  const g = activeGroup.value;
  if (!g || editing.value || sending.value || (change && needsMemberCheck.value)) return;
  const controller = new AbortController();
  membership = controller;
  editing.value = true;
  memberNotice.value = '';
  if (change) uncertainGroups.add(g.id);
  const action = typeof change === 'string' ? '移出' : change ? '添加' : '核对';
  try {
    const updated = await readWithDeadline(async signal => {
      if (!change) return readableGroups(await fetchAiGroups('admin', signal)).find(row => row.id === g.id);
      return typeof change === 'string'
        ? removeAiGroupMember(g.id, change, 'admin', signal)
        : addAiGroupMember(g.id, change, 'admin', signal);
    }, 15_000, '成员操作超时', controller);
    if (membership !== controller) return;
    if (!updated || updated.id !== g.id || !Array.isArray(updated.members)
      || updated.members.some(row => !row?.employee_id)) throw new Error('成员回执不完整');
    uncertainGroups.delete(g.id);
    if (change) {
      const employee = typeof change === 'string' ? change : change.employee_id;
      const present = updated.members.some(row => row.employee_id === employee);
      if (present !== (typeof change !== 'string')) {
        memberNotice.value = '未能' + action + '该成员，请核对群成员名单。';
        return;
      }
    }
    activeGroup.value = updated;
    groups.value = groups.value.map(row => row.id === g.id ? updated : row);
    emit('group-updated', updated);
  } catch {
    if (membership === controller) memberNotice.value = action + '成员结果未确认，请先核对群成员。';
  } finally {
    if (membership === controller) editing.value = false;
  }
}

async function loadEmployees(): Promise<void> {
  if (catalogBusy.value) return;
  const controller = new AbortController();
  catalog = controller;
  catalogBusy.value = true;
  catalogFailed.value = false;
  try {
    const rows = await readWithDeadline(async signal => {
      const res = await apiFetch('/api/admin/ai-groups/candidates', { headers: { 'Content-Type': 'application/json' }, signal });
      if (res.ok === false || res.status >= 400) throw new Error('员工列表请求失败');
      const json = await res.json();
      const entries = json.data?.candidates ?? json.candidates;
      if (json.success === false || json.data?.success === false || !Array.isArray(entries)) throw new Error('员工列表不可用');
      return entries;
    }, 15_000, '员工列表读取超时', controller);
    if (catalog !== controller) return;
    employees.value = rows.filter(r => typeof r?.employee_id === 'string' && r.employee_id.trim())
      .map(r => ({
        employee_id: r.employee_id.trim(),
        mod_id: String(r.mod_id || '').trim(),
        name: String(r.name || r.employee_id).trim(),
        avatar: String(r.avatar || '').trim(),
        summary: String(r.summary || '').trim(),
      }));
  } catch {
    if (catalog === controller) catalogFailed.value = true;
  } finally {
    if (catalog === controller) catalogBusy.value = false;
  }
}

onMounted(() => {
  if (props.group) void selectGroup(props.group);
  else void loadGroups();
  loadEmployees();
});
</script>

<style scoped>
.aigc-error { padding: 8px 18px; background: var(--color-warning-soft, #fff7e6); font-size: 13px; }
.aigc { position:relative; display: flex; height: 100%; min-height: 0; background: var(--color-bg, #f5f6f7); }
.aigc-list { width: 280px; border-right: 1px solid var(--color-border, #e5e7eb); background: var(--color-surface, #fff); display: flex; flex-direction: column; }
.aigc-list__head { display: flex; align-items: center; justify-content: space-between; padding: 14px 16px; font-weight: 600; border-bottom: 1px solid var(--color-border, #e5e7eb); }
.aigc-list__body { overflow-y: auto; flex: 1; }
.aigc-group { display: flex; gap: 10px; align-items: center; width: 100%; padding: 12px 16px; border: none; background: none; cursor: pointer; text-align: left; border-bottom: 1px solid var(--color-border-weak, #f0f0f0); }
.aigc-group.is-active { background: var(--color-primary-soft, #eef4ff); }
.aigc-chat__identity { display:flex; align-items:center; gap:10px; min-width:0; }
.aigc-group__main { min-width: 0; }
.aigc-group__name { font-size: 14px; font-weight: 500; }
.aigc-group__sub { font-size: 12px; color: var(--color-text-2, #888); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.aigc-chat { flex: 1; display: flex; flex-direction: column; min-width: 0; }
.aigc-chat--empty { align-items: center; justify-content: center; }
.aigc-chat__head { display: flex; align-items: center; justify-content: space-between; padding: 12px 18px; border-bottom: 1px solid var(--color-border, #e5e7eb); background: var(--color-surface, #fff); }
.aigc-chat__title { font-weight: 600; }
.aigc-chat__sub { font-size: 12px; color: var(--color-text-2, #888); }
.aigc-members { position:absolute; z-index:3; right:0; top:64px; bottom:0; width:min(280px, 85%); box-sizing:border-box; box-shadow:-8px 0 24px #182b4910; border-left: 1px solid var(--color-border, #e5e7eb); background: var(--color-surface, #fff); padding: 12px 14px; overflow-y: auto; }
.aigc-members__head { font-size: 12px; color: var(--color-text-2, #888); margin: 12px 0 6px; }
.aigc-member { display: flex; align-items: center; justify-content: space-between; width: 100%; padding: 8px 4px; border: none; background: none; border-bottom: 1px solid var(--color-border-weak, #f0f0f0); cursor: default; gap: 8px; }
.aigc-member__main { display: flex; align-items: center; gap: 8px; min-width: 0; }
.aigc-member__avatar { width: 28px; height: 28px; border-radius: 7px; background: #5b8def22; color: #3a5bb8; display: flex; align-items: center; justify-content: center; font-size: 12px; flex: none; overflow: hidden; }
.aigc-member__avatar-img { width: 100%; height: 100%; display: block; object-fit: cover; }
.aigc-member--add { cursor: pointer; }
.aigc-member__name { font-size: 13px; }
.aigc-member__add { color: #3370ff; }
.aigc-icon-btn { border: none; background: none; font-size: 18px; cursor: pointer; color: var(--color-text-2, #666); }
.aigc-text-btn { border: 1px solid var(--color-border, #ddd); background: none; border-radius: 6px; padding: 4px 10px; font-size: 12px; cursor: pointer; }
.aigc-text-btn.is-active { background:#e6efff; color:#245bdb; border-color:#c7d9ff; }
.aigc-text-btn--danger { color: #e34d59; border-color: #f0c2c5; }
.aigc-empty { color: var(--color-text-2, #999); font-size: 13px; padding: 20px; text-align: center; }
.aigc-empty--sm { padding: 8px; text-align: left; }
</style>
