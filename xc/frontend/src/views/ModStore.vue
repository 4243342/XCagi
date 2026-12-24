<template>
  <MarketStoreSurface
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
          <span>{{ mt('返回 AI 生态', 'Back to Ecosystem') }}</span>
        </button>
    </template>
    <template #stats><span><strong>{{ installedCount }}</strong> {{ mt('已安装', 'Installed') }}</span></template>
    <template #banner>
    <div v-if="marketType === 'employee' && onboardingBanner" class="onboarding-banner">
      <p>
        {{ mt('请先安装宿主基础员工包。', 'Install the host foundation employee pack first.') }}
        <span v-if="missingModHint" class="mono">{{ mt('缺少：', 'Missing: ') }}{{ missingModHint }}</span>
      </p>
      <button type="button" class="btn btn-primary" :disabled="bootstrapBusy" @click="runOneClickInstallAndOnboard">
        <i class="fa fa-download" :class="{ 'fa-spin': bootstrapBusy }"></i>
        {{ mt('安装宿主基础员工包', 'Install Host Foundation Pack') }}
      </button>
      <button v-if="route.query.onboarding === '1'" type="button" class="btn btn-ghost" @click="finishOnboardingFromStore">
        {{ mt('完成引导，进入对话', 'Finish Onboarding & Open Chat') }}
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
      <span v-if="marketType === 'module'" class="store-toolbar__hint muted">{{ mt('安装业务模块，扩展工作台能力。', 'Install business modules to extend workspace capabilities.') }}</span>
      <span v-else-if="oneClickProgress" class="store-toolbar__hint muted">{{ oneClickProgress }}</span>
      <span v-else-if="currentTab !== 'all' && oneClickPendingCount > 0" class="store-toolbar__hint muted">
        {{ isEnLocale ? `Install & onboard all ${oneClickPendingCount} employees in "${mainListTitle}"` : `将装齐「${mainListTitle}」全部 ${oneClickPendingCount} 个员工并入驻` }}
      </span>
      <span v-else-if="!deliverableOk" class="store-toolbar__hint muted"> {{ mt('将先装齐宿主基础员工包，再安装当前分类员工', 'Installs host foundation pack first, then selected category employees') }} </span>
      <span class="store-toolbar__spacer" aria-hidden="true"></span>
      <a :href="modstoreWebUrl" target="_blank" rel="noopener noreferrer" class="btn btn-ghost btn-sm">
        <i class="fa fa-external-link"></i> {{ mt('打开工作台', 'Open Workbench') }}
      </a>
      <a :href="marketBaseUrl" target="_blank" rel="noopener noreferrer" class="btn btn-ghost btn-sm">
        <i class="fa fa-store"></i> {{ mt('修茈市场首页', 'Marketplace Home') }}
      </a>
      <button type="button" class="btn btn-ghost btn-sm" :disabled="loading || refreshing" @click="loadMods(true)">
        <i class="fa fa-refresh" :class="{ 'fa-spin': loading }"></i> {{ mt('刷新目录', 'Refresh') }}
      </button>
    </div>
    </template>
    <template #filter>
            <label class="store-filter-check">
              <input type="checkbox" v-model="filterInstalled" @change="applyFilters" />
              {{ mt('仅看已安装', 'Installed only') }}
            </label>
    </template>
    <template #compact-actions="{ item: mod }">
                <button type="button" class="btn btn-primary btn-sm" :disabled="mod.installationInProgress" @click="onMobileUse(mod)">
                  {{ mod.installationInProgress ? mt('处理中', 'Working') : mod.is_installed ? mt('打开', 'Open') : mt('安装', 'Install') }}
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
                    {{ mod.installationInProgress ? mt('安装中…', 'Installing…') : mt('安装', 'Install') }}
                  </button>
                  <button
                    v-else
                    type="button"
                    class="btn btn-secondary btn-sm"
                    :disabled="mod.uninstallationInProgress"
                    @click="uninstallMod(mod)"
                  >
                    <i class="fa fa-trash"></i>
                    {{ mod.uninstallationInProgress ? mt('卸载中…', 'Removing…') : mt('卸载', 'Uninstall') }}
                  </button>
                  <button type="button" class="btn btn-ghost btn-sm" @click="viewDetails(mod)">{{ mt('详情', 'Details') }}</button>
                  <button
                    v-if="hasUpdate(mod)"
                    type="button"
                    class="btn btn-warning btn-sm"
                    :disabled="mod.updateInProgress"
                    @click="updateMod(mod)"
                  >
                    {{ mod.updateInProgress ? mt('更新中…', 'Updating…') : mt('更新', 'Update') }}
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
import { computed, onBeforeUnmount, onMounted, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import MarketStoreSurface from './mod-store/MarketStoreSurface.vue'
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
  },
  setup() {
    const { locale } = useI18n()
    const isEnLocale = computed(() => locale.value === 'en-US')
    const mt = (zh, en) => (isEnLocale.value ? en : zh)
    const route = useRoute()
    const router = useRouter()
    const modsStore = useModsStore()
    const { buildContext: tutorialBuildContext } = useTutorialCatalog()

    const modstoreWebUrl = String(import.meta.env.VITE_MODSTORE_WEB_URL || 'https://xiu-ci.com/market/workbench/unified').replace(/\/$/, '')
    const marketBaseUrl = String(import.meta.env.VITE_MARKET_BASE || 'https://xiu-ci.com/market').replace(/\/$/, '')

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
      marketType,
      marketTypes,
      switchMarketType,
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
      isEnLocale,
      mt,
    }
  },
}
</script>

