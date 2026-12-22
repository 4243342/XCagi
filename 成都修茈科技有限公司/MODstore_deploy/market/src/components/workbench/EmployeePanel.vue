<template>
  <section class="workbench-panel employee-ai-panel">
    <SimpleEmployeeMaker />
  </section>
</template>

<script setup lang="ts">
import SimpleEmployeeMaker from './SimpleEmployeeMaker.vue'
</script>

<style scoped>
.workbench-panel {
  min-height: 0;
}

.employee-ai-panel {
  flex: 1 1 auto;
  min-height: 0;
  height: 100%;
  display: flex;
  flex-direction: column;
  overflow: hidden;
}
</style>
