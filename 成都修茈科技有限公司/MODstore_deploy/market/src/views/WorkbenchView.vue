<template>
  <div class="workbench" :class="{ 'workbench--home': isWorkbenchHome }">
    <main class="workbench-main" :class="{ 'workbench-main--page-scroll': isPageScrollRoute }">
      <router-view v-slot="{ Component, route: childRoute }">
        <keep-alive :max="12">
          <component
            v-if="Component"
            :is="Component"
            :key="
              childRoute.name === 'mod-authoring'
                ? `mod-${String(childRoute.params?.modId || '')}`
                : String(childRoute.name || childRoute.fullPath)
            "
          />
        </keep-alive>
      </router-view>
    </main>
    <nav class="wb-mobile-tabbar">
      <a class="wb-mobile-tabbar-item" :class="{ 'wb-mobile-tabbar-item--active': isMarketTab }" @click.prevent="navigateTo({ name: 'ai-store' })">
        <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M6 2h12l-1.5 9a3 3 0 0 1-3 2.5h-3A3 3 0 0 1 7.5 11L6 2zM10 19a2 2 0 1 0 4 0M6 2h12" /></svg>
        <span>AI 市场</span>
      </a>
      <a class="wb-mobile-tabbar-item" :class="{ 'wb-mobile-tabbar-item--active': isEmployeeTab }" @click.prevent="navigateTo({ name: 'workbench-employee' })">
        <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="7" r="4" /><path d="M5.5 21c0-4.14 2.92-7.5 6.5-7.5s6.5 3.36 6.5 7.5" /></svg>
        <span>员工制作</span>
      </a>
      <a class="wb-mobile-tabbar-item" :class="{ 'wb-mobile-tabbar-item--active': isModuleTab }" @click.prevent="navigateTo({ name: 'workbench-modules' })">
        <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="18" height="18" rx="3" /><path d="M8 12h8M12 8v8" /></svg>
        <span>模块制作</span>
      </a>
    </nav>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { useRoute, useRouter } from 'vue-router'

const router = useRouter()
const route = useRoute()

const isWorkbenchHome = computed(() => String(route.name || '') === 'workbench-home')
const isMarketTab = computed(() => String(route.name || '') === 'ai-store')
const isEmployeeTab = computed(() => String(route.name || '') === 'workbench-employee')
const isModuleTab = computed(() => String(route.name || '') === 'workbench-modules')
const isPageScrollRoute = computed(() => {
  const n = String(route.name || '')
  return (
    n === 'workbench-employees' ||
    n === 'workbench-script-workflow-detail' ||
    n === 'workbench-script-workflow-new' ||
    n === 'workbench-script-workflow-edit' ||
    n === 'workbench-change-requests'
  )
})

async function navigateTo(routeLocation: Parameters<typeof router.push>[0]) {
  try {
    await router.push(routeLocation)
  } catch (err) {
    const msg = String((err as Error)?.message || err || '')
    if (msg.includes('Avoided redundant navigation')) return
    try {
      const resolved = router.resolve(routeLocation)
      window.location.assign(resolved.href)
    } catch {
      /* ignore */
    }
  }
}
</script>

<style scoped>
.workbench {
  display: flex;
  flex-direction: column;
  flex: 1 1 0%;
  height: 100%;
  min-height: 0;
  width: 100%;
  min-width: 0;
  background: #0a0a0a;
}

.workbench-main {
  flex: 1 1 auto;
  min-width: 0;
  min-height: 0;
}

.workbench-main--page-scroll {
  overflow-y: auto;
  overscroll-behavior: contain;
  -webkit-overflow-scrolling: touch;
}

html[data-workbench-theme='light'] .workbench {
  background: #f5f5f7;
}

.wb-mobile-tabbar {
  display: none;
}

@media (max-width: 768px) {
  .wb-mobile-tabbar {
    display: flex;
    flex-direction: row;
    align-items: center;
    justify-content: space-around;
    position: fixed;
    bottom: 0;
    left: 0;
    right: 0;
    height: 56px;
    padding-bottom: env(safe-area-inset-bottom);
    background: rgba(10, 10, 10, 0.95);
    backdrop-filter: blur(20px);
    -webkit-backdrop-filter: blur(20px);
    border-top: 1px solid rgba(255, 255, 255, 0.06);
    z-index: 200;
  }
  .wb-mobile-tabbar-item {
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    gap: 2px;
    flex: 1;
    min-width: 0;
    padding: 4px 0;
    color: rgba(240, 240, 245, 0.35);
    text-decoration: none;
    font-size: 9px;
    font-weight: 500;
    cursor: pointer;
    -webkit-tap-highlight-color: transparent;
    transition: color 150ms ease;
  }
  .wb-mobile-tabbar-item svg {
    flex-shrink: 0;
  }
  .wb-mobile-tabbar-item span {
    max-width: 100%;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .wb-mobile-tabbar-item--active {
    color: rgba(240, 240, 245, 0.95);
  }
  .workbench-main {
    padding-bottom: calc(56px + env(safe-area-inset-bottom));
    box-sizing: border-box;
  }
}

html[data-workbench-theme='light'] .wb-mobile-tabbar {
  background: rgba(245, 245, 247, 0.95);
  border-top-color: rgba(0, 0, 0, 0.08);
}
html[data-workbench-theme='light'] .wb-mobile-tabbar-item {
  color: #86868b;
}
html[data-workbench-theme='light'] .wb-mobile-tabbar-item--active {
  color: #1d1d1f;
}
</style>
