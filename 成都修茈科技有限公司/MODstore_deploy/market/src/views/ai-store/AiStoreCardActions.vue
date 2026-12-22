<script setup lang="ts">
// Only web commerce actions remain; desktop owns the card structure.
import { isCatalogSaved } from '../../utils/catalogSaved'
import {
  formatSocialCount,
  type AiStoreItem,
} from './aiStoreTypes'

const props = defineProps<{
  item: AiStoreItem
  attachModId: string
  attachingId: number | string | null
  downloadingId: number | string | null
  favBusyId: number | string | null
  delistingId: number | string | null
  isAdmin: boolean | undefined
  savedRevision: number
}>()

defineEmits<{
  (e: 'attach', item: AiStoreItem): void
  (e: 'download', item: AiStoreItem): void
  (e: 'like', item: AiStoreItem): void
  (e: 'save', item: AiStoreItem): void
  (e: 'delist', item: AiStoreItem): void
}>()

function isItemSaved(id: number | string | undefined) {
  props.savedRevision
  return isCatalogSaved(id)
}
</script>
<template>
  <div class="card-footer__actions web-market-actions">
          <div class="card-footer__left">
            <button
              v-if="attachModId && item.artifact === 'employee_pack'"
              type="button"
              class="btn btn-primary btn-sm"
              :disabled="attachingId === item.id"
              @click="$emit('attach', item)"
            >
              {{ attachingId === item.id ? '添加中…' : '添加到 Mod' }}
            </button>
            <router-link
              v-else-if="item.price > 0 && !item.purchased"
              :to="{ name: 'catalog-detail', params: { id: item.id } }"
              class="btn btn-primary btn-sm"
            >
              查看购买 · ¥{{ item.price.toFixed(item.price % 1 === 0 ? 0 : 2) }}
            </router-link>
            <button
              v-else
              type="button"
              class="btn btn-primary btn-sm"
              :disabled="downloadingId === item.id"
              @click="$emit('download', item)"
            >
              {{ downloadingId === item.id ? '下载中…' : '下载' }}
            </button>
          </div>
          <div class="card-footer__social">
            <button
              type="button"
              class="card-social card-social--like"
              :class="{ 'card-social--on': item.favorited }"
              :disabled="favBusyId === item.id"
              :aria-pressed="!!item.favorited"
              :title="item.favorited ? '取消点赞' : '点赞'"
              @click="$emit('like', item)"
            >
              <span class="card-social__icon" aria-hidden="true">
                <svg class="card-social__svg" viewBox="0 0 24 24" focusable="false">
                  <path
                    class="card-social__glyph card-social__glyph--heart"
                    d="M12 20.5s-6.2-4.35-8.2-7.4C2.4 10.6 2.8 6.9 5.5 5.2c1.6-.9 3.6-.5 4.9 1 1.3-1.5 3.3-1.9 4.9-1 2.7 1.7 3.1 5.4 1.7 7.9-2 3.05-8.2 7.4-8.2 7.4z"
                  />
                </svg>
              </span>
              <span class="card-social__label">{{ formatSocialCount(item.favorite_count) }}</span>
            </button>
            <button
              type="button"
              class="card-social card-social--save"
              :class="{ 'card-social--on': isItemSaved(item.id) }"
              :aria-pressed="isItemSaved(item.id)"
              :title="isItemSaved(item.id) ? '取消收藏' : '收藏'"
              @click="$emit('save', item)"
            >
              <span class="card-social__icon" aria-hidden="true">
                <svg class="card-social__svg" viewBox="0 0 24 24" focusable="false">
                  <path
                    class="card-social__glyph card-social__glyph--star"
                    d="M12 3.2l2.35 4.76 5.25.77-3.8 3.7.9 5.23L12 15.9l-4.7 2.76.9-5.23-3.8-3.7 5.25-.77L12 3.2z"
                  />
                </svg>
              </span>
              <span class="card-social__label">收藏</span>
            </button>
          </div>
          <div class="card-actions">
            <button
              v-if="isAdmin"
              type="button"
              class="btn btn-secondary btn-sm"
              :disabled="delistingId === item.id"
              @click="$emit('delist', item)"
            >
              {{ delistingId === item.id ? '下架中' : '下架' }}
            </button>
            <router-link :to="{ name: 'catalog-detail', params: { id: item.id } }" class="btn btn-ghost btn-sm">
              详情
            </router-link>
          </div>
  </div>
</template>
<style scoped>
.web-market-actions { flex-wrap: wrap; }
.card-footer__left { display: flex; flex: 1 1 auto; }
.card-footer__social, .card-actions { display: flex; align-items: center; flex-wrap: wrap; gap: 6px; }
.card-social { display: inline-flex; align-items: center; gap: 3px; padding: 4px 6px; border: 0; border-radius: 6px; background: transparent; color: #64748b; cursor: pointer; font-size: 12px; transition: color 0.15s ease, background 0.15s ease; }
.card-social:hover { background: var(--boss-soft, #eef4ff); color: var(--boss-dark, #084fc4); }
.card-social--on { color: var(--boss, #0b63f6); }
.card-social__svg { width: 16px; height: 16px; fill: none; stroke: currentColor; stroke-width: 1.5; }
.card-social--on .card-social__svg { fill: currentColor; }
</style>
