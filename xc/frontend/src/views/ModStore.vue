<template>
  <MarketChatSurface
    v-if="viewMode === 'chat'"
    :market-type="marketType"
    :items="filteredMods"
    :loading="loading"
    :featured-packs="featuredPacks"
    :avatar-for="avatarFor"
    :mod-icon-class="modIconClass"
    :collection-label="collectionLabel"
    @select-type="switchMarketType"
    @switch-browse="openBrowseFromChat"
    @open-pack="openPackFromChat"
    @card-open="viewDetails"
    @primary-action="onMobileUse"
    @make-employee="openMakerFromChat"
  >
    <template #top-left>
      <button type="button" class="mc-ghost-btn" @click="goBackFromStore">
        <i class="fa fa-arrow-left" aria-hidden="true"></i>
        <span>返回 AI 生态</span>
      </button>
    </template>
    <template #top-right>
      <a :href="modstoreWebUrl" target="_blank" rel="noopener noreferrer" class="mc-ghost-btn">打开工作台</a>
      <a :href="marketBaseUrl" target="_blank" rel="noopener noreferrer" class="mc-ghost-btn">修茈市场首页</a>
    </template>
    <template #card-actions="{ item }">
      <button
        v-if="!item.is_installed"
        type="button"
        class="mc-card-btn mc-card-btn--primary"
        :disabled="item.installationInProgress"
        @click="installMod(item)"
      >
        {{ item.installationInProgress ? '安装中…' : '安装' }}
      </button>
      <button
        v-else
        type="button"
        class="mc-card-btn"
        :disabled="item.uninstallationInProgress"
        @click="uninstallMod(item)"
      >
        {{ item.uninstallationInProgress ? '卸载中…' : '卸载' }}
      </button>
      <button type="button" class="mc-card-btn" @click="viewDetails(item)">详情</button>
    </template>
  </MarketChatSurface>
  <MarketStoreSurface
    v-else
    :market-type="marketType" :current-tab="currentTab" :items="filteredMods"
    v-model:search-query="searchQuery" :sort-by="sortBy"
    :employee-nav-tabs="employeeNavTabs" :featured-packs="featuredPacks"
    :main-list-title="mainListTitle" :loading="loading" :refreshing="refreshing"
    :from-cache="fromCache" :load-error="loadError" :syncing-remote="isMarketCollectionTab(currentTab)"
    :compact="isMobileViewport" :mod-icon-class="modIconClass"
    :is-employee-pack-item="isEmployeePackItem" :collection-label="collectionLabel" :avatar-for="avatarFor"
    @select-type="switchMarketType" @select-tab="switchTab" @search="searchMods"
    @quick-search="applyQuickSearch" @update:sort-by="sortBy = $event; applyFilters()"
  >
    <template #back>
        <button type="button" class="store-back" @click="goBackFromStore">
          <i class="fa fa-arrow-left" aria-hidden="true"></i>
          <span>返回 AI 生态</span>
        </button>
        <button type="button" class="store-back" @click="viewMode = 'chat'">
          <i class="fa fa-comments" aria-hidden="true"></i>
          <span>智能对话</span>
        </button>
    </template>
    <template #stats><span><strong>{{ installedCount }}</strong> 已安装</span></template>
    <template #banner>
    <div v-if="marketType === 'employee' && onboardingBanner" class="onboarding-banner">
      <p>
        请先安装宿主基础员工包。
        <span v-if="missingModHint" class="mono">缺少：{{ missingModHint }}</span>
      </p>
      <button type="button" class="btn btn-primary" :disabled="bootstrapBusy" @click="runOneClickInstallAndOnboard">
        <i class="fa fa-download" :class="{ 'fa-spin': bootstrapBusy }"></i>
        安装宿主基础员工包
      </button>
      <button v-if="route.query.onboarding === '1'" type="button" class="btn btn-ghost" @click="finishOnboardingFromStore">
        完成引导，进入对话
      </button>
    </div>
    </template>
    <template #toolbar>
    <div class="store-toolbar">
      <button
        v-if="marketType === 'employee'"
        type="button"
        class="btn btn-primary btn-sm store-toolbar__cta"
        data-tour="store-one-click-install"
        :disabled="bootstrapBusy"
        @click="runOneClickInstallAndOnboard"
      >
        <i class="fa fa-bolt" :class="{ 'fa-spin': bootstrapBusy }" aria-hidden="true"></i>
        {{ oneClickCtaLabel }}
      </button>
      <span v-if="marketType === 'module'" class="store-toolbar__hint muted">安装业务模块，扩展工作台能力。</span>
      <span v-else-if="oneClickProgress" class="store-toolbar__hint muted">{{ oneClickProgress }}</span>
      <span v-else-if="currentTab !== 'all' && oneClickPendingCount > 0" class="store-toolbar__hint muted">
        将装齐「{{ mainListTitle }}」全部 {{ oneClickPendingCount }} 个员工并入驻
      </span>
      <span v-else-if="!deliverableOk" class="store-toolbar__hint muted"> 将先装齐宿主基础员工包，再安装当前分类员工 </span>
      <span class="store-toolbar__spacer" aria-hidden="true"></span>
      <a :href="modstoreWebUrl" target="_blank" rel="noopener noreferrer" class="btn btn-ghost btn-sm">
        <i class="fa fa-external-link"></i> 打开工作台
      </a>
      <a :href="marketBaseUrl" target="_blank" rel="noopener noreferrer" class="btn btn-ghost btn-sm">
        <i class="fa fa-store"></i> 修茈市场首页
      </a>
      <button type="button" class="btn btn-ghost btn-sm" :disabled="loading || refreshing" @click="loadMods(true)">
        <i class="fa fa-refresh" :class="{ 'fa-spin': loading }"></i> 刷新目录
      </button>
    </div>
    </template>
    <template #filter>
            <label class="store-filter-check">
              <input type="checkbox" v-model="filterInstalled" @change="applyFilters" />
              仅看已安装
            </label>
    </template>
    <template #compact-actions="{ item: mod }">
                <button type="button" class="btn btn-primary btn-sm" :disabled="mod.installationInProgress" @click="onMobileUse(mod)">
                  {{ mod.installationInProgress ? '处理中' : mod.is_installed ? '打开' : '安装' }}
                </button>
    </template>
    <template #card-actions="{ item: mod }">
                <div class="card-footer__actions">
                  <button
                    v-if="!mod.is_installed"
                    type="button"
                    class="btn btn-primary btn-sm"
                    :disabled="mod.installationInProgress"
                    @click="installMod(mod)"
                  >
                    <i class="fa fa-download"></i>
                    {{ mod.installationInProgress ? '安装中…' : '安装' }}
                  </button>
                  <button
                    v-else
                    type="button"
                    class="btn btn-secondary btn-sm"
                    :disabled="mod.uninstallationInProgress"
                    @click="uninstallMod(mod)"
                  >
                    <i class="fa fa-trash"></i>
                    {{ mod.uninstallationInProgress ? '卸载中…' : '卸载' }}
                  </button>
                  <button type="button" class="btn btn-ghost btn-sm" @click="viewDetails(mod)">详情</button>
                  <button
                    v-if="hasUpdate(mod)"
                    type="button"
                    class="btn btn-warning btn-sm"
                    :disabled="mod.updateInProgress"
                    @click="updateMod(mod)"
                  >
                    {{ mod.updateInProgress ? '更新中…' : '更新' }}
                  </button>
                </div>
    </template>
    <template #after>
    <Modal v-if="selectedMod" :model-value="true" :title="selectedMod.name" @close="selectedMod = null">
      <ModDetails :mod="selectedMod" @install="installMod" @uninstall="uninstallMod" @rolled-back="loadMods(true)" />
    </Modal>
    </template>
  </MarketStoreSurface>
