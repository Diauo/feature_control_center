<script setup lang="ts">
import {
  Building2,
  CalendarClock,
  ChevronDown,
  ChevronRight,
  History,
  LayoutDashboard,
  LayoutGrid,
  LibraryBig,
  Search,
  Settings,
  ShieldCheck,
  Star,
  Users,
} from '@lucide/vue'
import { PanelLeftClose, PanelLeftOpen } from 'lucide'
import { MorphIcon } from 'morphicons/vue'
import { TooltipContent, TooltipPortal, TooltipProvider, TooltipRoot, TooltipTrigger } from 'reka-ui'
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'

import CommandPalette from '@/components/CommandPalette.vue'
import SearchCombobox from '@/components/SearchCombobox.vue'
import { resolveAppIcon } from '@/lib/appIcons'
import { syncAppPreferencesForUser, useAppPreferences } from '@/lib/appPreferences'
import { useSessionStore } from '@/stores/session'
import type { SidebarAppEntry } from '@/types'

const session = useSessionStore()
const route = useRoute()
const router = useRouter()
const { isPinned, togglePin, isGroupCollapsed, toggleGroup } = useAppPreferences()

const mobileNavOpen = ref(false)
const collapsed = ref(window.localStorage.getItem('fcc.sidebar.collapsed') === 'true')
const sidebarTransitioning = ref(false)
const openTooltipKey = ref<string | null>(null)
const paletteOpen = ref(false)
let transitionTimer: number | undefined

watch(
  () => session.user?.id,
  (userId) => {
    syncAppPreferencesForUser(userId)
  },
  { immediate: true },
)

const insecure = computed(() => window.location.protocol !== 'https:')
const customerOptions = computed(() => [
  { value: '__all__', label: '全部客户', description: `查看有权访问的 ${session.customers.length} 个客户` },
  ...session.customers.map((customer) => ({ value: customer.id, label: customer.name })),
])
const navCatalog = [
  { label: '工作台', path: '/', menu: 'workspace', icon: LayoutDashboard },
  { label: '运行记录', path: '/runs', menu: 'runs', icon: History },
  { label: '定时任务', path: '/schedules', menu: 'schedules', icon: CalendarClock },
  { label: '功能管理', path: '/admin/features', menu: 'feature_admin', icon: LibraryBig },
  { label: '用户管理', path: '/admin/users', menu: 'users', icon: Users },
  { label: '客户管理', path: '/admin/customers', menu: 'customers', icon: Building2 },
  { label: '安全审计', path: '/admin/audit', menu: 'audit', icon: ShieldCheck },
  { label: '系统设置', path: '/admin/settings', menu: 'settings', icon: Settings },
] as const
const navItems = computed(() => navCatalog.filter((item) => session.hasMenu(item.menu)))

const pinnedApps = computed(() =>
  session.sidebarApps.filter((app) => isPinned(app.definitionId)),
)
const unpinnedApps = computed(() =>
  session.sidebarApps.filter((app) => !isPinned(app.definitionId)),
)

const unpinnedGroups = computed(() => {
  const buckets = new Map<string, SidebarAppEntry[]>()
  for (const app of unpinnedApps.value) {
    const grp = app.group?.trim() || '通用应用'
    const list = buckets.get(grp) ?? []
    list.push(app)
    buckets.set(grp, list)
  }
  return Array.from(buckets.entries()).map(([group, items]) => ({ group, items }))
})

// Keep <=5 single-group apps clean and flat; auto-group when 2+ groups or >5 apps exist.
const shouldGroupApps = computed(
  () => unpinnedGroups.value.length > 1 || session.sidebarApps.length > 5,
)

async function signOut(): Promise<void> {
  await session.logout()
  await router.replace('/login')
}

function navigate(path: string): void {
  openTooltipKey.value = null
  mobileNavOpen.value = false
  void router.push(path)
}

function toggleSidebar(): void {
  openTooltipKey.value = null
  collapsed.value = !collapsed.value
  sidebarTransitioning.value = true
  window.clearTimeout(transitionTimer)
  transitionTimer = window.setTimeout(() => { sidebarTransitioning.value = false }, 300)
  window.localStorage.setItem('fcc.sidebar.collapsed', String(collapsed.value))
}

