<template>
  <div class="wb-sidebar-nav-links">
    <router-link
      v-for="item in items"
      :key="item.key"
      :to="item.query ? { name: item.name, query: item.query } : { name: item.name }"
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

const props = defineProps<{ routeName: string }>()
defineEmits<{ navigate: [] }>()
const route = useRoute()

type NavItem = {
  key: string
  name: string
  label: string
  query?: Record<string, string>
}

const items: NavItem[] = [
  { key: 'chat', name: 'workbench-home', label: '智能对话' },
  { key: 'market', name: 'ai-store', label: 'AI 市场' },
  { key: 'employee-maker', name: 'workbench-unified', query: { focus: 'employee' }, label: 'AI 员工制作' },
  { key: 'module-maker', name: 'workbench-unified', query: { focus: 'modules' }, label: '模块制作' },
  { key: 'employees', name: 'workbench-employees', label: '我的员工' },
  { key: 'deliveries', name: 'customer-deliveries', label: '我的交付' },
]

function isActive(item: NavItem): boolean {
  if (props.routeName !== item.name) return false
  if (item.name !== 'workbench-unified') return true
  return String(route.query.focus || '') === String(item.query?.focus || '')
}
</script>
