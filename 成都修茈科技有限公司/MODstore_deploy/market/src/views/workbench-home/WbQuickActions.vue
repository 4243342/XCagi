<script setup lang="ts">
import { computed } from 'vue'
import ChatQuickActions from '@host/components/chat/ChatQuickActions.vue'
import type { WorkbenchHomeCtx } from './assemble'

// 直接复用宿主（桌面端）快捷话术组件，保证与产品端完全一致
const props = defineProps<{ wb: WorkbenchHomeCtx }>()

const { homeSuggestionChips, applyStarterPrompt } = props.wb

const FALLBACK_CHIPS = ['帮我分析数据', '写一份方案', '总结文档要点']

const quickChips = computed(() => {
  const list = homeSuggestionChips.value.filter((t) => String(t || '').trim())
  return list.length ? list : FALLBACK_CHIPS
})

const quickButtons = computed(() => quickChips.value.map((text) => ({ text, label: text })))
</script>

<template>
  <div class="wb-smart-quick-actions" role="toolbar" aria-label="快捷话术">
    <ChatQuickActions :buttons="quickButtons" @quick="(text: string) => applyStarterPrompt(text)" />
  </div>
</template>

<style scoped>
.wb-smart-quick-actions :deep(.quick-actions) {
  display: flex;
  align-items: center;
  gap: 6px;
}

.wb-smart-quick-actions :deep(.quick-btn) {
  padding: 5px 12px;
  border-radius: 999px;
  border: 1px solid var(--xc-token-border-default, rgba(0, 0, 0, 0.1));
  background: var(--xc-token-bg-surface, transparent);
  color: inherit;
  font-size: 12px;
  line-height: 1.5;
  white-space: nowrap;
  cursor: pointer;
  transition: background 150ms ease, border-color 150ms ease;
}

.wb-smart-quick-actions :deep(.quick-btn:hover) {
  background: var(--xc-token-bg-hover, rgba(0, 0, 0, 0.05));
}
</style>
