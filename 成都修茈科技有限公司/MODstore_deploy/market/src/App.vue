<template>
  <div
    class="app-shell"
    :class="{
      'app-shell--wb-home': isWorkbenchHome,
      'app-shell--viewport-locked': showAuthenticatedShell,
      'app-shell--android-embedded': isAndroidEmbeddedShell,
      'app-shell--drawer-open': showAuthenticatedShell && isMobileViewport && wbSidebar.mobileOpen,
    }"
  >
    <div v-if="showAuthenticatedShell" class="app-body" :style="{ '--wb-sidebar-w': wbSidebarWidthCss }">
      <AppMobileNav
        :is-android-embedded-shell="isAndroidEmbeddedShell"
        @toggle-mobile="wbSidebar.toggleMobileDrawer()"
      />
      <AppSidebar
        :is-android-embedded-shell="isAndroidEmbeddedShell"
        :is-mobile-viewport="isMobileViewport"
        :conv-swipe-offset="convSwipeOffset"
        @new-chat="handleNewChat"
        @pick-conversation="handlePickConversation"
        @conv-touchstart="onConvTouchStart"
        @conv-touchmove="onConvTouchMove"
        @conv-touchend="onConvTouchEnd"
        @conv-mousedown="onConvMouseDown"
        @remove-conversation="void confirmRemoveConversation($event)"
        @mode-click="handleModeClick"
        @settings="handleSidebarSettings"
        @logout="() => void doLogout()"
      />
      <main
        class="main-content main-content--with-sidebar"
        :class="{
          'main-content--home': isHome,
          'main-content--employee-full': isEmployeeWorkbench,
          'main-content--wb-home': isWorkbenchHome,
          'main-content--account': isAccountPage,
          'main-content--download': isDownloadPage,
        }"
      >
        <div class="main-content-router">
          <router-view v-slot="{ Component }">
            <keep-alive :max="6">
              <component v-if="Component" :is="Component" :key="topLevelRouterCacheKey" />
            </keep-alive>
          </router-view>
        </div>
      </main>
    </div>
    <main
      v-if="!showAuthenticatedShell"
      class="main-content"
      :class="{
        'main-content--home': isHome,
        'main-content--employee-full': isEmployeeWorkbench,
        'main-content--wb-home': isWorkbenchHome,
        'main-content--account': isAccountPage,
        'main-content--download': isDownloadPage,
      }"
    >
      <div class="main-content-router">
        <router-view v-slot="{ Component }">
          <!-- keep-alive：从 AI 客服、脚本工作流沙箱等返回时保留工作台内存态（「做」规划、一档聊天等），避免整页重新挂载丢进度 -->
          <!-- max 从 24 降为 6：限制同时持有响应式订阅的实例数，减少内存与后台 watcher 开销 -->
          <keep-alive :max="6">
            <component v-if="Component" :is="Component" :key="topLevelRouterCacheKey" />
          </keep-alive>
        </router-view>
      </div>
    </main>
    <Teleport to="body">
      <CorpButlerRoot v-if="shouldShowGuestCorpButler" />
      <FloatingAgentRoot
        v-if="shouldShowButler"
        :male-avatar="shouldUseMaleButlerAvatar"
        :public-reception-label="isPublicButlerRoute"
        :activity-owner="xiaocActivityOwner"
        :activity-ticket="xiaocActivityTicket"
      />
    </Teleport>
    <AppToastHost />
    <AppConfirmDialog />
  </div>
</template>

