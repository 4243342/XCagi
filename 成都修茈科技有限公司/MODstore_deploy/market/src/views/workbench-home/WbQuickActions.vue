<script setup lang="ts">
import { computed } from 'vue'
import type { WorkbenchHomeCtx } from './assemble'

// 对齐桌面端「智能对话」顶部快捷话术条
const props = defineProps<{ wb: WorkbenchHomeCtx }>()

const { homeSuggestionChips, applyStarterPrompt, onWbNewChat } = props.wb

const FALLBACK_CHIPS = ['帮我分析数据', '写一份方案', '总结文档要点']

const quickChips = computed(() => {
  const list = homeSuggestionChips.value.filter((t) => String(t || '').trim())
  return list.length ? list : FALLBACK_CHIPS
})
</script>

<template>
  <div class="wb-smart-quick-actions" role="toolbar" aria-label="快捷话术">
    <button
      v-for="text in quickChips"
      :key="`quick-${text}`"
      type="button"
      class="wb-smart-quick-btn"
      @click="applyStarterPrompt(text)"
    >
      {{ text }}
    </button>
    <button
      type="button"
      class="wb-smart-quick-btn wb-smart-quick-btn--new"
      @click="onWbNewChat"
    >
      新对话
    </button>
  </div>
</template>
