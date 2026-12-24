<script setup lang="ts">
// 拆分自 CatalogDetailView.vue 模板（原第 6–59 行）；模板逐字迁移，事件改为 emits，行为不变。
import { computed } from 'vue'
import { systemModIconUrl } from '../../../../../../xc/frontend/src/utils/systemModIcon'
import { useMarketLocale } from '../../i18n/marketLocale'
import { getArtifactLabel, complianceStatusLabel, ipRiskLabel, licenseScopeLabel, originTypeLabel, type CatalogItemDetail } from './catalogDetailTypes'

const props = defineProps<{
  item: CatalogItemDetail
  productAvatarLetter: string
  qualityVisible: boolean
  qualityOverallGrade: string
  qualityOverallScore: string
  buying: boolean
  delisting: boolean
  isAdmin: boolean
  payChannel?: 'alipay' | 'stripe'
}>()

const { isEn, t, formatMoneyFromCny } = useMarketLocale()

const iconUrl = computed(() => systemModIconUrl(props.item))
function hideIcon(event: Event) {
  if (event.target instanceof HTMLImageElement) event.target.style.display = 'none'
}

defineEmits<{
  (e: 'download'): void
  (e: 'buy'): void
  (e: 'delist'): void
  (e: 'update:payChannel', val: 'alipay' | 'stripe'): void
}>()
</script>

<template>
  <header class="detail-hero">
    <div class="detail-hero__main">
      <div class="detail-hero__avatar" aria-hidden="true">
        {{ productAvatarLetter }}
        <img v-if="iconUrl" :key="iconUrl" :src="iconUrl" alt="" @error="hideIcon" />
      </div>
      <div class="detail-hero__body">
        <div class="detail-hero__title-row">
          <h1 class="detail-hero__title">{{ item.name }}</h1>
          <span
            v-if="qualityVisible && qualityOverallGrade"
            class="detail-hero__grade"
            :class="'detail-hero__grade--' + qualityOverallGrade.toLowerCase()"
            :title="qualityOverallScore + (isEn ? ' pts' : ' 分')"
          >
            {{ qualityOverallGrade }}{{ isEn ? '' : '级' }} · {{ qualityOverallScore }}
          </span>
        </div>
        <p class="detail-hero__meta">
          <code class="detail-hero__pkg">{{ item.pkg_id }}</code>
          <span class="detail-hero__dot">·</span>
          v{{ item.version }}
          <span class="detail-hero__dot">·</span>
          {{ item.industry || t('通用', 'General') }}
          <span class="detail-hero__dot">·</span>
          {{ getArtifactLabel(item.artifact) }}
        </p>
        <div class="detail-hero__tags">
          <span class="info-chip">{{ item.license_scope_label || licenseScopeLabel(item.license_scope) }}</span>
          <span class="info-chip">{{ t('来源：', 'Origin: ') }}{{ originTypeLabel(item.origin_type) }}</span>
          <span class="info-chip">{{ t('风险：', 'Risk: ') }}{{ ipRiskLabel(item.ip_risk_level) }}</span>
          <span class="info-chip" :class="{ warn: item.compliance_status && item.compliance_status !== 'approved' }">
            {{ complianceStatusLabel(item.compliance_status) }}
          </span>
        </div>
      </div>
    </div>
    <div class="detail-hero__cta">
      <div class="detail-hero__price" :class="{ free: item.price <= 0 }">
        {{ item.price <= 0 ? t('免费', 'Free') : formatMoneyFromCny(item.price, payChannel === 'stripe' ? 'USD' : 'CNY') }}
      </div>
      <div v-if="item.price > 0 && !item.purchased" class="detail-hero__channels" role="group" :aria-label="t('支付方式', 'Payment method')">
        <button
          type="button"
          class="info-chip"
          :class="{ 'is-selected': (payChannel || 'alipay') === 'alipay' }"
          @click="$emit('update:payChannel', 'alipay')"
        >
          {{ t('支付宝 (CNY)', 'Alipay (CNY)') }}
        </button>
        <button
          type="button"
          class="info-chip"
          :class="{ 'is-selected': payChannel === 'stripe' }"
          @click="$emit('update:payChannel', 'stripe')"
        >
          {{ t('国际银行卡 Stripe (USD)', 'Card · Stripe (USD)') }}
        </button>
      </div>
      <div class="detail-hero__buttons">
        <template v-if="item.purchased">
          <button type="button" class="btn btn-success" @click="$emit('download')">{{ t('下载', 'Download') }}</button>
          <span class="owned-badge">{{ t('已拥有', 'Owned') }}</span>
        </template>
        <template v-else>
          <button type="button" class="btn btn-primary-solid btn-cta-buy" @click="$emit('buy')" :disabled="buying">
            {{ buying ? t('购买中...', 'Processing...') : t('购买', 'Buy license') }}
          </button>
        </template>
        <button v-if="isAdmin" type="button" class="btn btn-danger" :disabled="delisting" @click="$emit('delist')">
          {{ delisting ? t('下架中...', 'Delisting...') : t('下架', 'Delist') }}
        </button>
      </div>
    </div>
  </header>
</template>

<style scoped src="./catalog-detail.css"></style>