function updateTooltip(key: string, open: boolean): void {
  if (!collapsed.value || sidebarTransitioning.value || !open) {
    if (openTooltipKey.value === key) openTooltipKey.value = null
    return
  }
  openTooltipKey.value = key
}

function finishSidebarTransition(event: TransitionEvent): void {
  if (event.propertyName !== 'width') return
  window.clearTimeout(transitionTimer)
  sidebarTransitioning.value = false
}

function handleGlobalShortcut(event: KeyboardEvent): void {
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k') {
    event.preventDefault()
    paletteOpen.value = !paletteOpen.value
  }
}

function handleOpenPaletteEvent(): void {
  paletteOpen.value = true
}

onMounted(() => {
  window.addEventListener('keydown', handleGlobalShortcut)
  window.addEventListener('fcc:open-palette', handleOpenPaletteEvent)
})
onBeforeUnmount(() => {
  window.clearTimeout(transitionTimer)
  window.removeEventListener('keydown', handleGlobalShortcut)
  window.removeEventListener('fcc:open-palette', handleOpenPaletteEvent)
})
</script>

<template>
  <TooltipProvider :delay-duration="280">
    <div class="app-shell" :class="{ 'app-shell--collapsed': collapsed }">
      <aside class="sidebar" :class="{ 'sidebar--open': mobileNavOpen, 'sidebar--collapsed': collapsed, 'sidebar--transitioning': sidebarTransitioning }" @mouseleave="openTooltipKey = null" @transitionend="finishSidebarTransition">
        <div class="brand">
          <strong>{{ session.systemName }}</strong>
        </div>

        <nav class="navigation" aria-label="主导航">
          <TooltipRoot v-for="item in navItems" :key="item.path" :open="openTooltipKey === item.path" @update:open="updateTooltip(item.path, $event)">
            <TooltipTrigger as-child>
              <button
                class="nav-item"
                :class="{ 'nav-item--active': route.path === item.path || (item.path !== '/' && route.path.startsWith(`${item.path}/`)) }"
                type="button"
                :aria-label="item.label"
                @click="navigate(item.path)"
              >
                <component :is="item.icon" class="nav-item__icon" :size="19" aria-hidden="true" />
                <span>{{ item.label }}</span>
              </button>
            </TooltipTrigger>
            <TooltipPortal v-if="collapsed && !sidebarTransitioning && openTooltipKey === item.path">
              <TooltipContent class="app-tooltip" side="right" :side-offset="9">{{ item.label }}</TooltipContent>
            </TooltipPortal>
          </TooltipRoot>

          <template v-if="session.sidebarApps.length > 0">
            <div class="sidebar-divider" aria-hidden="true"></div>
            <div class="sidebar-section-head">
              <span class="sidebar-section-label">业务应用</span>
              <button
                v-if="!collapsed"
                class="sidebar-all-apps-link"
                :class="{ 'sidebar-all-apps-link--active': route.path === '/apps' }"
                type="button"
                @click="navigate('/apps')"
              >
                全部 ({{ session.sidebarApps.length }})
              </button>
            </div>

            <!-- Collapsed shortcut for App Directory -->
            <TooltipRoot v-if="collapsed" :open="openTooltipKey === '/apps'" @update:open="updateTooltip('/apps', $event)">
              <TooltipTrigger as-child>
                <button
                  class="nav-item"
                  :class="{ 'nav-item--active': route.path === '/apps' }"
                  type="button"
                  aria-label="应用中心"
                  @click="navigate('/apps')"
                >
                  <LayoutGrid class="nav-item__icon" :size="19" aria-hidden="true" />
                  <span>应用中心</span>
                </button>
              </TooltipTrigger>
              <TooltipPortal v-if="collapsed && !sidebarTransitioning && openTooltipKey === '/apps'">
                <TooltipContent class="app-tooltip" side="right" :side-offset="9">应用中心 ({{ session.sidebarApps.length }})</TooltipContent>
              </TooltipPortal>
            </TooltipRoot>

            <!-- Pinned favorite apps -->
            <template v-if="pinnedApps.length > 0">
              <div v-if="!collapsed" class="sidebar-sublabel">常用置顶</div>
              <TooltipRoot
                v-for="appItem in pinnedApps"
                :key="`pin-${appItem.definitionId}`"
                :open="openTooltipKey === `/apps/${appItem.definitionId}`"
                @update:open="updateTooltip(`/apps/${appItem.definitionId}`, $event)"
              >
                <TooltipTrigger as-child>
                  <div class="nav-app-row">
                    <button
                      class="nav-item nav-item--app"
                      :class="{ 'nav-item--active': route.path === `/apps/${appItem.definitionId}` }"
                      type="button"
                      :aria-label="appItem.title"
                      @click="navigate(`/apps/${appItem.definitionId}`)"
                    >
                      <component :is="resolveAppIcon(appItem.icon)" class="nav-item__icon nav-item__icon--visible" :size="17" aria-hidden="true" />
                      <span>{{ appItem.title }}</span>
                      <span
                        v-if="!session.isAllCustomers && (appItem.status !== 'ACTIVE' || !appItem.configurationComplete)"
                        class="nav-item__dot"
                        title="此应用尚需配置或准备"
                        aria-hidden="true"
                      ></span>
                    </button>
                    <button
                      v-if="!collapsed"
                      type="button"
                      class="nav-pin-toggle nav-pin-toggle--pinned"
                      title="取消置顶"
                      :aria-label="`取消置顶 ${appItem.title}`"
                      @click.stop="togglePin(appItem.definitionId)"
                    >
                      <Star :size="13" aria-hidden="true" />
                    </button>
                  </div>
                </TooltipTrigger>
                <TooltipPortal v-if="collapsed && !sidebarTransitioning && openTooltipKey === `/apps/${appItem.definitionId}`">
                  <TooltipContent class="app-tooltip" side="right" :side-offset="9">{{ appItem.title }}</TooltipContent>
                </TooltipPortal>
              </TooltipRoot>
            </template>

            <!-- Grouped collapsible apps when 2+ groups or >5 apps -->
            <template v-if="shouldGroupApps && !collapsed">
              <div v-for="bucket in unpinnedGroups" :key="bucket.group" class="sidebar-group">
                <button
                  type="button"
                  class="sidebar-group-toggle"
                  :aria-expanded="!isGroupCollapsed(bucket.group)"
                  @click="toggleGroup(bucket.group)"
                >
                  <component :is="isGroupCollapsed(bucket.group) ? ChevronRight : ChevronDown" :size="13" aria-hidden="true" />
                  <span>{{ bucket.group }}</span>
                  <em>{{ bucket.items.length }}</em>
                </button>
                <div v-if="!isGroupCollapsed(bucket.group)" class="sidebar-group-items">
                  <div v-for="appItem in bucket.items" :key="appItem.definitionId" class="nav-app-row">
                    <button
                      class="nav-item nav-item--app"
                      :class="{ 'nav-item--active': route.path === `/apps/${appItem.definitionId}` }"
                      type="button"
                      :aria-label="appItem.title"
                      @click="navigate(`/apps/${appItem.definitionId}`)"
                    >
                      <component :is="resolveAppIcon(appItem.icon)" class="nav-item__icon nav-item__icon--visible" :size="17" aria-hidden="true" />
                      <span>{{ appItem.title }}</span>
                      <span
                        v-if="!session.isAllCustomers && (appItem.status !== 'ACTIVE' || !appItem.configurationComplete)"
                        class="nav-item__dot"
                        title="此应用尚需配置或准备"
                        aria-hidden="true"
                      ></span>
                    </button>
                    <button
                      type="button"
                      class="nav-pin-toggle"
                      title="置顶到常用区"
                      :aria-label="`置顶 ${appItem.title}`"
                      @click.stop="togglePin(appItem.definitionId)"
                    >
                      <Star :size="13" aria-hidden="true" />
                    </button>
                  </div>
                </div>
              </div>
            </template>

            <!-- Flat list when <=5 single-group apps OR sidebar is collapsed -->
            <template v-else>
              <TooltipRoot
                v-for="appItem in unpinnedApps"
                :key="appItem.definitionId"
                :open="openTooltipKey === `/apps/${appItem.definitionId}`"
                @update:open="updateTooltip(`/apps/${appItem.definitionId}`, $event)"
              >
                <TooltipTrigger as-child>
                  <div class="nav-app-row">
                    <button
                      class="nav-item nav-item--app"
                      :class="{ 'nav-item--active': route.path === `/apps/${appItem.definitionId}` }"
                      type="button"
                      :aria-label="appItem.title"
                      @click="navigate(`/apps/${appItem.definitionId}`)"
                    >
                      <component :is="resolveAppIcon(appItem.icon)" class="nav-item__icon nav-item__icon--visible" :size="17" aria-hidden="true" />
                      <span>{{ appItem.title }}</span>
                      <span
                        v-if="!session.isAllCustomers && (appItem.status !== 'ACTIVE' || !appItem.configurationComplete)"
                        class="nav-item__dot"
                        title="此应用尚需配置或准备"
                        aria-hidden="true"
                      ></span>
                    </button>
                    <button
                      v-if="!collapsed"
                      type="button"
                      class="nav-pin-toggle"
                      title="置顶到常用区"
                      :aria-label="`置顶 ${appItem.title}`"
                      @click.stop="togglePin(appItem.definitionId)"
                    >
                      <Star :size="13" aria-hidden="true" />
                    </button>
                  </div>
                </TooltipTrigger>
                <TooltipPortal v-if="collapsed && !sidebarTransitioning && openTooltipKey === `/apps/${appItem.definitionId}`">
                  <TooltipContent class="app-tooltip" side="right" :side-offset="9">{{ appItem.title }}</TooltipContent>
                </TooltipPortal>
              </TooltipRoot>
            </template>
          </template>
        </nav>

        <TooltipRoot :open="openTooltipKey === '__collapse__'" @update:open="updateTooltip('__collapse__', $event)">
          <TooltipTrigger as-child>
            <button
              class="sidebar-collapse-button"
              type="button"
              :aria-label="collapsed ? '展开侧栏' : '收起侧栏'"
              :aria-expanded="!collapsed"
              @click="toggleSidebar"
            >
              <MorphIcon :icon="collapsed ? PanelLeftOpen : PanelLeftClose" :size="18" reduced-motion="user" aria-hidden="true" />
              <span>{{ collapsed ? '展开侧栏' : '收起侧栏' }}</span>
            </button>
          </TooltipTrigger>
          <TooltipPortal v-if="collapsed && !sidebarTransitioning && openTooltipKey === '__collapse__'">
            <TooltipContent class="app-tooltip" side="right" :side-offset="9">展开侧栏</TooltipContent>
          </TooltipPortal>
        </TooltipRoot>
      </aside>

      <div v-if="mobileNavOpen" class="sidebar-scrim" @click="mobileNavOpen = false"></div>

      <main class="main-area" :class="{ 'main-area--app': route.path.startsWith('/apps/') && route.path !== '/apps' }">
        <div v-if="insecure" class="security-banner">当前是局域网 HTTP 模式。对公网开放前必须接入 HTTPS。</div>
        <header class="topbar">
          <div class="topbar-left">
            <button class="mobile-menu" type="button" aria-label="打开导航" @click="mobileNavOpen = true">☰</button>
            <div class="customer-switcher">
              <span>当前客户</span>
              <SearchCombobox
                :model-value="session.selectedCustomerScopeValue"
                :options="customerOptions"
                :disabled="session.customers.length === 0"
                :placeholder="session.customers.length ? '选择客户' : '暂无可用客户'"
                search-placeholder="搜索客户…"
                appearance="toolbar"
                @update:model-value="session.selectCustomer"
              />
            </div>
            <button
              type="button"
              class="quick-jump-trigger"
              title="快捷跳转应用、菜单或客户 (Ctrl + K)"
              @click="paletteOpen = true"
            >
              <Search :size="14" aria-hidden="true" />
              <span>快捷跳转</span>
              <kbd>Ctrl K</kbd>
            </button>
          </div>
          <div class="profile-menu">
            <div class="avatar">{{ session.user?.displayName.slice(0, 1) }}</div>
            <div class="profile-copy">
              <strong>{{ session.user?.displayName }}</strong>
              <span>{{ session.isAdmin ? '系统管理员' : '业务操作员' }}</span>
            </div>
            <button class="text-button" type="button" @click="signOut">退出</button>
          </div>
        </header>
        <div class="page-frame" :class="{ 'page-frame--app': route.path.startsWith('/apps/') && route.path !== '/apps' }">
          <RouterView v-slot="{ Component, route: currentRoute }">
            <Transition name="page" mode="out-in">
              <component :is="Component" :key="currentRoute.path" />
            </Transition>
          </RouterView>
        </div>
      </main>
    </div>

    <CommandPalette :open="paletteOpen" :nav-items="navItems" @close="paletteOpen = false" />
  </TooltipProvider>
</template>