<script setup lang="ts">
// 拆分后本文件为根组装入口（façade）：逻辑在 ./app-shell/，模板子组件在 ./app-shell/，样式在 ./app-shell/app.css。
// 根结构与初始化时序与拆分前保持一致；defineExpose 面不变（仅 isAiTestRoute）。
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue'
import { storeToRefs } from 'pinia'
import { useRoute, useRouter } from 'vue-router'
import { isAuthFormRoute } from './authPaths'
import { useAuthStore } from './stores/auth'
import { getAccessToken } from './infrastructure/storage/tokenStore'
import { useNotificationStore } from './stores/notifications'
import { connectRealtime, disconnectRealtime } from './realtimeClient'
import FloatingAgentRoot from './components/floating-agent/FloatingAgentRoot.vue'
import CorpButlerRoot from './corp-butler/CorpButlerRoot.vue'
import { useWorkbenchSidebarStore } from './stores/workbenchSidebar'
import { resolveTopLevelRouterCacheKey } from './router/topLevelCacheKey'
import { installVisualViewportInset } from './composables/useVisualViewportInset'
import AppToastHost from './components/AppToastHost.vue'
import AppConfirmDialog from './components/AppConfirmDialog.vue'
import AppMobileNav from './app-shell/AppMobileNav.vue'
import AppSidebar from './app-shell/AppSidebar.vue'
import * as appShellTypes from './app-shell/appShellTypes'
import { useAppGlobalState } from './app-shell/useAppGlobalState'
import { useConversationSwipe } from './app-shell/useConversationSwipe'
import { useShellActions } from './app-shell/useShellActions'

const router = useRouter()
const route = useRoute()

const topLevelRouterCacheKey = computed(() =>
  resolveTopLevelRouterCacheKey({
    path: route.path,
    name: route.name,
    fullPath: route.fullPath,
  }),
)

const isAccountPage = computed(() => route.name === 'account')
const isPublicLayoutRoute = computed(() => route.meta.layout === 'public')
const isDownloadPage = computed(() => false)
const isWorkbenchHome = computed(() => {
  const n = String(route.name || '')
  const p = route.path
  return p === '/' || p === '/workbench/home' || n === 'home' || n === 'workbench-home'
})

/** Android App 内嵌单 Mod 运行时：隐藏整站侧栏与悬浮管家 */
const isAndroidEmbeddedShell = computed(() => {
  if (typeof window === 'undefined') return false
  const w = window as Window & { __XCAGI_CLIENT__?: string }
  const androidClient =
    w.__XCAGI_CLIENT__ === 'android' ||
    document.documentElement.classList.contains('xcagi-client-android')
  if (!androidClient) return false
  const embedded =
    new URLSearchParams(window.location.search).get('embedded') === 'android' ||
    document.documentElement.classList.contains('xcagi-embedded-android')
  return embedded && route.path.startsWith('/workbench/mod/')
})
const isAiTestRoute = computed(() => {
  const n = String(route.name || '')
  return n === 'ai-test-sandbox' || n === 'ai-test-exam' || route.path.startsWith('/ai-test')
})
const authStore = useAuthStore()
const notificationStore = useNotificationStore()
const wbSidebar = useWorkbenchSidebarStore()
const isMobileViewport = ref(false)
function syncMobileViewport() {
  isMobileViewport.value =
    typeof window !== 'undefined' && window.matchMedia('(max-width: 768px)').matches
}
const wbSidebarWidthCss = computed(() => {
  if (isAndroidEmbeddedShell.value) return '0px'
  if (isMobileViewport.value) return '0px'
  return wbSidebar.sidebarCollapsed ? '56px' : '240px'
})
const { isLoggedIn, isAdmin, user: authUser } = storeToRefs(authStore)
/** 有 JWT 即渲染带侧栏壳层；公开落地页（layout: public）始终全宽展示，避免与 HomeView 顶栏/移动端 Tab 叠层 */
const showAuthenticatedShell = computed(() => {
  void authUser.value
  if (isPublicLayoutRoute.value) return false
  return Boolean(getAccessToken())
})

const { isHome, isEmployeeWorkbench, checkHome, refreshGlobalState, _scheduleGlobalRefresh } = useAppGlobalState()

