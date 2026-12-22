<script setup lang="ts">
// 市场仅提供客户工作台导航；官方管理入口不在市场壳层。
import { storeToRefs } from 'pinia'
import { useRoute } from 'vue-router'
import { useAuthStore } from '../stores/auth'
import { useWalletStore } from '../stores/wallet'
import { useWorkbenchSidebarStore } from '../stores/workbenchSidebar'
import SidebarCustomerLinks from '../components/workbench/SidebarCustomerLinks.vue'
import SidebarUserMenu from '../components/workbench/SidebarUserMenu.vue'
import { formatConvTime } from './appShellTypes'

defineProps<{
  isAndroidEmbeddedShell: boolean
  isMobileViewport: boolean
  convSwipeOffset: Record<string, number>
}>()

defineEmits<{
  (e: 'new-chat'): void
  (e: 'pick-conversation', id: string): void
  (e: 'conv-touchstart', ev: TouchEvent, id: string): void
  (e: 'conv-touchmove', ev: TouchEvent, id: string): void
  (e: 'conv-touchend', id: string): void
  (e: 'conv-mousedown', ev: MouseEvent, id: string): void
  (e: 'remove-conversation', id: string): void
  (e: 'settings'): void
  (e: 'logout'): void
}>()

const route = useRoute()
const authStore = useAuthStore()
const walletStore = useWalletStore()
const wbSidebar = useWorkbenchSidebarStore()
const { username, levelProfile } = storeToRefs(authStore)
const { balance } = storeToRefs(walletStore)
</script>

<template>
  <aside
    v-if="!isAndroidEmbeddedShell"
    id="wb-sidebar"
    class="wb-sidebar"
    role="navigation"
    aria-label="工作台侧边栏"
    :class="{
      'wb-sidebar--collapsed': !isMobileViewport && wbSidebar.sidebarCollapsed,
      'wb-sidebar--mobile-open': wbSidebar.mobileOpen,
    }"
    :aria-hidden="isMobileViewport && !wbSidebar.mobileOpen ? 'true' : undefined"
    :inert="isMobileViewport && !wbSidebar.mobileOpen ? true : undefined"
  >
    <div class="sidebar-header wb-sidebar-brand-row">
      <div class="sidebar-brand" aria-label="品牌与标题">
        <span class="wb-sidebar-brand-logo" aria-hidden="true">XC</span>
        <div class="sidebar-brand-text wb-sidebar-brand-text">
          <h4>XCAGI 工作台</h4>
          <small>智能体协作与业务执行</small>
        </div>
      </div>
      <button
        type="button"
        class="wb-sidebar-toggle"
        :aria-label="isMobileViewport ? (wbSidebar.mobileOpen ? '关闭菜单' : '打开菜单') : (wbSidebar.sidebarCollapsed ? '展开侧边栏' : '折叠侧边栏')"
        @click="wbSidebar.toggleSidebar()"
      >
        <svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.4"><rect x="0.5" y="2" width="15" height="12" rx="1.5" fill="none"/><rect x="2" y="4" width="3.5" height="8" rx="0.5" fill="currentColor"/></svg>
      </button>
    </div>

    <nav class="sidebar-menu wb-sidebar-main-nav" aria-label="主导航">
      <SidebarCustomerLinks
        :route-name="String(route.name || '')"
        @navigate="wbSidebar.closeMobile()"
      />
    </nav>

    <div class="wb-sidebar-conv-head">
      <span>最近对话</span>
      <button type="button" class="wb-sidebar-new-chat" aria-label="新对话" @click="$emit('new-chat')">
        <svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"><line x1="8" y1="2" x2="8" y2="14"/><line x1="2" y1="8" x2="14" y2="8"/></svg>
        <span>新对话</span>
      </button>
    </div>

    <div class="wb-sidebar-conv-list">
      <div v-for="conv in wbSidebar.conversations" :key="conv.id" class="wb-sidebar-conv-item-wrap">
        <div class="wb-sidebar-conv-item" :class="{ 'wb-sidebar-conv-item--active': conv.id === wbSidebar.activeConversationId }" :style="{ transform: convSwipeOffset[conv.id] ? `translateX(-${convSwipeOffset[conv.id]}px)` : '' }" @click="$emit('pick-conversation', conv.id)" @touchstart.passive="$emit('conv-touchstart', $event, conv.id)" @touchmove.passive="$emit('conv-touchmove', $event, conv.id)" @touchend="$emit('conv-touchend', conv.id)" @mousedown.prevent="$emit('conv-mousedown', $event, conv.id)">
          <span class="wb-sidebar-conv-title" :title="conv.title || '新对话'">{{ conv.title || '新对话' }}</span>
          <span class="wb-sidebar-conv-time">{{ formatConvTime(conv.updatedAt) }}</span>
        </div>
        <button type="button" class="wb-sidebar-conv-delete" :style="{ opacity: convSwipeOffset[conv.id] ? 1 : 0, pointerEvents: convSwipeOffset[conv.id] ? 'auto' : 'none' }" @click.stop="$emit('remove-conversation', conv.id)" aria-label="删除对话">
          <svg width="14" height="14" viewBox="0 0 14 14" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round"><path d="M2 4h10M5 4V2.5a.5.5 0 01.5-.5h3a.5.5 0 01.5.5V4M3.5 4v7.5a1 1 0 001 1h5a1 1 0 001-1V4"/></svg>
        </button>
      </div>
    </div>

    <div class="wb-sidebar-divider"></div>

    <div class="wb-sidebar-bottom">
      <SidebarUserMenu
        :username="username || ''"
        :balance="balance"
        :level-profile="levelProfile"
        @settings="$emit('settings')"
        @logout="$emit('logout')"
      />
    </div>
  </aside>
</template>

<style scoped>
.wb-sidebar-brand-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 12px 10px 8px;
}
.wb-sidebar-brand-row .sidebar-brand {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}
.wb-sidebar-brand-logo {
  width: 32px;
  height: 32px;
  flex: 0 0 32px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border-radius: 8px;
  background: var(--xc-token-colors-brand-primary, #5b5de5);
  color: #fff;
  font-weight: 800;
  font-size: 14px;
  letter-spacing: -0.5px;
}
.wb-sidebar-brand-text {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}
.wb-sidebar-brand-text h4 {
  margin: 0;
  font-size: 13px;
  font-weight: 600;
  color: inherit;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.wb-sidebar-brand-text small {
  font-size: 11px;
  opacity: 0.65;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.wb-sidebar-main-nav {
  padding: 4px 8px;
}
.wb-sidebar-conv-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 10px 12px 4px;
  font-size: 11px;
  color: rgba(240, 240, 245, 0.55);
}
html[data-workbench-theme='light'] .wb-sidebar-conv-head {
  color: #86868b;
}
.wb-sidebar-conv-head .wb-sidebar-new-chat {
  padding: 2px 6px;
  min-height: 0;
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: 11px;
  line-height: 1.4;
}
</style>
