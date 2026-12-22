<template>
  <div class="mod-store store-page">
    <header class="store-top">
      <div class="store-topbar">
        <slot name="back" />
        <div class="store-brandline">
          <h1 class="store-title">AI 市场</h1>
          <p class="store-sub">发现业务模块，挑选 AI 员工</p>
        </div>
        <div class="store-hero__stats">
          <span v-if="loading && !items.length">正在读取目录</span>
          <span v-else-if="loadError && !items.length">结果数量待确认</span>
          <span v-else><strong>{{ items.length }}</strong> 个结果</span>
          <slot name="stats" />
        </div>
      </div>
      <ElSegmented class="store-types" :model-value="marketType" :options="marketTypes" v-bind="{ ariaLabel: '市场类型' }" @change="changeType" />
      <form class="store-search store-search--hero" @submit.prevent="$emit('search')">
        <i class="fa fa-search store-search__icon" aria-hidden="true"></i>
        <input  :value="searchQuery" @input="onSearchInput" type="search" class="store-search__input" :placeholder="marketType === 'module' ? '搜索模块、行业或能力' : '搜索员工、岗位或包名'" />
        <button type="submit" class="btn btn-primary store-search__btn">搜索</button>
      </form>
      <div class="store-hot">
        <span class="store-hot__label">{{ marketType === 'module' ? '常用搜索' : '热门搜索' }}</span>
        <button v-for="kw in hotKeywords" :key="kw" type="button" class="store-hot__item" @click="$emit('quick-search', kw)">
          {{ kw }}
        </button>
      </div>
    </header>

    <slot name="banner" />
    <slot name="toolbar" />
    <nav class="store-tabs" :aria-label="marketType === 'module' ? '模块场景快捷搜索' : '员工分类'">
      <button
        v-for="tab in navigationTabs"
        :key="tab.id"
        type="button"
        class="store-tab"
        :data-tour="marketType === 'employee' ? `store-nav-${tab.id}` : undefined"
        :class="{ active: isActiveTab(tab.id) }"
        :aria-pressed="isActiveTab(tab.id)"
        @click="selectNavigation(tab.id)"
      >
        <i :class="['fa', tab.icon]" aria-hidden="true"></i>
        <span>{{ tab.label }}</span>
      </button>
    </nav>

    <div class="store-hero-grid">
      <section class="store-cats" :aria-label="marketType === 'module' ? '模块场景导航' : '员工分类导航'">
        <header class="store-cats__head">
          <h2>{{ marketType === 'module' ? '业务场景' : '员工分类' }}</h2>
          <span>{{ marketType === 'module' ? '按场景快速搜索' : '按岗位快速筛选' }}</span>
        </header>
        <div class="store-cats__grid">
          <button
            v-for="tab in navigationTabs"
            :key="tab.id"
            type="button"
            class="store-cat"
            :class="{ active: isActiveTab(tab.id) }"
            :aria-pressed="isActiveTab(tab.id)"
            @click="selectNavigation(tab.id)"
          >
            <i :class="['fa', tab.icon]" aria-hidden="true"></i>
            <span>{{ tab.label }}</span>
          </button>
        </div>
      </section>

      <section v-if="featuredEntries.length" class="store-featured" :aria-label="marketType === 'module' ? '常用业务场景' : '员工包'">
        <button
          v-for="(pack, index) in featuredEntries"
          :key="pack.tab"
          type="button"
          class="store-feature"
          :class="`store-feature--${index + 1}`"
          @click="selectNavigation(pack.tab)"
        >
          <span class="store-feature__tag">{{ marketType === 'module' ? '业务场景' : '员工包' }}</span>
          <span class="store-feature__icon store-feature__icon--glyph">
            <i :class="['fa', pack.icon]" aria-hidden="true"></i>
          </span>
          <strong class="store-feature__name">{{ pack.label }}</strong>
          <span class="store-feature__desc">{{ pack.description }}</span>
          <span class="store-feature__meta">
            <template v-if="marketType === 'module'">搜索相关模块</template>
            <template v-else><template v-if="pack.total !== undefined">{{ pack.total }} 个员工</template><template v-if="pack.installed"> · 已装 {{ pack.installed }}</template></template>
          </span>
        </button>
      </section>
    </div>

    <div class="store-shell" data-tour="store-shell">
      <section class="store-main" aria-labelledby="store-results-heading">
        <div class="store-filterbar">
          <div class="store-filterbar__left">
            <h2 id="store-results-heading" class="store-main__title">{{ mainListTitle }}</h2>
            <p class="store-main__meta">
              <template v-if="loading && !items.length">正在读取目录</template>
              <template v-else-if="loadError && !items.length">结果数量待确认</template>
              <template v-else>共 {{ items.length }} 个{{ marketType === 'module' ? '模块' : '员工' }}</template>
              <span v-if="refreshing" class="store-sync-hint"> <i class="fa fa-refresh fa-spin" aria-hidden="true"></i> 同步中… </span>
              <span v-else-if="fromCache" class="store-cache-hint muted">已缓存</span>
            </p>
          </div>
          <div class="store-filterbar__right">
            <slot name="filter" />
            <select  :value="sortBy" class="store-sort" @change="onSortChange" aria-label="排序">
              <option value="name">按名称</option>
              <option value="downloads">按下载量</option>
              <option value="rating">按评分</option>
              <option value="created_at">最新上架</option>
            </select>
          </div>
        </div>

        <div v-if="loading && !items.length" class="state-msg">
          <i class="fa fa-spinner fa-spin"></i> 加载中…
          <span v-if="syncingRemote" class="store-load-hint muted">
            正在同步 AI 市场目录…
          </span>
        </div>

        <div v-else-if="loadError && !items.length" class="state-msg store-load-error">
          <i class="fa fa-exclamation-triangle"></i> {{ loadError }}
        </div>

        <div v-else-if="items.length === 0" class="state-msg muted"><slot name="empty">暂无符合条件的{{ marketType === 'module' ? '模块' : '员工' }}，请调整搜索条件或切换分类。</slot></div>

        <div v-if="loadError && items.length" class="state-msg store-load-warn">
          <i class="fa fa-info-circle"></i> {{ loadError }}
        </div>

        <div v-if="items.length" class="store-grid">
          <article
            v-for="(mod, index) in items"
            :key="(mod.pkg_id || mod.id || 'mod') + '-' + index"
            class="store-card"
            :class="{ 'store-card--installed': mod.is_installed, 'store-card--clickable': cardClickable }"
          >
            <template v-if="compact && $slots['compact-actions']">
              <div class="mod-card-compact">
                <div class="store-card__avatar">
                  <i :class="modIconClass(mod)" aria-hidden="true"></i>
                  <img v-if="cardAvatarFor(mod)" :key="cardAvatarFor(mod)" :src="cardAvatarFor(mod)" alt="" loading="lazy" @error="hideAvatar" />
                </div>
                <div class="mod-compact-body">
                  <h3 class="card-title">{{ mod.name }}</h3>
                  <p class="card-desc">{{ mod.description || '暂无描述' }}</p>
                </div>
                <slot name="compact-actions" :item="mod" />
              </div>
            </template>
            <template v-else>
              <header class="store-card__head" @click="onCardOpen(mod)">
                <div class="store-card__avatar">
                  <i :class="modIconClass(mod)" aria-hidden="true"></i>
                  <img v-if="cardAvatarFor(mod)" :key="cardAvatarFor(mod)" :src="cardAvatarFor(mod)" alt="" loading="lazy" @error="hideAvatar" />
                </div>
                <div class="store-card__titles">
                  <div class="store-card__title-line">
                    <h3 class="card-title">{{ mod.name }}</h3>
                    <slot name="status" :item="mod"><span v-if="mod.is_installed" class="tag tag-owned">已安装</span></slot>
                  </div>
                  <p class="card-meta">
                    <template v-if="mod.author && mod.author !== '—'">{{ mod.author }} · </template>v{{ mod.version }}
                  </p>
                </div>
              </header>
              <p class="card-desc" @click="onCardOpen(mod)">{{ mod.description || '暂无描述' }}</p>
              <div class="card-badges">
                <span v-if="isEmployeePackItem(mod)" class="tag tag-employee-pack">AI 员工</span>
                <span v-else class="tag">模块</span>
                <span v-if="collectionLabel(mod)" class="tag tag-industry">{{ collectionLabel(mod) }}</span>
                <slot name="price" :item="mod"><span class="tag tag-free">免费</span></slot>
                <slot name="badges" :item="mod" />
              </div>
              <footer class="card-footer">
                <slot name="card-actions" :item="mod" />
              </footer>
            </template>
          </article>
        </div>
      </section>
    </div>

    <slot name="after" />
  </div>
