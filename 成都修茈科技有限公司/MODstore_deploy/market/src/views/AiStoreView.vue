<template>
  <MarketChatSurface
    :market-type="marketType"
    :items="sortedItems"
    :loading="loading"
    :load-error="err"
    :initial-query="appliedQ"
    :featured-packs="featuredPacks"
    :avatar-for="avatarFor"
    :mod-icon-class="modIconClass"
    :collection-label="collectionLabel"
    :resolve-pack-items="resolvePackItems"
    :ask-assistant="askMarketAssistant"
    @select-type="setMarketType"
    @card-open="openCatalogDetail"
    @primary-action="handlePrimaryAction"
    @make-employee="goMakeEmployee"
  >
    <template #top-left>
      <a href="/index.html" class="mc-link">
        <i class="fa fa-arrow-left" aria-hidden="true"></i>
        <span>返回官网</span>
      </a>
    </template>
    <template #top-right>
      <button type="button" class="mc-ghost-btn" :disabled="loading" @click="loadItems(true)">
        <i class="fa fa-refresh" :class="{ 'fa-spin': loading }" aria-hidden="true"></i>
        <span>刷新</span>
      </button>
      <router-link v-if="authStore.isLoggedIn" to="/workbench/employees" class="mc-ghost-btn">我的员工</router-link>
      <router-link v-if="authStore.isLoggedIn" to="/workbench/unified" class="mc-ghost-btn">工作台</router-link>
      <router-link v-else :to="loginRoute" class="mc-ghost-btn">登录</router-link>
      <router-link :to="makeEmployeeRoute" class="mc-primary-btn">制作员工</router-link>
    </template>
    <template #banner>
      <div v-if="authPrompt" class="mc-banner" role="status">
        <span><i class="fa fa-info-circle" aria-hidden="true"></i> {{ authPrompt }}</span>
        <div class="mc-banner__actions">
          <router-link :to="loginRoute" class="mc-primary-btn">前往登录</router-link>
          <button type="button" class="mc-ghost-btn" @click="clearAuthPrompt">知道了</button>
        </div>
      </div>
      <div v-if="attachModId" class="mc-banner" role="status">
        <span>为 Mod {{ attachModId }} 选择 AI 员工包。</span>
      </div>
    </template>
    <template #card-actions="{ item }">
      <button
        v-if="attachModId"
        type="button"
        class="mc-card-btn mc-card-btn--primary"
        :disabled="attachingId === item.id"
        @click="attachCardToMod(item)"
      >
        {{ attachingId === item.id ? '挂载中…' : '挂载' }}
      </button>
      <button
        v-else
        type="button"
        class="mc-card-btn mc-card-btn--primary"
        :disabled="downloadingId === item.id"
        @click="downloadCard(item)"
      >
        {{ downloadingId === item.id ? '处理中…' : '下载' }}
      </button>
      <button type="button" class="mc-card-btn" @click="openCatalogDetail(item)">详情</button>
      <button
        v-if="authStore.isAdmin"
        type="button"
        class="mc-card-btn"
        :disabled="delistingId === item.id"
        @click="delistItem(item)"
      >
        下架
      </button>
    </template>
    <template #after>
      <AdminDigestUnlockModal
        v-if="digestOpen"
        :open="digestOpen"
        :code="digestCode"
        :error="digestErr"
        :busy="digestBusy"
        :title="digestDialogTitle"
        :submit-label="digestDialogSubmitLabel"
        :hint="digestDialogHint"
        @update:code="digestCode = $event"
        @blur-code="onDigestInputBlur()"
        @submit="submitDigestVerify()"
        @cancel="closeDigestModal()"
      />
    </template>
  </MarketChatSurface>
</template>

