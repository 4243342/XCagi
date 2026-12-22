<template>
  <div class="wb-sidebar-nav-links">
    <router-link
      v-for="item in items"
      :key="item.key"
      :to="item.route.query ? { name: item.route.name, query: item.route.query } : { name: item.route.name }"
      class="wb-sidebar-mode-btn"
      :class="{ 'wb-sidebar-mode-btn--active': isActive(item) }"
      @click="$emit('navigate')"
    >
      <svg
        v-if="item.key === 'chat'"
        width="16"
        height="16"
        viewBox="0 0 16 16"
        fill="none"
        stroke="currentColor"
        stroke-width="1.4"
        stroke-linecap="round"
        stroke-linejoin="round"
      >
        <path d="M14 9.5a2 2 0 01-2 2H6l-3 2.5V3.5a2 2 0 012-2h7a2 2 0 012 2z" />
      </svg>
      <svg
        v-else-if="item.key === 'market'"
        width="16"
        height="16"
        viewBox="0 0 16 16"
        fill="none"
        stroke="currentColor"
        stroke-width="1.4"
        stroke-linecap="round"
        stroke-linejoin="round"
      >
        <path d="M3 2h10l-1.2 7.2a2 2 0 01-2 1.6H6.2a2 2 0 01-2-1.6L3 2zM5.5 13a1.5 1.5 0 003 0M3 2h10" />
      </svg>
      <svg
        v-else-if="item.key === 'employees' || item.key === 'employee-maker'"
        width="16"
        height="16"
        viewBox="0 0 16 16"
        fill="none"
        stroke="currentColor"
        stroke-width="1.4"
        stroke-linecap="round"
        stroke-linejoin="round"
      >
        <circle cx="6.5" cy="5.5" r="2.5" />
        <path d="M2 13c0-2.2 2-3.8 4.5-3.8S11 10.8 11 13M13 4.5v4M11 6.5h4" />
      </svg>
      <svg
        v-else-if="item.key === 'module-maker'"
        width="16"
        height="16"
        viewBox="0 0 16 16"
        fill="none"
        stroke="currentColor"
        stroke-width="1.4"
        stroke-linecap="round"
        stroke-linejoin="round"
      >
        <rect x="1.5" y="1.5" width="13" height="13" rx="2" />
        <path d="M5 8h6M8 5v6" />
      </svg>
      <svg
        v-else
        width="16"
        height="16"
        viewBox="0 0 16 16"
        fill="none"
        stroke="currentColor"
        stroke-width="1.3"
        stroke-linecap="round"
        stroke-linejoin="round"
      >
        <path d="M2 4h12v9H2zM5 2h6v4H5zM5 9h6" />
      </svg>
      <span>{{ item.label }}</span>
    </router-link>
  </div>
</template>

<script setup lang="ts">
import { useRoute } from 'vue-router'
import { WORKBENCH_MODULES, isWorkbenchModuleActive, type WorkbenchModule } from '../../domain/workbenchModules'

const props = defineProps<{ routeName: string }>()
defineEmits<{ navigate: [] }>()
const route = useRoute()

const items = WORKBENCH_MODULES

function isActive(item: WorkbenchModule): boolean {
  return isWorkbenchModuleActive(item, props.routeName, route.query as Record<string, unknown>)
}
</script>
