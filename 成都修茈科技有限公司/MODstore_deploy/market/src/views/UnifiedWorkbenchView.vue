<template>
  <div class="unified-workbench">
    <header class="unified-toolbar">
      <div class="mode-tabs mode-tabs--desktop" role="tablist" aria-label="制作中心视图">
        <button
          v-for="tab in CREATOR_TABS"
          :key="tab.mode"
          type="button"
          role="tab"
          class="mode-tab"
          :class="{ 'mode-tab--active': viewMode === tab.mode }"
          :aria-selected="viewMode === tab.mode"
          @click="setCreatorMode(tab.mode)"
        >
          {{ tab.label }}
        </button>
      </div>
      <label class="mode-tabs-mobile" aria-label="当前视图">
        <span class="mode-tabs-mobile-label">当前视图</span>
        <select class="mode-tabs-mobile-select input" :value="viewMode" @change="onMobileViewChange">
          <option v-for="tab in CREATOR_TABS" :key="'m-' + tab.mode" :value="tab.mode">
            {{ tab.shortLabel }}
          </option>
        </select>
      </label>

      <div
        v-if="viewMode === 'modules'"
        class="module-tabs mode-tabs--desktop"
        role="tablist"
        aria-label="模块类型"
      >
        <button
          v-for="tab in MODULE_TYPE_TABS"
          :key="tab.type"
          type="button"
          role="tab"
          class="module-tab"
          :class="{ 'module-tab--active': activeModuleType === tab.type }"
          :aria-selected="activeModuleType === tab.type"
          @click="setModuleType(tab.type)"
        >
          {{ tab.label }}
        </button>
      </div>
      <label v-if="viewMode === 'modules'" class="mode-tabs-mobile" aria-label="模块类型">
        <span class="mode-tabs-mobile-label">模块类型</span>
        <select class="mode-tabs-mobile-select input" :value="activeModuleType" @change="onMobileModuleChange">
          <option v-for="tab in MODULE_TYPE_TABS" :key="'mt-' + tab.type" :value="tab.type">
            {{ tab.label }}
          </option>
        </select>
      </label>
    </header>

    <section class="focus-layout">
      <EmployeePanel v-if="viewMode === 'employee'" class="focus-embed" />
      <template v-else>
        <ScriptWorkflowPanel v-if="activeModuleType === 'script'" />
        <VibeCodeSkillPanel v-else-if="activeModuleType === 'code_skill'" />
        <OpenApiConnectorsPanel v-else-if="activeModuleType === 'integrations'" />
        <WorkflowPanel v-else-if="activeModuleType === 'workflow'" />
        <RepositoryPanel v-else />
      </template>
    </section>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useWorkbenchSidebarStore } from '../stores/workbenchSidebar'
import EmployeePanel from '../components/workbench/EmployeePanel.vue'
import OpenApiConnectorsPanel from '../components/workbench/OpenApiConnectorsPanel.vue'
import RepositoryPanel from '../components/workbench/RepositoryPanel.vue'
import ScriptWorkflowPanel from '../components/workbench/ScriptWorkflowPanel.vue'
import VibeCodeSkillPanel from '../components/workbench/VibeCodeSkillPanel.vue'
import WorkflowPanel from '../components/workbench/WorkflowPanel.vue'
import {
  CREATOR_TABS,
  DEFAULT_MODULE_TYPE,
  MODULE_TYPE_TABS,
  normalizeCreatorQuery,
  type CreatorMode,
  type ModuleType,
} from '../domain/workbenchMakers'

const route = useRoute()
const router = useRouter()
const wbSidebar = useWorkbenchSidebarStore()

const creatorState = computed(() => normalizeCreatorQuery(route.query as Record<string, unknown>))
const viewMode = computed<CreatorMode>(() => creatorState.value.mode)
const activeModuleType = computed<ModuleType>(() => creatorState.value.moduleType)
const lastModuleType = ref<ModuleType>(DEFAULT_MODULE_TYPE)

watch(
  activeModuleType,
  (type) => {
    if (viewMode.value === 'modules') lastModuleType.value = type
  },
  { immediate: true },
)

function buildCanonicalQuery(mode: CreatorMode, moduleType: ModuleType): Record<string, string | string[]> {
  const query = { ...route.query } as Record<string, string | string[]>
  delete query.module
  delete query.moduleType
  delete query.type
  query.focus = mode === 'employee' ? 'employee' : 'modules'
  if (mode === 'modules') query.type = moduleType
  return query
}

watch(
  creatorState,
  (state) => {
    if (!state.needsCanonicalRedirect) return
    // 测试或嵌入场景下可能未注册该命名路由，避免重定向抛错导致页面挂载失败
    if (!router.hasRoute('workbench-unified')) return
    void router.replace({
      name: 'workbench-unified',
      query: buildCanonicalQuery(state.mode, state.moduleType),
    })
  },
  { immediate: true },
)

function setCreatorMode(mode: CreatorMode) {
  void router.replace({
    name: 'workbench-unified',
    query: buildCanonicalQuery(mode, mode === 'modules' ? lastModuleType.value : activeModuleType.value),
  })
}

function setModuleType(type: ModuleType) {
  void router.replace({
    name: 'workbench-unified',
    query: buildCanonicalQuery('modules', type),
  })
}

function onMobileViewChange(ev: Event) {
  const sel = ev.target as HTMLSelectElement | null
  const mode = String(sel?.value || '').trim()
  if (mode === 'employee' || mode === 'modules') setCreatorMode(mode)
}