<script setup lang="ts">
// Single-source conversational market UI shared with desktop ModStore.vue.
import { computed, ref } from 'vue'
import { MARKET_NAV_TABS, MARKET_FEATURED_PACKS, marketCollectionIcon, marketCollectionLabel, MOD_STORE_MARKET_TYPES, type MarketFeaturedPack } from '../../../../../xc/frontend/src/constants/modStoreNavigation'
import { classifyMarketItem, resolveMarketCollection } from '../../../../../xc/frontend/src/constants/marketCatalogClassification'
import { employeeAvatarUrl } from '../../../../../xc/frontend/src/utils/employeeAvatar'
import type { AiStoreItem, StoreNavId } from './ai-store/aiStoreTypes'
import AdminDigestUnlockModal from '../components/admin/AdminDigestUnlockModal.vue'
import { useAdminDigestUnlock } from '../composables/useAdminDigestUnlock'
import MarketChatSurface, {
  type MarketAssistantRequest,
} from '../../../../../xc/frontend/src/views/mod-store/MarketChatSurface.vue'
import { api } from '../api'
import { useAiStoreCatalog } from './ai-store/useAiStoreCatalog'
import { useAiStoreActions } from './ai-store/useAiStoreActions'
import { securityLabel, securityLevelClass } from './ai-store/aiStoreTypes'
import * as aiStoreTypes from './ai-store/aiStoreTypes'

// 顶层 const 保持 wrapper.vm 对拆分前绑定的可访问面一致。
const artifactLabel = aiStoreTypes.artifactLabel
const materialCategoryLabel = aiStoreTypes.materialCategoryLabel
const licenseScopeLabel = aiStoreTypes.licenseScopeLabel
const complianceStatusLabel = aiStoreTypes.complianceStatusLabel
const truncate = aiStoreTypes.truncate
const formatSocialCount = aiStoreTypes.formatSocialCount
const customerServiceLink = aiStoreTypes.customerServiceLink

const marketTypes = [...MOD_STORE_MARKET_TYPES]
const {
  marketType, setMarketType,
  loading, err, items, total, storeNav, storeNavTabsDisplay, showAdvancedFilters, bundleDownloading,
  attachModId, mainListTitle, advancedFilterCount, isPackCollectionNav, filters, searchQ, appliedQ,
  facetIndustries, facetArtifacts, facetMaterialCategories, facetLicenseScopes,
  displayGroups, activeTheme, facets, officeAuxNavBadge, refreshOfficeAuxNavBadge,
  route, router, loadFacets, loadItems,
  applyFilters, setStoreNav, setMaterialCategory, setArtifact, setIndustry, setLicenseScope, setSecurityLevel,
  resetFilters,
} = useAiStoreCatalog()

const {
  open: digestOpen,
  code: digestCode,
  err: digestErr,
  busy: digestBusy,
  dialogTitle: digestDialogTitle,
  dialogSubmitLabel: digestDialogSubmitLabel,
  dialogHint: digestDialogHint,
  onInputBlur: onDigestInputBlur,
  close: closeDigestModal,
  submitVerify: submitDigestVerify,
  ensureAdminDigestUnlocked,
} = useAdminDigestUnlock()

const {
  authStore,
  authPrompt,
  clearAuthPrompt,
  delistingId, downloadingId, attachingId, favBusyId, savedRevision,
  isItemSaved, toggleLike, downloadCard, attachCardToMod, toggleSaved, delistItem,
  downloadOfficeBundle, downloadWorkflowBundle, downloadHostFoundationPack,
} = useAiStoreActions({
  err, attachModId, router, bundleDownloading, loadItems, loadFacets, ensureAdminDigestUnlocked,
})

