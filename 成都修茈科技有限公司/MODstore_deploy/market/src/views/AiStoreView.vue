<template>
  <MarketChatSurface
    v-if="viewMode === 'chat'"
    :market-type="marketType"
    :items="sortedItems"
    :loading="loading"
    :featured-packs="featuredPacks"
    :avatar-for="avatarFor"
    :mod-icon-class="modIconClass"
    :collection-label="collectionLabel"
    :ask-assistant="askMarketAssistant"
    @select-type="setMarketType"
    @switch-browse="openBrowse"
    @open-pack="openPackBrowse"
    @card-open="openCatalogDetail"
    @primary-action="downloadCard"
    @make-employee="goMakeEmployee"
  >
    <template #top-left>
      <a href="/index.html" class="mc-link">
        <i class="fa fa-arrow-left" aria-hidden="true"></i>
        <span>返回官网</span>
      </a>
    </template>
    <template #top-right>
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
    </template>
    <template #card-actions="{ item }">
      <button type="button" class="mc-card-btn mc-card-btn--primary" @click="downloadCard(item)">下载</button>
      <button type="button" class="mc-card-btn" @click="openCatalogDetail(item)">详情</button>
    </template>
  </MarketChatSurface>
  <MarketStoreSurface
    v-else
    class="market-catalog"
    :market-type="marketType" :current-tab="storeNav" :items="sortedItems"
    v-model:search-query="searchQ" v-model:sort-by="sortBy"
    :employee-nav-tabs="employeeNavTabs" :featured-packs="featuredPacks"
    :main-list-title="mainListTitle" :loading="loading" :load-error="err" :syncing-remote="storeNav !== 'host_foundation'"
    :card-clickable="true"
    :mod-icon-class="modIconClass" :is-employee-pack-item="isEmployeePackItem"
    :collection-label="collectionLabel" :avatar-for="avatarFor"
    @select-type="setMarketType" @select-tab="selectNav" @search="applyFilters" @quick-search="quickSearch"
    @card-open="openCatalogDetail"
  >
    <template #back>
      <a href="/index.html" class="store-back"><i class="fa fa-arrow-left" aria-hidden="true"></i><span>返回官网</span></a>
      <button type="button" class="store-back" @click="viewMode = 'chat'"><i class="fa fa-comments" aria-hidden="true"></i><span>智能对话</span></button>
    </template>
    <template #stats>
      <span v-if="authStore.isLoggedIn"><strong>{{ purchasedCount }}</strong> 当前已购</span>
    </template>
    <template #banner>
      <div v-if="authPrompt" class="store-auth-prompt" role="status">
        <span><i class="fa fa-info-circle" aria-hidden="true"></i> {{ authPrompt }}</span>
        <div class="store-auth-prompt__actions">
          <router-link :to="loginRoute" class="btn btn-primary btn-sm">前往登录</router-link>
          <button type="button" class="btn btn-ghost btn-sm" @click="clearAuthPrompt">知道了</button>
        </div>
      </div>
      <div v-if="attachModId" class="onboarding-banner" role="status"><p>为 Mod {{ attachModId }} 选择 AI 员工包。</p></div>
    </template>
    <template #toolbar>
      <div class="store-toolbar">
        <AiStoreFilters
          :store-nav="storeNav"
          :show-advanced-filters="showAdvancedFilters"
          :advanced-filter-count="advancedFilterCount"
          :is-pack-collection-nav="isPackCollectionNav"
          :filters="filters"
          :facet-industries="facetIndustries"
          :facet-artifacts="facetArtifacts"
          :facet-material-categories="facetMaterialCategories"
          :facet-license-scopes="facetLicenseScopes"
          :applied-q="appliedQ"
          :bundle-downloading="bundleDownloading"
          @toggle-advanced="showAdvancedFilters = !showAdvancedFilters"
          @set-material-category="setMaterialCategory"
          @set-artifact="setArtifact"
          @set-industry="setIndustry"
          @set-license-scope="setLicenseScope"
          @set-security-level="setSecurityLevel"
          @reset-filters="resetFilters"
          @download-office-bundle="downloadOfficeBundle"
          @download-host-foundation-pack="downloadHostFoundationPack"
          @download-workflow-bundle="downloadWorkflowBundle"
        />
        <span class="store-toolbar__spacer"></span>
        <router-link :to="makeEmployeeRoute" class="btn btn-primary btn-sm"><i class="fa fa-plus" aria-hidden="true"></i> 制作 AI 员工</router-link>
        <router-link v-if="authStore.isLoggedIn" to="/workbench/employees" class="btn btn-ghost btn-sm">我的员工</router-link>
        <router-link v-if="authStore.isLoggedIn" to="/workbench/unified" class="btn btn-ghost btn-sm"><i class="fa fa-external-link"></i> 打开工作台</router-link>
        <router-link v-else :to="loginRoute" class="btn btn-ghost btn-sm"><i class="fa fa-sign-in" aria-hidden="true"></i> 登录 / 注册</router-link>
        <button type="button" class="btn btn-ghost btn-sm" :disabled="loading" @click="loadItems(true)"><i class="fa fa-refresh" aria-hidden="true"></i> 刷新目录</button>
      </div>
    </template>
    <template v-if="marketType === 'module' && !appliedQ && !advancedFilterCount && !filterPurchased" #empty>
      当前公开目录暂无可展示模块。可刷新目录，或<a href="/solutions.html#online-consultation">咨询企业模块方案</a>。
    </template>
    <template #filter><label v-if="authStore.isLoggedIn" class="store-filter-check"><input type="checkbox" v-model="filterPurchased" /> 仅看已购</label></template>
    <template #status="{ item: mod }"><span v-if="mod.purchased" class="tag tag-owned">已购</span></template>
    <template #price="{ item: mod }"><span class="tag" :class="{ 'tag-free': mod.price <= 0 }">{{ mod.price <= 0 ? '免费' : '¥' + mod.price.toFixed(2) }}</span></template>
    <template #badges="{ item: mod }">
      <span v-if="employeeRoleLabel(mod.pkg_id)" class="tag">{{ employeeRoleLabel(mod.pkg_id) === 'read' ? '读取' : '生成' }}</span>
      <span v-if="mod.license_scope === 'enterprise' && mod.security_level === 'enterprise'" class="tag">企业级</span>
      <span v-if="mod.compliance_status && mod.compliance_status !== 'approved'" class="tag">{{ complianceStatusLabel(mod.compliance_status) }}</span>
    </template>
    <template #card-actions="{ item: mod }">
        <AiStoreCardActions
          :item="mod"
          :attach-mod-id="attachModId"
          :attaching-id="attachingId"
          :downloading-id="downloadingId"
          :fav-busy-id="favBusyId"
          :delisting-id="delistingId"
          :is-admin="authStore.isAdmin"
          :saved-revision="savedRevision"
          @attach="attachCardToMod"
          @download="downloadCard"
          @like="toggleLike"
          @save="toggleSaved"
          @delist="delistItem"
        />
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
  </MarketStoreSurface>