</template>

<script setup lang="ts" generic="T extends { id?: string | number; pkg_id?: string; name?: string; description?: string; author?: string; version?: string; is_installed?: boolean }">
import { computed } from 'vue'
import { systemModIconUrl } from '../../utils/systemModIcon'
import { ElSegmented } from 'element-plus'
import 'element-plus/theme-chalk/base.css'
import 'element-plus/theme-chalk/el-segmented.css'
import { MOD_STORE_MARKET_TYPES, MARKET_HOT_KEYWORDS, type MarketNavTab, type MarketFeaturedPack } from '../../constants/modStoreNavigation'
import type { MarketType } from '../../constants/marketCatalogClassification'

const marketTypes = [...MOD_STORE_MARKET_TYPES]
// Scenario shortcuts are searches, not new catalog categories or claims of published inventory.
const moduleNavTabs: MarketNavTab[] = [
  { id: '', label: '全部模块', icon: 'fa-th-large' },
  { id: '库存', label: '库存管理', icon: 'fa-cubes' },
  { id: '生产', label: '生产制造', icon: 'fa-industry' },
  { id: '采购', label: '采购供应', icon: 'fa-truck' },
  { id: '销售', label: '销售管理', icon: 'fa-shopping-cart' },
  { id: '财务', label: '财务管理', icon: 'fa-calculator' },
  { id: '考勤', label: '人事考勤', icon: 'fa-users' },
  { id: '质量', label: '质量管理', icon: 'fa-check-circle' },
]
const moduleFeatured: MarketFeaturedPack[] = [
  { tab: '库存', label: '库存与出入库', description: '搜索库存、仓库及出入库相关模块', icon: 'fa-cubes' },
  { tab: '生产', label: '生产制造', description: '搜索生产计划及车间业务相关模块', icon: 'fa-industry' },
  { tab: '财务', label: '财务与经营', description: '搜索对账、财务及经营相关模块', icon: 'fa-calculator' },
  { tab: '考勤', label: '人事与考勤', description: '搜索排班、工时及考勤相关模块', icon: 'fa-users' },
]
const moduleHotKeywords = ['进销存', 'ERP', '出货单', '库存', '生产', '财务', '考勤', '质量']
const props = defineProps<{
  marketType: MarketType
  currentTab: string
  searchQuery: string
  sortBy: string
  items: T[]
  employeeNavTabs: readonly MarketNavTab[]
  featuredPacks: readonly MarketFeaturedPack[]
  mainListTitle: string
  loading: boolean
  refreshing?: boolean
  fromCache?: boolean
  loadError?: string
  syncingRemote?: boolean
  compact?: boolean
  cardClickable?: boolean
  modIconClass: (item: T) => string
  isEmployeePackItem: (item: T) => boolean
  collectionLabel: (item: T) => string
  avatarFor: (item: T) => string
}>()
const hotKeywords = computed(() => props.marketType === 'module' ? moduleHotKeywords : MARKET_HOT_KEYWORDS)
const navigationTabs = computed(() => props.marketType === 'module' ? moduleNavTabs : props.employeeNavTabs)
const featuredEntries = computed(() => props.marketType === 'module' ? moduleFeatured : props.featuredPacks)
const emit = defineEmits<{
  'select-type': [type: MarketType]
  'select-tab': [tab: string]
  'update:searchQuery': [query: string]
  'update:sortBy': [sort: string]
  'search': []
  'quick-search': [query: string]
  'card-open': [item: T]
}>()
defineSlots<{
  back?: () => unknown
  stats?: () => unknown
  banner?: () => unknown
  toolbar?: () => unknown
  filter?: () => unknown
  empty?: () => unknown
  status?: (props: { item: T }) => unknown
  price?: (props: { item: T }) => unknown
  badges?: (props: { item: T }) => unknown
  'card-actions': (props: { item: T }) => unknown
  'compact-actions'?: (props: { item: T }) => unknown
  after?: () => unknown
}>()
function isActiveTab(id: string) {
  return props.marketType === 'module' ? props.searchQuery.trim() === id : props.currentTab === id
}
function selectNavigation(id: string) {
  if (props.marketType === 'module') emit('quick-search', id)
  else emit('select-tab', id)
}
function changeType(value: unknown) {
  if (value === 'module' || value === 'employee') emit('select-type', value)
}
function onSearchInput(event: Event) {
  emit('update:searchQuery', (event.target as HTMLInputElement).value)
}
function onSortChange(event: Event) {
  emit('update:sortBy', (event.target as HTMLSelectElement).value)
}
function onCardOpen(item: T) {
  if (props.cardClickable) emit('card-open', item)
}
function cardAvatarFor(item: T) {
  return props.isEmployeePackItem(item) ? props.avatarFor(item) : systemModIconUrl(item)
}
function hideAvatar(event: Event) {
  if (event.target instanceof HTMLImageElement) event.target.style.display = 'none'
}
</script>

<style src="./mod-store.css"></style>
