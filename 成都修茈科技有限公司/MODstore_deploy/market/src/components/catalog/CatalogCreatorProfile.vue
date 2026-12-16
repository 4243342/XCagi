<script setup lang="ts">
import { computed } from 'vue'

export type CatalogAuthor = {
  id: number | null
  username: string
  avatar_initial?: string
  official?: boolean
}

export type CatalogCreatorStats = {
  favorite_count?: number
  review_count?: number
  average_rating?: number
  works_count?: number
}

const props = defineProps<{
  author: CatalogAuthor | null
  stats: CatalogCreatorStats | null
  installCount?: number
  industry?: string
  favorited?: boolean
  following?: boolean
  favBusy?: boolean
  isSelf?: boolean
}>()

const emit = defineEmits<{
  follow: []
  favorite: []
  complaint: []
}>()

const displayName = computed(() => props.author?.username || '未知创作者')
const avatarLetter = computed(() => props.author?.avatar_initial || displayName.value.charAt(0).toUpperCase() || '创')

function formatCount(n: number | undefined): string {
  const v = Number(n ?? 0)
  if (v >= 10000) return `${(v / 10000).toFixed(1)}万`
  if (v >= 1000) return `${(v / 1000).toFixed(1)}k`
  return String(v)
}

const statItems = computed(() => {
  const s = props.stats || {}
  const items = [
    { label: '获赞与收藏', value: formatCount(Number(s.favorite_count ?? 0)) },
    { label: '安装', value: formatCount(props.installCount) },
    { label: '评价', value: formatCount(Number(s.review_count ?? 0)) },
  ]
  const avg = Number(s.average_rating ?? 0)
  if (avg > 0) {
    items.push({ label: '均分', value: avg.toFixed(1) })
  }
  return props.author?.official ? items.filter(item => item.value !== '0') : items
})
</script>

<template>
  <section class="creator-profile" aria-label="创作者主页">
    <div class="creator-profile__main">
      <div class="creator-profile__avatar" aria-hidden="true">{{ avatarLetter }}</div>
      <div class="creator-profile__info">
        <div class="creator-profile__name-row">
          <h2 class="creator-profile__name">{{ displayName }}</h2>
          <button
            v-if="author?.id && !isSelf"
            type="button"
            class="creator-profile__follow"
            :class="{ 'creator-profile__follow--on': following }"
            @click="emit('follow')"
          >
            {{ following ? '已关注' : '+ 关注' }}
          </button>
        </div>
        <p class="creator-profile__bio">
          <span>{{ author?.official ? '官方发布' : '创作者' }}</span>
          <span v-if="industry" class="creator-profile__sep">·</span>
          <span v-if="industry">{{ industry }}</span>
          <template v-if="stats?.works_count">
            <span class="creator-profile__sep">·</span>{{ stats.works_count }} 件公开作品
          </template>
        </p>
        <ul v-if="statItems.length" class="creator-profile__stats">
          <li v-for="st in statItems" :key="st.label" class="creator-profile__stat">
            <strong>{{ st.value }}</strong>
            <span>{{ st.label }}</span>
          </li>
        </ul>
      </div>
    </div>

    <div class="creator-profile__actions">
      <button
        type="button"
        class="creator-profile__action creator-profile__action--like"
        :class="{ 'creator-profile__action--on': favorited }"
        :disabled="favBusy"
        @click="emit('favorite')"
      >
        <span class="creator-profile__action-icon" aria-hidden="true">{{ favorited ? '♥' : '♡' }}</span>
        {{ favorited ? '已点赞' : '点赞' }}
        <span v-if="stats?.favorite_count" class="creator-profile__action-count">
          {{ formatCount(stats.favorite_count) }}
        </span>
      </button>
      <button type="button" class="creator-profile__action creator-profile__action--ghost" @click="emit('complaint')">投诉 / 申诉</button>
    </div>
  </section>
</template>

<style scoped>
.creator-profile {
  margin-bottom: 1.5rem;
  padding: 20px 22px;
  border-radius: 14px;
  color: var(--wb-text-primary);
  background: var(--wb-surface-elevated);
  border: 1px solid var(--wb-border-default);
}

.creator-profile__main {
  display: flex;
  gap: 18px;
  align-items: center;
}

.creator-profile__avatar {
  flex-shrink: 0;
  width: 72px;
  height: 72px;
  border-radius: 50%;
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 1.75rem;
  font-weight: 700;
  color: var(--wb-text-primary);
  background: var(--wb-accent-soft);
}

.creator-profile__info {
  flex: 1;
  min-width: 0;
}

.creator-profile__name-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 12px;
}

.creator-profile__name {
  margin: 0;
  font-size: 1.25rem;
  font-weight: 700;
}

.creator-profile__follow {
  padding: 6px 16px;
  border-radius: 999px;
  border: none;
  background: var(--wb-text-primary);
  color: var(--wb-surface-elevated);
  font-size: 0.82rem;
  font-weight: 600;
  cursor: pointer;
  transition:
    opacity 0.2s,
    transform 0.15s;
}

.creator-profile__follow:hover {
  opacity: 0.92;
}

.creator-profile__follow--on {
  background: var(--wb-accent-soft);
  color: var(--wb-text-primary);
}

.creator-profile__bio {
  margin: 6px 0 0;
  font-size: 0.85rem;
  color: var(--wb-text-secondary);
}

.creator-profile__sep {
  margin: 0 4px;
}

.creator-profile__stats {
  list-style: none;
  margin: 14px 0 0;
  padding: 0;
  display: flex;
  flex-wrap: wrap;
  gap: 20px;
}

.creator-profile__stat {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.creator-profile__stat strong {
  font-size: 1.05rem;
  font-weight: 700;
}

.creator-profile__stat span {
  font-size: 0.72rem;
  color: var(--wb-text-secondary);
}

.creator-profile__actions {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  margin-top: 16px;
  padding-top: 16px;
  border-top: 1px solid var(--wb-border-default);
}

.creator-profile__action {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 8px 18px;
  border-radius: 999px;
  border: 1px solid var(--wb-border-default);
  background: var(--wb-surface-sunken);
  color: var(--wb-text-primary);
  font-size: 0.88rem;
  font-weight: 500;
  cursor: pointer;
  transition:
    background 0.2s,
    border-color 0.2s;
}

.creator-profile__action:hover:not(:disabled) {
  background: var(--wb-accent-soft);
}

.creator-profile__action:disabled {
  opacity: 0.6;
  cursor: wait;
}

.creator-profile__action--like.creator-profile__action--on {
  background: rgba(248, 113, 113, 0.15);
  border-color: rgba(248, 113, 113, 0.4);
  color: var(--wb-status-danger);
}

.creator-profile__action-icon {
  font-size: 1rem;
}

.creator-profile__action-count {
  font-size: 0.78rem;
  opacity: 0.75;
}

.creator-profile__action--ghost {
  background: transparent;
}

@media (max-width: 560px) {
  .creator-profile__main {
    flex-direction: column;
    align-items: center;
    text-align: center;
  }
  .creator-profile__name-row,
  .creator-profile__stats,
  .creator-profile__actions {
    justify-content: center;
  }
}
</style>
