<template>
  <div class="wb-sidebar-nav-links">
    <router-link
      v-for="item in items"
      :key="item.key"
      :to="item.route.query ? { name: item.route.name, query: item.route.query } : { name: item.route.name }"
      class="menu-item wb-sidebar-mode-btn"
      :class="{ 'active wb-sidebar-mode-btn--active': isActive(item) }"
      :aria-current="isActive(item) ? 'page' : undefined"
      @click="$emit('navigate')"
    >
      <span class="menu-item-icon" aria-hidden="true"><i class="fa" :class="item.iconClass"></i></span>
      <span>{{ item.label }}</span>
    </router-link>
  </div>
</template>

<script setup lang="ts">
import { WORKBENCH_MODULES, isWorkbenchModuleActive, type WorkbenchModule } from '../../domain/workbenchModules'

const props = defineProps<{ routeName: string }>()
defineEmits<{ navigate: [] }>()

const items = WORKBENCH_MODULES

function isActive(item: WorkbenchModule): boolean {
  return isWorkbenchModuleActive(item, props.routeName)
}
</script>
