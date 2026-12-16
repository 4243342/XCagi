<template>
  <div class="xcmax-admin-view admin-screen" id="view-xcmax-admin">
    <nav class="admin-tab-bar" role="tablist" aria-label="服务器后台分区">
      <button
        v-for="tab in adminTabs"
        :key="tab.id"
        type="button"
        role="tab"
        class="admin-tab"
        :class="{ active: activeTab === tab.id }"
        :aria-selected="activeTab === tab.id"
        @click="activeTab = tab.id"
      >
        {{ tab.label }}
      </button>
    </nav>

    <div v-show="activeTab === 'overview'" class="page-content">
      <div class="page-header">
        <h2>服务器后台总览</h2>
        <div class="header-actions">
          <button class="btn btn-primary" type="button" @click="openDeployModal">
            <i class="fa fa-cloud-upload" aria-hidden="true"></i>
            推送更新包
          </button>
          <button class="btn btn-secondary" :disabled="refreshing" @click="refreshAll">
            <i class="fa fa-refresh" :class="{ 'fa-spin': refreshing }" aria-hidden="true"></i>
            {{ refreshing ? '刷新中...' : '刷新状态' }}
          </button>
        </div>
      </div>

      <AdminSectionNav v-model="overviewSection" label="总览内容" :items="[{ value: 'health', label: '服务健康' }, { value: 'release', label: '版本发布' }, { value: 'sync', label: '同步与冲突' }, { value: 'modules', label: '扩展注册' }]" />
      <div class="admin-grid admin-pane" :class="{ 'is-entering': overviewEntering }" tabindex="0" aria-label="总览内容区">
        <!-- 本地节点 -->
        <div :hidden="overviewSection !== 'health'" class="admin-card">
          <div class="card-header">
            <i class="fa fa-desktop card-icon" aria-hidden="true"></i>
            <h3>本地服务健康</h3>
            <span class="status-badge" :class="localStatus.state !== 'ready' ? 'badge-info' : localStatus.ok ? 'badge-ok' : 'badge-err'">
              {{ observationLabel(localStatus.state) || (localStatus.ok ? '服务健康' : '服务异常') }}
            </span>
          </div>
          <div v-if="localStatus.state === 'loading'" class="card-state card-state--skeleton" role="status" aria-busy="true">
            <el-skeleton animated :rows="3" />
            <span class="sr-only">正在读取…</span>
          </div>
          <p v-else-if="localStatus.state !== 'ready'" class="card-state" :class="`is-${localStatus.state}`">{{ ({ error: '读取失败，请点右上角「刷新状态」重试' })[localStatus.state] || '尚未读取，点右上角「刷新状态」获取' }}</p>
          <dl v-else class="card-info">
            <dt>版本</dt><dd>{{ localStatus.version || '—' }}</dd>
            <dt>数据库</dt><dd>{{ localStatus.database || '—' }}</dd>
            <dt>运行时间</dt><dd>{{ localStatus.uptime || '—' }}</dd>
            <dt>本地地址</dt><dd>{{ localStatus.address }}</dd>
          </dl>
        </div>

        <!-- 远端服务器 -->
        <div :hidden="overviewSection !== 'health'" class="admin-card">
          <div class="card-header">
            <i class="fa fa-server card-icon" aria-hidden="true"></i>
            <h3>远端服务器</h3>
            <span class="status-badge" :class="remoteStatus.state !== 'ready' ? 'badge-info' : remoteStatus.reachable ? 'badge-ok' : 'badge-warn'">
              {{ observationLabel(remoteStatus.state) || (remoteStatus.reachable ? '在线' : '离线') }}
            </span>
          </div>
          <div v-if="remoteStatus.state === 'loading'" class="card-state card-state--skeleton" role="status" aria-busy="true">
            <el-skeleton animated :rows="3" />
            <span class="sr-only">正在读取…</span>
          </div>
          <p v-else-if="remoteStatus.state !== 'ready'" class="card-state" :class="`is-${remoteStatus.state}`">{{ ({ error: '读取失败，请点右上角「刷新状态」重试' })[remoteStatus.state] || '尚未读取，点右上角「刷新状态」获取' }}</p>
          <dl v-else class="card-info">
            <dt>地址</dt><dd>{{ remoteStatus.address || '—' }}</dd>
            <dt>延迟</dt><dd>{{ remoteStatus.latencyMs != null ? `${remoteStatus.latencyMs} ms` : '—' }}</dd>
            <dt>版本</dt><dd>{{ remoteStatus.version || '—' }}</dd>
            <dt>部署时间</dt><dd>{{ remoteStatus.deployTime || '—' }}</dd>
          </dl>
        </div>

        <AdminReleaseStatusCard :hidden="overviewSection !== 'release'"
          ref="releaseStatusCard"
          :local-version="localStatus.version"
          @open-deploy="openDeployModal"
        />

        <!-- 自治健康 -->
        <div :hidden="overviewSection !== 'health'" class="admin-card">
          <div class="card-header">
            <i class="fa fa-heartbeat card-icon" aria-hidden="true"></i>
            <h3>自治健康</h3>
            <span class="status-badge" :class="autonomyHealth.alive == null ? 'badge-info' : autonomyHealth.alive ? 'badge-ok' : 'badge-err'">
              {{ autonomyHealthLoading ? '读取中' : autonomyHealth.alive == null ? '状态未知' : autonomyHealth.alive ? '服务存活' : '不可达' }}
            </span>
          </div>
          <p v-if="autonomyHealthLoading || (autonomyHealth.alive == null && !autonomyHealth.error)" class="card-state" :class="{ 'is-loading': autonomyHealthLoading }">
            {{ autonomyHealthLoading ? '正在读取…' : '尚未读取，点下方「刷新自治健康」获取' }}
          </p>
          <dl v-else class="card-info">
            <dt>审批服务</dt><dd>{{ autonomyHealth.service || '—' }}</dd>
            <dt>最近一次闭环</dt><dd>{{ autonomyHealth.loopStatus && autonomyHealth.loopStatus !== 'unknown' ? autonomyHealth.loopStatus : '未知' }}</dd>
            <dt>运行编号</dt><dd class="mono small">{{ autonomyHealth.loopRunId || '—' }}</dd>
            <dt>闭环缺口</dt><dd>{{ autonomyHealth.gapCount ?? '—' }}</dd>
          </dl>
          <p v-if="autonomyHealth.error" class="release-error">{{ autonomyHealth.error }}</p>
          <div class="card-actions">
            <button class="btn btn-secondary btn-sm" :disabled="autonomyHealthLoading" @click="loadAutonomyHealth">
              {{ autonomyHealthLoading ? '读取中…' : '刷新自治健康' }}
            </button>
            <button class="btn btn-primary btn-sm" type="button" @click="activeTab = 'autonomy'">打开自治总览</button>
          </div>
        </div>

        <!-- 同步状态 -->
        <div :hidden="overviewSection !== 'sync'" class="admin-card">
          <div class="card-header">
            <i class="fa fa-refresh card-icon" aria-hidden="true"></i>
            <h3>双向同步</h3>
            <span class="status-badge" :class="syncStatus.state !== 'ready' ? 'badge-info' : syncStatus.healthy && syncStatus.lastPullOk === true ? 'badge-ok' : 'badge-warn'">
              {{ observationLabel(syncStatus.state) || (syncStatus.healthy ? syncStatus.peer : '待同步') }}
            </span>
          </div>
          <div v-if="syncStatus.state === 'loading'" class="card-state card-state--skeleton" role="status" aria-busy="true">
            <el-skeleton animated :rows="4" />
            <span class="sr-only">正在读取…</span>
          </div>
          <p v-else-if="syncStatus.state !== 'ready'" class="card-state" :class="`is-${syncStatus.state}`">{{ ({ error: '读取失败，请点右上角「刷新状态」重试' })[syncStatus.state] || '尚未读取，点右上角「刷新状态」获取' }}</p>
          <dl v-else class="card-info">
            <dt>最近拉取</dt><dd>{{ syncStatus.lastPullAt || '—' }} · {{ syncStatus.peer }}</dd>
            <dt>本地游标</dt><dd>{{ syncStatus.localCursor ?? '—' }}</dd>
            <dt>已拉取服务器游标</dt><dd>{{ syncStatus.remoteCursor ?? '—' }}</dd>
            <dt>待发送</dt><dd>{{ syncStatus.outboxCount != null ? `${syncStatus.outboxCount} 条` : '—' }}</dd>
            <dt>发送失败</dt><dd>{{ syncStatus.outboxFailedCount ?? '—' }}</dd>
            <dt>已收待应用</dt><dd>{{ syncStatus.inboxPendingCount ?? '—' }}</dd>
            <dt>最近收到变更</dt><dd>{{ syncStatus.lastReceivedAt || '—' }}</dd>
            <dt>冲突数</dt><dd>{{ syncStatus.conflictCount ?? '—' }}</dd>
          </dl>
          <div class="card-actions">
            <button class="btn btn-primary btn-sm" :disabled="syncing || !remoteStatus.reachable || syncStatus.peerConfigured === false" @click="triggerPush">
              {{ syncing ? '推送中...' : '推送本地变更' }}
            </button>
            <button class="btn btn-secondary btn-sm" :disabled="syncing || !remoteStatus.reachable || syncStatus.peerConfigured === false" @click="triggerPull">
              拉取服务器变更
            </button>
          </div>
        </div>

        <!-- 宿主与扩展注册清单（不是业务模块目录） -->
        <div :hidden="overviewSection !== 'modules'" class="admin-card admin-card--wide">
          <div class="card-header">
            <i class="fa fa-puzzle-piece card-icon" aria-hidden="true"></i>
            <h3>宿主与扩展注册清单</h3>
            <span class="status-badge badge-info">{{ hostComponents.length }} 个宿主组件 · {{ modPackages.length }} 个 Mod · {{ employeeModules.length }} 个员工包</span>
          </div>
          <div class="module-kind-tabs" role="tablist" aria-label="注册项类型">
            <button
              v-for="tab in MODULE_KIND_TABS"
              :key="tab.value"
              type="button"
              role="tab"
              :aria-selected="moduleKind === tab.value"
              :class="{ 'is-active': moduleKind === tab.value }"
              @click="moduleKind = tab.value"
            >{{ tab.label }} {{ tab.count }}</button>
          </div>
          <div v-if="visibleModules.length" class="module-table-scroll">
            <table class="module-table">
              <thead>
                <tr>
                  <th>注册项 ID</th>
                  <th>名称</th>
                  <th>类型</th>
                  <th>版本</th>
                  <th>来源</th>
                  <th>状态</th>
                  <th>同步范围</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="mod in visibleModules" :key="`${mod.kind}:${mod.module_id}`">
                  <td class="mono">{{ mod.module_id }}</td>
                  <td>{{ mod.display_name }}</td>
                  <td>
                    <span class="kind-badge" :class="`kind-${mod.kind}`">{{ mod.kind === 'employee' ? '员工包' : mod.kind === 'mod' ? 'Mod' : mod.kind === 'core' ? '宿主组件' : '其他注册项' }}</span>
                  </td>
                  <td class="mono">{{ mod.version || '—' }}</td>
                  <td>
                    <span class="source-badge" :class="`source-${mod.source}`">{{ sourceLabel(mod.source) }}</span>
                  </td>
                  <td>
                    <span class="status-badge" :class="mod.active ? 'badge-ok' : 'badge-dim'">
                      {{ mod.active ? '启用' : '禁用' }}
                    </span>
                  </td>
                  <td class="mono small">{{ mod.sync_scope || '—' }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <p v-else class="empty-hint">{{ modules.length ? '当前分类下没有注册项' : '暂无已注册项，可点右上角「刷新状态」重试' }}</p>
        </div>

        <!-- 冲突列表 -->
        <div :hidden="overviewSection !== 'sync'" class="admin-card admin-card--wide" v-if="syncStatus.conflictCount > 0">
          <div class="card-header">
            <i class="fa fa-exclamation-circle card-icon card-icon--warn" aria-hidden="true"></i>
            <h3>同步冲突</h3>
            <span class="status-badge badge-warn">{{ syncStatus.conflictCount }} 条待处理</span>
          </div>
          <div class="card-actions" style="margin-bottom:12px">
            <button class="btn btn-secondary btn-sm" @click="loadConflicts">刷新冲突列表</button>
          </div>
          <div v-if="conflicts.length" class="module-table-scroll">
            <table class="module-table">
              <thead>
                <tr><th>ID</th><th>实体类型</th><th>实体 ID</th><th>操作</th><th>冲突说明</th><th>收到时间</th><th>处理</th></tr>
              </thead>
              <tbody>
                <tr v-for="c in conflicts" :key="c.id">
                  <td class="mono">{{ c.id }}</td>
                  <td>{{ c.entity_type }}</td>
                  <td class="mono small">{{ c.entity_id }}</td>
                  <td>{{ c.operation }}</td>
                  <td class="small">{{ c.conflict_note || '—' }}</td>
                  <td class="small">{{ c.received_at }}</td>
                  <td>
                    <button class="btn btn-sm btn-primary" @click="resolveConflict(c.id,'apply')">应用</button>
                    &nbsp;
                    <button class="btn btn-sm btn-secondary" @click="resolveConflict(c.id,'skip')">跳过</button>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
          <p v-else class="empty-hint">点击「刷新冲突列表」加载详情</p>
        </div>

        <!-- 最近错误 -->
        <div :hidden="overviewSection !== 'health'" class="admin-card admin-card--wide" v-if="recentErrors.length">
          <div class="card-header">
            <i class="fa fa-exclamation-triangle card-icon" aria-hidden="true"></i>
            <h3>最近错误</h3>
            <span class="status-badge badge-err">{{ recentErrors.length }}</span>
          </div>
          <ul class="error-list">
            <li v-for="(err, i) in recentErrors" :key="i" class="error-item">
              <span class="error-time">{{ err.time }}</span>
              <span class="error-msg">{{ err.message }}</span>
            </li>
          </ul>
        </div>
      </div>
    </div>

    <div v-show="activeTab === 'orders'" class="page-content admin-tab-panel">
      <XCmaxAdminOrdersTab />
    </div>
    <div v-show="activeTab === 'autonomy'" class="page-content admin-tab-panel">
      <XCmaxAdminAutonomyTab />
    </div>
    <div v-show="activeTab === 'infra'" class="page-content admin-tab-panel">
      <XCmaxAdminInfraTab />
    </div>
    <div v-show="activeTab === 'duty'" class="page-content admin-tab-panel">
      <XCmaxAdminOpsTab />
    </div>
    <div v-show="activeTab === 'automation-policy'" class="page-content admin-tab-panel">
      <AutomationPolicyPanel />
    </div>
    <div v-if="activeTab === 'implementation-goals'" class="page-content admin-tab-panel">
      <ImplementationGoalsPanel />
    </div>
    <AdminDeployUpdateModal v-model="deployModalOpen" @done="handleDeployDone" />
  </div>
</template>

<script>
/** 供 App.vue keep-alive include 匹配，切换侧栏路由时保留总览数据 */
export default { name: 'XCmaxAdminView' }
</script>

<script setup>
import AdminSectionNav from '../components/admin/AdminSectionNav.vue'
import { computed, onActivated, onBeforeUnmount, onDeactivated, onMounted, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import XCmaxAdminInfraTab from '@/components/admin/XCmaxAdminInfraTab.vue'
import XCmaxAdminOpsTab from '@/components/admin/XCmaxAdminOpsTab.vue'
import XCmaxAdminAutonomyTab from '@/components/admin/XCmaxAdminAutonomyTab.vue'
import XCmaxAdminOrdersTab from '@/components/admin/XCmaxAdminOrdersTab.vue'
import AdminReleaseStatusCard from '../components/admin/AdminReleaseStatusCard.vue'
import AutomationPolicyPanel from '@/components/admin/AutomationPolicyPanel.vue'
import ImplementationGoalsPanel from '@/components/admin/ImplementationGoalsPanel.vue'
import AdminDeployUpdateModal from '@host/components/admin/AdminDeployUpdateModal.vue'
import { useXcmaxOverview } from './xcmaxAdmin/useXcmaxOverview'
import { useXcmaxSync } from './xcmaxAdmin/useXcmaxSync'
import { useXcmaxAutonomyHealth } from './xcmaxAdmin/useXcmaxAutonomyHealth'

const overviewSection = ref('health')
const adminTabs = [
  { id: 'overview', label: '总览' },
  { id: 'orders', label: '订单经营' },
  { id: 'autonomy', label: '自治总览' },
  { id: 'infra', label: '基础设施' },
  { id: 'duty', label: '编制与调度' },
  { id: 'automation-policy', label: '自动化方针' },
  { id: 'implementation-goals', label: '实现目标' },
]
const route = useRoute()
const activeTab = ref('overview')

const TAB_IDS = new Set(adminTabs.map((t) => t.id))
function applyTabFromRoute() {
  const tab = String(route.query.tab || '').trim()
  if (tab === 'duty-time-architecture') activeTab.value = 'overview'
  else if (tab && TAB_IDS.has(tab)) activeTab.value = tab
}
watch(() => route.query.tab, applyTabFromRoute, { immediate: true })

const {
  localStatus,
  remoteStatus,
  modules,
  recentErrors,
  sourceLabel,
  loadLocalStatus,
  loadRemoteStatus,
  loadModules,
} = useXcmaxOverview()

const moduleKind = ref('all')
const typedModules = computed(() => (Array.isArray(modules.value) ? modules.value : []).map((mod) => ({
  ...mod,
  kind: mod.source === 'employee' ? 'employee' : mod.source === 'core' ? 'core' : mod.source === 'local' ? 'mod' : 'other',
})))
const hostComponents = computed(() => typedModules.value.filter(mod => mod.kind === 'core'))
const modPackages = computed(() => typedModules.value.filter(mod => mod.kind === 'mod'))
const employeeModules = computed(() => typedModules.value.filter((mod) => mod.kind === 'employee'))
const visibleModules = computed(() => {
  return moduleKind.value === 'all' ? typedModules.value : typedModules.value.filter(mod => mod.kind === moduleKind.value)
})
const MODULE_KIND_TABS = computed(() => [
  { value: 'all', label: '全部', count: typedModules.value.length },
  { value: 'core', label: '宿主组件', count: hostComponents.value.length },
  { value: 'mod', label: 'Mod 包', count: modPackages.value.length },
  { value: 'employee', label: '员工包', count: employeeModules.value.length },
  ...(typedModules.value.some(mod => mod.kind === 'other') ? [{ value: 'other', label: '其他注册项', count: typedModules.value.filter(mod => mod.kind === 'other').length }] : []),
])

const {
  syncing,
  syncStatus,
  conflicts,
  loadSyncStatus,
  triggerPush,
  triggerPull,
  loadConflicts,
  resolveConflict,
  startSyncStream,
  stopSyncStream,
} = useXcmaxSync({ recentErrors })

const {
  autonomyHealthLoading,
  autonomyHealth,
  loadAutonomyHealth,
} = useXcmaxAutonomyHealth()

const refreshing = ref(false)
const deployModalOpen = ref(false)
/** 仅首屏播放卡片级联入场；分区直接切换，不保留旧面板的视图快照。 */
const overviewEntering = ref(true)
let enterTimer = null
onMounted(() => {
  enterTimer = window.setTimeout(() => { overviewEntering.value = false }, 700)
})
onBeforeUnmount(() => {
  if (enterTimer) window.clearTimeout(enterTimer)
})
const releaseStatusCard = ref(null)
/** 首次进入时拉取；之后依赖缓存与「刷新状态」 */
const overviewBootstrapped = ref(false)

function openDeployModal() {
  deployModalOpen.value = true
}

async function handleDeployDone() {
  await releaseStatusCard.value?.refresh?.()
}

function observationLabel(state) {
  return { unknown: '待检测', loading: '检测中', error: '读取失败，状态未知' }[state] || ''
}

async function refreshAll() {
  if (refreshing.value) return
  refreshing.value = true
  try {
    await Promise.all([
      loadLocalStatus(),
      loadRemoteStatus(),
      loadSyncStatus(),
      loadModules(),
      releaseStatusCard.value?.refresh?.(),
      loadAutonomyHealth(),
    ])
    if (syncStatus.value.conflictCount > 0) await loadConflicts()
  } finally {
    refreshing.value = false
  }
}

async function activateOverview() {
  if (!overviewBootstrapped.value) {
    await refreshAll()
    overviewBootstrapped.value = true
  }
  startSyncStream()
}
onMounted(activateOverview)
onActivated(activateOverview)

onDeactivated(stopSyncStream)
onBeforeUnmount(stopSyncStream)
</script>

<style scoped src="./XCmaxAdminView.css"></style>
