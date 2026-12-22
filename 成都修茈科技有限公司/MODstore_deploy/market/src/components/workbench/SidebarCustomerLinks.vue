<template>
  <div class="wb-sidebar-nav-links">
    <router-link
      v-for="item in items"
      :key="item.name"
      :to="{ name: item.name }"
      class="wb-sidebar-mode-btn"
      :class="{ 'wb-sidebar-mode-btn--active': routeName === item.name }"
      @click="$emit('navigate')"
    >
      <svg
        v-if="item.name === 'ai-store'"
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
        v-else-if="item.name === 'workbench-employee'"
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
        v-else-if="item.name === 'workbench-employees'"
        width="16"
        height="16"
        viewBox="0 0 16 16"
        fill="none"
        stroke="currentColor"
        stroke-width="1.4"
        stroke-linecap="round"
        stroke-linejoin="round"
      >
        <circle cx="6" cy="5.5" r="2.3" />
        <path d="M1.8 13c0-2.1 1.9-3.6 4.2-3.6s4.2 1.5 4.2 3.6" />
        <circle cx="11.5" cy="6" r="1.8" />
        <path d="M11 9.8c1.9.2 3.2 1.4 3.2 3.2" />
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
defineProps<{ routeName: string }>()
defineEmits<{ navigate: [] }>()

const items = [
  { name: 'ai-store', label: 'AI 市场' },
  { name: 'workbench-employee', label: '制作 AI 员工' },
  { name: 'workbench-employees', label: '我的员工' },
  { name: 'customer-deliveries', label: '我的交付' },
] as const
</script>
