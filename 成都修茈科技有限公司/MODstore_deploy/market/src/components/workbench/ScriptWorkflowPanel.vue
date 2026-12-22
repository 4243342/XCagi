<template>
  <section class="workbench-panel">
    <ScriptWorkflowListView />
  </section>
</template>

<script setup lang="ts">
import ScriptWorkflowListView from '../../views/ScriptWorkflowListView.vue'
</script>

<style scoped>
.workbench-panel {
  flex: 1 1 auto;
  min-height: 0;
  min-width: 0;
  overflow-y: auto;
}
</style>