</template>

<script>
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import MarketStoreSurface from './mod-store/MarketStoreSurface.vue'
import MarketChatSurface from './mod-store/MarketChatSurface.vue'
import { useRoute, useRouter } from 'vue-router'
import { useModsStore } from '@/stores/mods'
import { MOD_STORE_MARKET_TYPES, MARKET_HOT_KEYWORDS, MARKET_FEATURED_PACKS, MARKET_DEFAULT_EMPLOYEE_TAB } from '@/constants/modStoreNavigation'
import Modal from '@/components/Modal.vue'
import ModDetails from './ModDetails.vue'
import { useTutorialCatalog } from '@/composables/useTutorialCatalog'
import {
  HOST_FOUNDATION_EMPLOYEE_PACK_ID,
  catalogStoreCollection,
} from '@/constants/genericModPack'
import { useModStoreState } from './mod-store/useModStoreState'
import { useModStoreMeta } from './mod-store/useModStoreMeta'
import { useModStoreCatalog } from './mod-store/useModStoreCatalog'
import { useModStoreActions } from './mod-store/useModStoreActions'
import { useModStoreOnboarding } from './mod-store/useModStoreOnboarding'
import { employeeAvatarUrl } from '@/utils/employeeAvatar'

export default {
  name: 'ModStore',
  components: {
    Modal,
    ModDetails,
    MarketStoreSurface,
    MarketChatSurface,
  },
  setup() {
    const route = useRoute()
    const router = useRouter()
    const modsStore = useModsStore()
    const { buildContext: tutorialBuildContext } = useTutorialCatalog()

    const modstoreWebUrl = String(import.meta.env.VITE_MODSTORE_WEB_URL || 'https://xiu-ci.com/market/workbench/unified').replace(/\/$/, '')
    const marketBaseUrl = String(import.meta.env.VITE_MARKET_BASE || 'https://xiu-ci.com/market').replace(/\/$/, '')
    const viewMode = ref('browse')

    // 逻辑按领域拆分到 mod-store/ 下的 composables，此处仅组装（对外 vm 表面与拆分前一致）
    const state = useModStoreState()
    const meta = useModStoreMeta(state, { marketBaseUrl })
    const catalog = useModStoreCatalog(state)
    const actions = useModStoreActions(state, { modsStore, catalog, meta })
    const onboarding = useModStoreOnboarding(state, { route, router, tutorialBuildContext, catalog, actions })

    const {
      allMods,
      filteredMods,
      catalogSnapshot,
      searchQuery,
      filterInstalled,
      sortBy,
      marketType,
      currentTab,
      loading,
      refreshing,
      fromCache,
      loadError,
      selectedMod,
      deliverableOk,
      bootstrapBusy,
      oneClickProgress,
      isMobileViewport,
      missingModHint,
      setupMobileViewport,
      disposeMobileViewport,
    } = state

    const {
      modIconClass,
      collectionLabel,
      enterpriseLayerLabel,
      enterpriseLayerTagStyle,
      enterpriseModLabel,
      isEmployeePackItem,
      marketItemKindLabel,
      marketModUrl,
      resolveEnterpriseStack,
    } = meta

    const {
      storeNavTabs,
      isMarketCollectionTab,
      mainListTitle,
      warmCatalogSnapshot,
      loadMods,
      searchMods,
      applyFilters,
    } = catalog

    const marketTypes = [...MOD_STORE_MARKET_TYPES]
    const employeeNavTabs = storeNavTabs.filter((tab) => tab.id !== 'industry_mod')
    const employeeTabs = new Set(employeeNavTabs.map((tab) => tab.id))
    let lastEmployeeTab = MARKET_DEFAULT_EMPLOYEE_TAB
    const selectionFromRoute = () => {
      const tab = typeof route.query.tab === 'string' ? route.query.tab.trim() : ''
      const type = route.query.type === 'module' || (route.query.type !== 'employee' && tab === 'industry_mod') ? 'module' : 'employee'
      return { type, tab: type === 'module' ? (tab === 'installed' ? tab : 'industry_mod') : employeeTabs.has(tab) ? tab : MARKET_DEFAULT_EMPLOYEE_TAB }
    }
    const selectCatalog = (type, tab) => {
      marketType.value = type
      if (type === 'employee') lastEmployeeTab = tab
      selectedMod.value = null
      return catalog.switchTab(tab)
    }
    const switchTab = (tab) => {
      const type = tab === 'industry_mod' ? 'module' : 'employee'
      void router.replace({ query: { ...route.query, type, tab } })
      return selectCatalog(type, tab)
    }
    const switchMarketType = (type) => switchTab(type === 'module' ? 'industry_mod' : lastEmployeeTab)
    watch(() => [route.query.type, route.query.tab], () => {
      const selection = selectionFromRoute()
      if (selection.type !== marketType.value || selection.tab !== currentTab.value) {
        void selectCatalog(selection.type, selection.tab)
      }
    })

    const {
      installMod,
      uninstallMod,
      updateMod,
      hasUpdate,
      viewDetails,
      onMobileUse,
    } = actions

    const {
      onboardingBanner,
      refreshDeliverable,
      finishOnboardingFromStore,
      goBackFromStore,
      runOneClickInstallAndOnboard,
      oneClickPendingCount,
      oneClickCtaLabel,
    } = onboarding

    const installedCount = computed(() => filteredMods.value.filter((mod) => mod.is_installed).length)

    const hotKeywords = MARKET_HOT_KEYWORDS
    const featuredPacks = computed(() => {
      const source = catalogSnapshot.value.length ? catalogSnapshot.value : allMods.value
      return MARKET_FEATURED_PACKS.map((pack) => {
        const members = source.filter((mod) => isEmployeePackItem(mod) && catalogStoreCollection(mod) === pack.collection)
        return {
          ...pack,
          // 办公包不在市场全量目录里，按包定义给出成员数；其余按目录统计。
          total: pack.expected || members.length,
          installed: members.filter((mod) => mod.is_installed).length,
        }
      })
    })

    function applyQuickSearch(keyword) {
      searchQuery.value = keyword
      void searchMods()
    }

    function avatarFor(mod) {
      return employeeAvatarUrl(String(mod.pkg_id || mod.id || mod.name || ''))
    }

    function hideAvatar(event) {
      const target = event.target
      if (target instanceof HTMLImageElement) target.style.display = 'none'
    }

    function openBrowseFromChat(query = '') {
      viewMode.value = 'browse'
      const next = typeof query === 'string' ? query.trim() : ''
      if (next) {
        searchQuery.value = next
        void searchMods()
      }
    }

    function openPackFromChat(tab) {
      viewMode.value = 'browse'
      if (typeof tab === 'string' && tab.trim()) {
        void switchTab(tab)
      }
    }

    function openMakerFromChat(brief = '') {
      const params = new URLSearchParams({ focus: 'employee' })
      const trimmed = typeof brief === 'string' ? brief.trim() : ''
      if (trimmed) params.set('brief', trimmed.slice(0, 500))
      const sep = modstoreWebUrl.includes('?') ? '&' : '?'
      const url = `${modstoreWebUrl}${sep}${params.toString()}`
      if (typeof window !== 'undefined' && typeof window.open === 'function') {
        window.open(url, '_blank', 'noopener,noreferrer')
      }
    }

    onMounted(() => {
      const selection = selectionFromRoute()
      marketType.value = selection.type
      currentTab.value = selection.tab
      if (selection.type === 'employee') lastEmployeeTab = selection.tab
      filterInstalled.value = currentTab.value === 'installed'
      if (marketType.value === 'employee') void warmCatalogSnapshot()
      void loadMods(false)
      void refreshDeliverable()
      void resolveEnterpriseStack()
      setupMobileViewport()
    })

    onBeforeUnmount(() => {
      disposeMobileViewport()
    })

    return {
      route,
      modstoreWebUrl,
      marketBaseUrl,
      viewMode,
      marketType,
      marketTypes,
      switchMarketType,
      openBrowseFromChat,
      openPackFromChat,
      openMakerFromChat,
      onboardingBanner,
      missingModHint,
      deliverableOk,
      bootstrapBusy,
      oneClickProgress,
      oneClickPendingCount,
      oneClickCtaLabel,
      runOneClickInstallAndOnboard,
      finishOnboardingFromStore,
      goBackFromStore,
      allMods,
      filteredMods,
      installedCount,
      hotKeywords,
      featuredPacks,
      applyQuickSearch,
      avatarFor,
      hideAvatar,
      searchQuery,
      filterInstalled,
      sortBy,
      currentTab,
      loading,
      refreshing,
      fromCache,
      loadError,
      isMarketCollectionTab,
      selectedMod,
      loadMods,
      searchMods,
      applyFilters,
      switchTab,
      installMod,
      uninstallMod,
      updateMod,
      hasUpdate,
      viewDetails,
      onMobileUse,
      isMobileViewport,
      marketModUrl,
      collectionLabel,
      enterpriseLayerLabel,
      enterpriseLayerTagStyle,
      enterpriseModLabel,
      isEmployeePackItem,
      marketItemKindLabel,
      HOST_FOUNDATION_EMPLOYEE_PACK_ID,
      storeNavTabs,
      employeeNavTabs,
      mainListTitle,
      modIconClass,
    }
  },
}
</script>