const loginRoute = computed(() => ({ name: 'login', query: { redirect: route.fullPath || '/ai-store' } }))
const makeEmployeeRoute = computed(() =>
  authStore.isLoggedIn
    ? { path: '/workbench/employee' }
    : { name: 'login', query: { redirect: '/workbench/employee' } },
)
const employeeRoleLabel = aiStoreTypes.employeeRoleLabel
const employeeNavTabs = MARKET_NAV_TABS.filter(tab => tab.id !== 'industry_mod' && tab.id !== 'installed')
const sortBy = ref('name')
const filterPurchased = ref(false)
const purchasedCount = computed(() => items.value.filter(item => item.purchased).length)
const sortedItems = computed(() => {
  const list = items.value.filter(item => !filterPurchased.value || item.purchased)
  if (sortBy.value === 'downloads') return list.sort((a,b) => (b.total_downloads || b.download_count || 0) - (a.total_downloads || a.download_count || 0))
  if (sortBy.value === 'rating') return list.sort((a,b) => (b.avg_rating || 0) - (a.avg_rating || 0))
  if (sortBy.value === 'created_at') return list.sort((a,b) => new Date(b.created_at || 0).getTime() - new Date(a.created_at || 0).getTime())
  return list.sort((a,b) => (a.name || '').localeCompare(b.name || ''))
})
const featuredPacks = computed(() => MARKET_FEATURED_PACKS.map(pack => ({
  ...pack,
  total: pack.expected || (storeNav.value === 'all' && !appliedQ.value && !advancedFilterCount.value ? items.value.filter(item => resolveMarketCollection(item) === pack.collection).length : undefined),
})))
function selectNav(id: string) {
  if (id === 'industry_mod' || employeeNavTabs.some(tab => tab.id === id)) setStoreNav(id as StoreNavId)
}
function resolvePackItems(pack: MarketFeaturedPack): AiStoreItem[] {
  return sortedItems.value.filter(item => resolveMarketCollection(item) === pack.collection)
}
function handlePrimaryAction(item: AiStoreItem) {
  if (attachModId.value) {
    void attachCardToMod(item)
    return
  }
  void downloadCard(item)
}
function goMakeEmployee(brief = '') {
  const clean = brief.trim()
  if (authStore.isLoggedIn) {
    void router.push(clean ? { path: '/workbench/employee', query: { brief: clean } } : { path: '/workbench/employee' })
    return
  }
  const target = clean
    ? `/workbench/employee?brief=${encodeURIComponent(clean)}`
    : '/workbench/employee'
  void router.push({ name: 'login', query: { redirect: target } })
}
async function askMarketAssistant(req: MarketAssistantRequest<AiStoreItem>): Promise<string> {
  const topLines = req.matches
    .slice(0, 6)
    .map((m) => `- ${m.name || m.pkg_id}：${String(m.description || '').slice(0, 60)}（${Number(m.price || 0) <= 0 ? '免费' : `¥${Number(m.price).toFixed(2)}`}）`)
    .join('\n')
  const pageContext = [
    `当前页面：AI 市场（共 ${sortedItems.value.length} 个公开${marketType.value === 'module' ? '模块' : '员工'}）`,
    topLines ? `已匹配项：\n${topLines}` : '当前词条未在目录中直接命中。',
  ].join('\n').slice(0, 3200)
  const messages = req.history.slice(-10).map((m) => ({ role: m.role, content: m.content }))
  const res = (await api.agentCorpChat(
    { messages, page_id: 'market', page_context: pageContext },
    req.onProgress,
    req.onDelta,
    req.signal,
  )) as Record<string, unknown> | null | undefined
  if (!res || typeof res !== 'object') return ''
  return String(res.reply || res.content || res.answer || res.text || res.message || '').trim()
}
function openCatalogDetail(item: AiStoreItem) {
  if (item?.id !== undefined && item?.id !== '') {
    void router.push({ name: 'catalog-detail', params: { id: item.id } })
  }
}
function quickSearch(query: string) { searchQ.value = query; applyFilters() }
function modIconClass(item: AiStoreItem) { return marketCollectionIcon(resolveMarketCollection(item)) }
function collectionLabel(item: AiStoreItem) { return marketCollectionLabel(resolveMarketCollection(item)) || item.industry || '' }
function isEmployeePackItem(item: AiStoreItem) { return classifyMarketItem(item) === 'employee' }
function avatarFor(item: AiStoreItem) { return employeeAvatarUrl(String(item.pkg_id || item.id || item.name || '')) }
defineExpose({ securityLabel, securityLevelClass })

</script>
<style src="../../../../../xc/frontend/src/styles/font-awesome.bundle.css"></style>
<style scoped>
@font-face { font-family: 'FontAwesome'; font-style: normal; font-weight: 400; font-display: swap; src: url('../../../../../xc/frontend/public/font-awesome/fonts/fontawesome-webfont.woff2') format('woff2'); }
</style>