function onMobileModuleChange(ev: Event) {
  const sel = ev.target as HTMLSelectElement | null
  const raw = String(sel?.value || '').trim()
  const match = MODULE_TYPE_TABS.find((t) => t.type === raw)
  if (match) setModuleType(match.type)
}

/** 管理类统一工作台：桌面端默认折叠聊天侧栏，留出能力货架/编排视图宽度 */
function applyManagementSidebarDefault() {
  if (typeof window === 'undefined') return
  if (window.matchMedia('(max-width: 768px)').matches) {
    wbSidebar.closeMobile()
    return
  }
  try {
    if (localStorage.getItem('wb_sidebar_keep_expanded') === '1') return
  } catch {
    /* ignore */
  }
  wbSidebar.sidebarCollapsed = true
}

onMounted(() => {
  applyManagementSidebarDefault()
})

watch(
  () => wbSidebar.sidebarCollapsed,
  (collapsed) => {
    if (typeof window === 'undefined' || window.matchMedia('(max-width: 768px)').matches) return
    try {
      if (!collapsed) localStorage.setItem('wb_sidebar_keep_expanded', '1')
    } catch {
      /* ignore */
    }
  },
)
</script>

<style scoped>
.unified-workbench {
  display: flex;
  flex-direction: column;
  min-height: 0;
  height: 100%;
  background: #050505;
}

.unified-toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.6rem 1rem;
  padding: 0.35rem 0.5rem;
}

.mode-tabs {
  display: flex;
  flex-wrap: nowrap;
  gap: 2px;
  max-width: 100%;
  overflow-x: auto;
  overflow-y: hidden;
  -webkit-overflow-scrolling: touch;
  scrollbar-width: thin;
  padding-bottom: 2px;
}

.module-tabs {
  display: flex;
  flex-wrap: nowrap;
  align-items: center;
  gap: 2px;
  max-width: 100%;
  overflow-x: auto;
  overflow-y: hidden;
  -webkit-overflow-scrolling: touch;
  scrollbar-width: thin;
  padding: 2px;
  border-radius: 10px;
  background: rgba(255, 255, 255, 0.03);
}

.mode-tabs-mobile {
  display: none;
  align-items: center;
  gap: 0.5rem;
  flex: 1 1 auto;
  min-width: 0;
}

.mode-tabs-mobile-label {
  font-size: 12px;
  color: rgba(240, 240, 245, 0.45);
  white-space: nowrap;
}

.mode-tabs-mobile-select {
  flex: 1 1 auto;
  min-width: 0;
  min-height: 36px;
  font-size: 13px;
}

.mode-tab {
  border: none;
  border-radius: 8px;
  background: transparent;
  color: rgba(240, 240, 245, 0.4);
  padding: 5px 10px;
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
  transition: all 180ms cubic-bezier(0.4, 0, 0.2, 1);
  white-space: nowrap;
  flex-shrink: 0;
}

.mode-tab:hover {
  background: rgba(129, 140, 248, 0.08);
  color: rgba(240, 240, 245, 0.7);
}

.mode-tab--active {
  background: rgba(129, 140, 248, 0.12);
  color: rgba(240, 240, 245, 0.95);
  border: none;
  box-shadow: none;
}

.module-tab {
  border: none;
  border-radius: 7px;
  background: transparent;
  color: rgba(240, 240, 245, 0.45);
  padding: 4px 10px;
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
  white-space: nowrap;
  flex-shrink: 0;
  transition: all 180ms cubic-bezier(0.4, 0, 0.2, 1);
}

.module-tab:hover {
  color: rgba(240, 240, 245, 0.78);
}

.module-tab--active {
  background: rgba(129, 140, 248, 0.18);
  color: rgba(240, 240, 245, 0.95);
}

.focus-layout {
  flex: 1 1 auto;
  min-height: 0;
  display: flex;
  flex-direction: column;
  min-width: 0;
}

.focus-embed {
  flex: 1 1 auto;
  min-height: 0;
  min-width: 0;
  overflow: auto;
}

@media (max-width: 768px) {
  .mode-tabs--desktop {
    display: none;
  }

  .mode-tabs-mobile {
    display: flex;
  }

  .unified-toolbar {
    padding-left: 2.75rem;
  }
}

@media (min-width: 769px) {
  .mode-tabs-mobile {
    display: none;
  }
}

html[data-workbench-theme='light'] .unified-workbench {
  background: #f5f5f7;
}

html[data-workbench-theme='light'] .mode-tab {
  color: #86868b;
}

html[data-workbench-theme='light'] .mode-tab:hover {
  background: rgba(0, 0, 0, 0.04);
  color: #1d1d1f;
}

html[data-workbench-theme='light'] .mode-tab--active {
  background: rgba(0, 113, 227, 0.08);
  color: #1d1d1f;
}

html[data-workbench-theme='light'] .module-tabs {
  background: rgba(0, 0, 0, 0.03);
}

html[data-workbench-theme='light'] .module-tab {
  color: #6e6e73;
}

html[data-workbench-theme='light'] .module-tab:hover {
  color: #1d1d1f;
}

html[data-workbench-theme='light'] .module-tab--active {
  background: rgba(0, 113, 227, 0.12);
  color: #1d1d1f;
}

html[data-workbench-theme='light'] .mode-tabs-mobile-label {
  color: #86868b;
}
</style>
