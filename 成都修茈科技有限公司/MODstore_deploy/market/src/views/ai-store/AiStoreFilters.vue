<script setup lang="ts">
// 拆分自 AiStoreView.vue 模板（原第 27–182 行）；模板逐字迁移，事件改为 emits，行为不变。
import { artifactLabel, licenseScopeLabel, materialCategoryLabel, type StoreNavId } from './aiStoreTypes'

defineProps<{
  storeNav: StoreNavId
  showAdvancedFilters: boolean
  advancedFilterCount: number
  isPackCollectionNav: boolean
  filters: {
    industry: string
    artifact: string
    materialCategory: string
    licenseScope: string
    securityLevel: string
  }
  facetIndustries: string[]
  facetArtifacts: string[]
  facetMaterialCategories: string[]
  facetLicenseScopes: string[]
  appliedQ: string
  bundleDownloading: boolean
}>()

defineEmits<{
  (e: 'toggle-advanced'): void
  (e: 'set-material-category', v: string): void
  (e: 'set-artifact', v: string): void
  (e: 'set-industry', v: string): void
  (e: 'set-license-scope', v: string): void
  (e: 'set-security-level', v: string): void
  (e: 'reset-filters'): void
  (e: 'download-office-bundle'): void
  (e: 'download-host-foundation-pack'): void
  (e: 'download-workflow-bundle'): void
}>()
</script>
<template>
  <section class="web-market-filters" aria-label="筛选与员工包下载">
    <div class="web-market-filter-actions">
      <button v-if="storeNav === 'office'" type="button" class="btn btn-primary btn-sm store-toolbar__cta" :disabled="bundleDownloading" @click="$emit('download-office-bundle')">{{ bundleDownloading ? '打包中…' : '一键下载办公员工包' }}</button>
      <button v-if="storeNav === 'host_foundation'" type="button" class="btn btn-primary btn-sm store-toolbar__cta" :disabled="bundleDownloading" @click="$emit('download-host-foundation-pack')">{{ bundleDownloading ? '下载中…' : '下载宿主基础员工包' }}</button>
      <button v-if="storeNav === 'workflow'" type="button" class="btn btn-primary btn-sm store-toolbar__cta" :disabled="bundleDownloading" @click="$emit('download-workflow-bundle')">{{ bundleDownloading ? '打包中…' : '一键下载工作流员工包' }}</button>
    <button
      type="button"
      class="store-adv-toggle"
      :aria-expanded="showAdvancedFilters"
      @click="$emit('toggle-advanced')"
    >
      <span>高级筛选</span>
      <span v-if="advancedFilterCount" class="store-adv-toggle__count">{{ advancedFilterCount }}</span>
      <span class="store-adv-toggle__chev" :class="{ open: showAdvancedFilters }">›</span>
    </button>

    <div v-show="showAdvancedFilters" class="store-adv-filters">
      <div
        v-if="!isPackCollectionNav"
        class="filter-block"
      >
        <span class="filter-label">类目</span>
        <div class="chip-row">
          <button type="button" class="chip" :class="{ active: !filters.materialCategory }" @click="$emit('set-material-category', '')">全部</button>
          <button
            v-for="cat in facetMaterialCategories"
            :key="'cat-' + cat"
            type="button"
            class="chip"
            :class="{ active: filters.materialCategory === cat }"
            @click="$emit('set-material-category', cat)"
          >
            {{ materialCategoryLabel(cat) }}
          </button>
        </div>
      </div>
      <div
        v-if="!isPackCollectionNav"
        class="filter-block"
      >
        <span class="filter-label">工件类型</span>
        <div class="chip-row">
          <button type="button" class="chip" :class="{ active: !filters.artifact }" @click="$emit('set-artifact', '')">全部</button>
          <button
            v-for="art in facetArtifacts"
            :key="'art-' + art"
            type="button"
            class="chip"
            :class="{ active: filters.artifact === art }"
            @click="$emit('set-artifact', art)"
          >
            {{ artifactLabel(art) }}
          </button>
        </div>
      </div>
      <div class="filter-block">
        <span class="filter-label">行业</span>
        <div class="chip-row">
          <button type="button" class="chip" :class="{ active: !filters.industry }" @click="$emit('set-industry', '')">全部</button>
          <button
            v-for="ind in facetIndustries"
            :key="'ind-' + ind"
            type="button"
            class="chip"
            :class="{ active: filters.industry === ind }"
            @click="$emit('set-industry', ind)"
          >
            {{ ind }}
          </button>
        </div>
      </div>
      <div class="filter-block">
        <span class="filter-label">授权</span>
        <div class="chip-row">
          <button type="button" class="chip" :class="{ active: !filters.licenseScope }" @click="$emit('set-license-scope', '')">全部</button>
          <button
            v-for="scope in facetLicenseScopes"
            :key="'lic-' + scope"
            type="button"
            class="chip"
            :class="{ active: filters.licenseScope === scope }"
            @click="$emit('set-license-scope', scope)"
          >
            {{ licenseScopeLabel(scope) }}
          </button>
        </div>
      </div>
      <div class="filter-block">
        <span class="filter-label">保密级</span>
        <div class="chip-row">
          <button type="button" class="chip" :class="{ active: !filters.securityLevel }" @click="$emit('set-security-level', '')">全部</button>
          <button type="button" class="chip" :class="{ active: filters.securityLevel === 'personal' }" @click="$emit('set-security-level', 'personal')">个人</button>
          <button type="button" class="chip" :class="{ active: filters.securityLevel === 'enterprise' }" @click="$emit('set-security-level', 'enterprise')">企业</button>
          <button type="button" class="chip" :class="{ active: filters.securityLevel === 'confidential' }" @click="$emit('set-security-level', 'confidential')">保密</button>
        </div>
      </div>
      <button v-if="advancedFilterCount || appliedQ" type="button" class="btn btn-text btn-block" @click="$emit('reset-filters')">清除筛选</button>
    </div>
    </div>
  </section>