</template>

<script setup lang="ts">
// The desktop owns presentation; this route adapts the public catalog and existing commerce actions.
import { computed, ref } from 'vue'
import MarketStoreSurface from '../../../../../xc/frontend/src/views/mod-store/MarketStoreSurface.vue'
import { MARKET_NAV_TABS, MARKET_FEATURED_PACKS, marketCollectionIcon, marketCollectionLabel, MOD_STORE_MARKET_TYPES } from '../../../../../xc/frontend/src/constants/modStoreNavigation'
import { classifyMarketItem, resolveMarketCollection } from '../../../../../xc/frontend/src/constants/marketCatalogClassification'
import { employeeAvatarUrl } from '../../../../../xc/frontend/src/utils/employeeAvatar'
import type { AiStoreItem, StoreNavId } from './ai-store/aiStoreTypes'
import AdminDigestUnlockModal from '../components/admin/AdminDigestUnlockModal.vue'
import { useAdminDigestUnlock } from '../composables/useAdminDigestUnlock'
import MarketChatSurface, {
  type MarketAssistantRequest,
} from '../../../../../xc/frontend/src/views/mod-store/MarketChatSurface.vue'
import { api } from '../api'
import AiStoreFilters from './ai-store/AiStoreFilters.vue'
import AiStoreCardActions from './ai-store/AiStoreCardActions.vue'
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

const initialBrowse = Boolean(
  route.query.view === 'browse' ||
  String(route.query.q || '').trim() ||
  String(route.query.nav || '').trim() ||
  String(route.query.attachModId || '').trim(),
)
const viewMode = ref<'chat' | 'browse'>(initialBrowse ? 'browse' : 'chat')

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
function openBrowse(query = '') {
  const q = query.trim()
  if (q) {
    searchQ.value = q
    applyFilters()
  }
  viewMode.value = 'browse'
}
function openPackBrowse(tab: string) {
  selectNav(tab)
  viewMode.value = 'browse'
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

.market-catalog.mod-store.store-page {
  --boss: var(--site-blue, #0b63f6);
  --boss-dark: #084fc4;
  --boss-soft: var(--site-bg-soft, #eef4ff);
}
.market-catalog.mod-store.store-page :deep(:is(.store-back, .store-hot__label, .store-sub, .store-cats__head span)) {
  color: var(--site-text-soft, #526275);
}
.market-catalog.mod-store.store-page :deep(.store-back) {
  color: var(--site-blue, #0b63f6);
}
.market-catalog.mod-store.store-page :deep(.store-login-pill) {
  padding: 6px 12px;
  border-radius: 999px;
  background: var(--site-bg-soft, #eef4ff);
  border: 1px solid #bfdbfe;
  font-size: 12px;
  font-weight: 500;
  color: var(--site-blue, #0b63f6);
  text-decoration: none;
}
.market-catalog.mod-store.store-page :deep(.store-login-pill:hover) {
  background: #dbeafe;
}
.market-catalog.mod-store.store-page :deep(.store-search__input:focus-visible) {
  outline: 2px solid var(--site-blue, #0b63f6);
  outline-offset: 2px;
}
</style>
