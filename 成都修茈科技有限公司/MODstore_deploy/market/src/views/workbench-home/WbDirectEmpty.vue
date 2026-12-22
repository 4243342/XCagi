<script setup lang="ts">
import type { WorkbenchHomeCtx } from './assemble'

// 拆分自 WorkbenchHomeView.vue 模板（原第 218–271 行）；模板逐字迁移，行为不变。
const props = defineProps<{ wb: WorkbenchHomeCtx }>()

const { wbSidebar, directMessages, titleEnterDone, contentEnter, directTitleTw, directSubTw } = props.wb
</script>

<template>
  <div
    v-if="!directMessages.length"
    class="wb-direct-empty-body"
    :class="{ 'wb-content-enter': contentEnter }"
  >
    <div class="wb-direct-empty-columns">
      <div class="wb-direct-empty-stack">
        <div class="wb-direct-empty-title" :class="{ 'wb-title-enter': titleEnterDone }">
          <h1 :key="'direct-' + wbSidebar.activeMode" class="wb-direct-title">{{ directTitleTw.displayed.value }}</h1>
          <p :key="'sub-' + wbSidebar.activeMode" class="wb-direct-sub">
            {{ directSubTw.displayed.value }}<span v-if="directSubTw.isTyping.value" class="wb-cursor">▌</span>
          </p>
        </div>
      </div>
    </div>
  </div>
</template>