</template>
<style scoped>
.web-market-filters { display: contents; }
.web-market-filter-actions { display: contents; }
.store-adv-toggle { display: inline-flex; align-items: center; gap: 8px; box-sizing: border-box; min-height: 36px; border: 1px solid #dbe3f0; border-radius: 999px; padding: 6px 12px; background: white; color: #334155; cursor: pointer; font-size: 13px; transition: border-color 0.15s ease, color 0.15s ease; }
.store-adv-toggle:hover { border-color: #93c5fd; color: var(--boss-dark, #084fc4); }
.store-adv-toggle__count { display: inline-flex; align-items: center; justify-content: center; min-width: 18px; height: 18px; padding: 0 5px; border-radius: 999px; background: var(--boss-soft, #eef4ff); color: var(--boss-dark, #084fc4); font-size: 11px; font-weight: 600; }
.store-adv-toggle__chev { transition: transform 0.15s ease; }
.store-adv-toggle__chev.open { transform: rotate(90deg); }
.store-adv-filters { flex: 1 1 100%; display: flex; flex-wrap: wrap; align-items: start; gap: 12px; padding: 14px; border: 1px solid #e2e8f0; border-radius: 12px; background: white; box-shadow: 0 4px 16px rgba(15, 23, 42, 0.04); }
.filter-block { display: flex; flex-direction: column; gap: 6px; }
.filter-label { font-size: 12px; color: #64748b; }
.chip-row { display: flex; flex-wrap: wrap; gap: 6px; }
.chip { padding: 4px 10px; border: 1px solid #e2e8f0; border-radius: 999px; background: white; color: #475569; cursor: pointer; font-size: 12px; transition: all 0.15s ease; }
.chip:hover { border-color: #93c5fd; color: var(--boss-dark, #084fc4); }
.chip.active { background: var(--boss-soft, #eef4ff); color: var(--boss-dark, #084fc4); border-color: #93c5fd; font-weight: 600; }
</style>
