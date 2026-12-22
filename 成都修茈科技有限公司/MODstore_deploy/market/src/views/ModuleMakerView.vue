<template>
  <div class="unified-workbench module-maker-page">
    <header class="unified-toolbar">
      <div class="module-tabs mode-tabs--desktop" role="tablist" aria-label="模块类型">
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
      <label class="mode-tabs-mobile" aria-label="模块类型">
        <span class="mode-tabs-mobile-label">模块类型</span>
        <select class="mode-tabs-mobile-select input" :value="activeModuleType" @change="onMobileModuleChange">
          <option v-for="tab in MODULE_TYPE_TABS" :key="'mt-' + tab.type" :value="tab.type">
            {{ tab.shortLabel }}
          </option>
        </select>
      </label>
    </header>

    <section class="focus-layout">
      <ScriptWorkflowPanel v-if="activeModuleType === 'script'" />
      <VibeCodeSkillPanel v-else-if="activeModuleType === 'code_skill'" />
      <OpenApiConnectorsPanel v-else-if="activeModuleType === 'integrations'" />
      <WorkflowPanel v-else-if="activeModuleType === 'workflow'" />
      <RepositoryPanel v-else />
    </section>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import OpenApiConnectorsPanel from '../components/workbench/OpenApiConnectorsPanel.vue'
import RepositoryPanel from '../components/workbench/RepositoryPanel.vue'
import ScriptWorkflowPanel from '../components/workbench/ScriptWorkflowPanel.vue'
import VibeCodeSkillPanel from '../components/workbench/VibeCodeSkillPanel.vue'
import WorkflowPanel from '../components/workbench/WorkflowPanel.vue'
import { MODULE_TYPE_TABS, normalizeCreatorQuery, type ModuleType } from '../domain/workbenchMakers'

const route = useRoute()
const router = useRouter()
const activeModuleType = computed<ModuleType>(() => normalizeCreatorQuery(route.query as Record<string, unknown>).moduleType)

function setModuleType(type: ModuleType) {
  void router.replace({ name: 'workbench-modules', query: { ...route.query, type } })
}
function onMobileModuleChange(e: Event) {
  setModuleType((e.target as HTMLSelectElement).value as ModuleType)
}
</script>