const isButlerRoute = computed(() =>
  route.name != null && route.name !== 'not-found' && route.name !== 'ai-store' && !isAuthFormRoute(route) && !isAndroidEmbeddedShell.value,
)
const shouldShowButler = computed(() => isButlerRoute.value && isLoggedIn.value && !(isMobileViewport.value && isWorkbenchHome.value))
/** 公开浏览与购买页统一展示官网接待名称，登录态仅决定使用哪个既有引擎。 */
const isPublicButlerRoute = computed(() =>
  isButlerRoute.value && !route.matched.some(record => record.meta.auth || record.meta.admin),
)
const shouldShowGuestCorpButler = computed(() => isPublicButlerRoute.value && !isLoggedIn.value)
/** 管理员账号统一男版小 C；普通用户统一女版（含桌面客户端）。 */
const shouldUseMaleButlerAvatar = computed(() => isAdmin.value)
const xiaocActivityOwner = computed(() =>
  isAdmin.value && route.meta.admin ? authUser.value?.id : undefined,
)
const xiaocActivityTicket = computed(() => {
  if (xiaocActivityOwner.value === undefined || route.name !== 'admin-customer-service') return
  const raw = route.query.xiaocDelivery
  if (typeof raw !== 'string' || !/^[1-9][0-9]*$/.test(raw)) return
  const ticketId = Number(raw)
  return Number.isSafeInteger(ticketId) ? ticketId : undefined
})
const {
  convSwipeOffset, convJustSwiped,
  onConvTouchStart, onConvTouchMove, onConvTouchEnd, onConvMouseDown, onConvMouseMove, onConvMouseUp,
} = useConversationSwipe()

const {
  handleSidebarSettings, handleNewChat, handlePickConversation,
  emitWorkbenchModeSwitch, handleModeClick, confirmRemoveConversation, doLogout,
} = useShellActions({
  router, wbSidebar, isWorkbenchHome, convSwipeOffset, convJustSwiped,
})

// 顶层 const 保持 wrapper.vm 对拆分前绑定的可访问面一致。
const formatConvTime = appShellTypes.formatConvTime

watch(
  () => wbSidebar.mobileOpen,
  (open, wasOpen) => {
    if (!isMobileViewport.value) return
    if (!open && wasOpen) {
      nextTick(() => {
        const sidebar = document.getElementById('wb-sidebar')
        const active = document.activeElement
        if (sidebar && active && sidebar.contains(active)) {
          document.querySelector<HTMLElement>('.wb-mobile-hamburger')?.focus()
        }
      })
      return
    }
    if (!open) return
    nextTick(() => {
      const btn = document.querySelector<HTMLElement>('#wb-sidebar .wb-sidebar-new-chat')
      btn?.focus()
    })
  },
)

onMounted(() => {
  syncMobileViewport()
  window.addEventListener('resize', syncMobileViewport)
  cleanupVisualViewportInset = installVisualViewportInset()
  checkHome()
  wbSidebar.initConversations()
  void refreshGlobalState()
})

let cleanupVisualViewportInset: (() => void) | null = null

onUnmounted(() => {
  window.removeEventListener('resize', syncMobileViewport)
  cleanupVisualViewportInset?.()
  cleanupVisualViewportInset = null
})

router.afterEach(() => {
  checkHome()
  _scheduleGlobalRefresh()
})

watch(
  isLoggedIn,
  (v) => {
    if (v) {
      connectRealtime(() => void notificationStore.refreshUnread())
    } else {
      disconnectRealtime(true)
    }
  },
  { immediate: true },
)

/** 聊天首页依赖左侧会话栏；从「统一工作台」等页返回时恢复展开（桌面端） */
watch(
  isWorkbenchHome,
  (onHome) => {
    if (!onHome || isMobileViewport.value) return
    wbSidebar.sidebarCollapsed = false
  },
  { immediate: true },
)

onMounted(() => {
  window.addEventListener('mousemove', onConvMouseMove)
  window.addEventListener('mouseup', onConvMouseUp)
})

onUnmounted(() => {
  window.removeEventListener('mousemove', onConvMouseMove)
  window.removeEventListener('mouseup', onConvMouseUp)
})

defineExpose({ isAiTestRoute })
</script>

<style src="./app-shell/app.css"></style>
