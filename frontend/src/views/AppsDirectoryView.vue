<script setup lang="ts">
import { ArrowUpRight, Search, Star } from '@lucide/vue'
import { computed, ref, watch } from 'vue'
import { useRouter } from 'vue-router'

import { resolveAppIcon } from '@/lib/appIcons'
import { syncAppPreferencesForUser, useAppPreferences } from '@/lib/appPreferences'
import { useSessionStore } from '@/stores/session'
import type { SidebarAppEntry } from '@/types'

const session = useSessionStore()
const router = useRouter()
const { isPinned, togglePin } = useAppPreferences()

const search = ref('')
const activeGroup = ref('__all__')

watch(
  () => session.user?.id,
  (userId) => {
    syncAppPreferencesForUser(userId)
  },
  { immediate: true },
)

const groupNames = computed(() => {
  const seen = new Set<string>()
  for (const app of session.sidebarApps) {
    seen.add(app.group?.trim() || '通用应用')
  }
  return Array.from(seen).sort((a, b) => a.localeCompare(b, 'zh-CN'))
})

watch(groupNames, (groups) => {
  if (activeGroup.value !== '__all__' && activeGroup.value !== '__pinned__' && !groups.includes(activeGroup.value)) {
    activeGroup.value = '__all__'
  }
})

const pinnedCount = computed(() => session.sidebarApps.filter((item) => isPinned(item.definitionId)).length)

const filteredApps = computed(() => {
  const q = search.value.trim().toLowerCase()
  return session.sidebarApps.filter((app) => {
    const grp = app.group?.trim() || '通用应用'
    if (activeGroup.value === '__pinned__' && !isPinned(app.definitionId)) return false
    if (activeGroup.value !== '__all__' && activeGroup.value !== '__pinned__' && grp !== activeGroup.value) {
      return false
    }
    if (!q) return true
    const haystack = [app.title, app.name, app.description, grp, app.key ?? ''].join(' ').toLowerCase()
    return haystack.includes(q)
  })
})

const groupedApps = computed(() => {
  const buckets = new Map<string, SidebarAppEntry[]>()
  for (const app of filteredApps.value) {
    const grp = app.group?.trim() || '通用应用'
    const list = buckets.get(grp) ?? []
    list.push(app)
    buckets.set(grp, list)
  }
  return Array.from(buckets.entries()).map(([group, items]) => ({ group, items }))
})

function openApp(app: SidebarAppEntry): void {
  void router.push(`/apps/${app.definitionId}`)
}
</script>

<template>
  <section>
    <div class="page-heading">
      <div>
        <h1>应用中心</h1>
        <p>
          集中浏览 {{ session.isAllCustomers ? '全部授权客户' : session.currentCustomer?.name ?? '当前客户' }}
          已开通的 {{ session.sidebarApps.length }} 个业务应用；可将常用应用标星置顶到左侧导航栏。
        </p>
      </div>
    </div>

    <div class="content-card apps-toolbar">
      <label class="apps-search-box">
        <Search :size="16" aria-hidden="true" />
        <input v-model="search" type="search" placeholder="搜索应用名称、分组、标识或功能说明…" />
      </label>
      <div class="apps-group-pills" role="group" aria-label="按业务分组筛选">
        <button
          type="button"
          class="apps-filter-pill"
          :class="{ 'apps-filter-pill--active': activeGroup === '__all__' }"
          @click="activeGroup = '__all__'"
        >
          全部 ({{ session.sidebarApps.length }})
        </button>
        <button
          type="button"
          class="apps-filter-pill"
          :class="{ 'apps-filter-pill--active': activeGroup === '__pinned__' }"
          @click="activeGroup = '__pinned__'"
        >
          常用置顶 ({{ pinnedCount }})
        </button>
        <button
          v-for="grp in groupNames"
          :key="grp"
          type="button"
          class="apps-filter-pill"
          :class="{ 'apps-filter-pill--active': activeGroup === grp }"
          @click="activeGroup = grp"
        >
          {{ grp }}
        </button>
      </div>
    </div>

    <article v-if="session.sidebarApps.length === 0" class="content-card empty-state-card">
      <div class="empty-icon">⊞</div>
      <h2>当前范围暂无已开通的业务应用</h2>
      <p>
        {{ session.isAdmin ? '可在「功能管理」上传带交互页面的功能包，或将已有应用复制给当前客户。' : '请联系管理员为您授权或开通业务应用。' }}
      </p>
    </article>

    <article v-else-if="filteredApps.length === 0" class="content-card empty-state-card">
      <div class="empty-icon">⌕</div>
      <h2>未找到匹配的业务应用</h2>
      <p>请尝试清空搜索关键词或切换为「全部」分组。</p>
    </article>

    <div v-else class="apps-groups-stack">
      <section v-for="bucket in groupedApps" :key="bucket.group" class="apps-group-section">
        <header class="apps-group-section__head">
          <h2>{{ bucket.group }}</h2>
          <span>{{ bucket.items.length }} 个应用</span>
        </header>
        <div class="apps-card-grid">
          <article
            v-for="app in bucket.items"
            :key="app.definitionId"
            class="content-card app-directory-card"
            @click="openApp(app)"
          >
            <div class="app-directory-card__top">
              <div class="app-directory-card__icon">
                <component :is="resolveAppIcon(app.icon)" :size="20" aria-hidden="true" />
              </div>
              <div class="app-directory-card__meta">
                <span v-if="app.group" class="group-badge">{{ app.group }}</span>
                <span class="capability-badge">v{{ app.versionNumber }}</span>
                <span
                  v-if="!session.isAllCustomers && (app.status !== 'ACTIVE' || !app.configurationComplete)"
                  class="status-pill status-pill--warn"
                >
                  待配置
                </span>
              </div>
              <button
                type="button"
                class="app-pin-btn"
                :class="{ 'app-pin-btn--active': isPinned(app.definitionId) }"
                :title="isPinned(app.definitionId) ? '取消置顶' : '置顶到左侧常用区'"
                :aria-label="isPinned(app.definitionId) ? `取消置顶 ${app.title}` : `置顶 ${app.title}`"
                @click.stop="togglePin(app.definitionId)"
              >
                <Star :size="15" aria-hidden="true" />
              </button>
            </div>
            <h3 class="app-directory-card__title">{{ app.title }}</h3>
            <p class="app-directory-card__desc">{{ app.description || '点击进入该业务应用工作台' }}</p>
            <div class="app-directory-card__foot">
              <span v-if="app.key" class="mono-tag">{{ app.key }}</span>
              <span v-else class="muted-cell">{{ app.hasJob ? '任务 + 页面' : '交互页面' }}</span>
              <span class="app-directory-card__enter">进入 <ArrowUpRight :size="14" aria-hidden="true" /></span>
            </div>
          </article>
        </div>
      </section>
    </div>
  </section>
</template>
