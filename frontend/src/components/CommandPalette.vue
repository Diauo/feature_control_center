<script setup lang="ts">
import { Building2, CornerDownLeft, LayoutGrid, Search, Star } from '@lucide/vue'
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'

import { resolveAppIcon } from '@/lib/appIcons'
import { useAppPreferences } from '@/lib/appPreferences'
import { useSessionStore } from '@/stores/session'

interface NavOption {
  label: string
  path: string
  icon: unknown
}

interface PaletteItem {
  id: string
  kind: 'app' | 'nav' | 'customer'
  title: string
  subtitle: string
  badge?: string
  pinned?: boolean
  icon?: unknown
  appIcon?: string
  run: () => void
}

const props = defineProps<{
  open: boolean
  navItems: readonly NavOption[]
}>()
const emit = defineEmits<{ close: [] }>()

const session = useSessionStore()
const router = useRouter()
const { isPinned } = useAppPreferences()

const query = ref('')
const selectedIndex = ref(0)
const inputRef = ref<HTMLInputElement | null>(null)

const allItems = computed<PaletteItem[]>(() => {
  const list: PaletteItem[] = []
  const sortedApps = [...session.sidebarApps].sort((a, b) => {
    const pinDiff = Number(isPinned(b.definitionId)) - Number(isPinned(a.definitionId))
    if (pinDiff !== 0) return pinDiff
    return a.order - b.order || a.title.localeCompare(b.title, 'zh-CN')
  })
  for (const app of sortedApps) {
    list.push({
      id: `app:${app.definitionId}`,
      kind: 'app',
      title: app.title,
      subtitle: [app.group || '业务应用', app.key || '', app.description].filter(Boolean).join(' · '),
      badge: app.group || '业务应用',
      pinned: isPinned(app.definitionId),
      appIcon: app.icon,
      run: () => {
        void router.push(`/apps/${app.definitionId}`)
      },
    })
  }
  if (session.sidebarApps.length > 0) {
    list.push({
      id: 'nav:/apps',
      kind: 'nav',
      title: '应用中心（全部业务应用）',
      subtitle: `浏览与置顶当前授权的 ${session.sidebarApps.length} 个业务应用`,
      badge: '导航',
      icon: LayoutGrid,
      run: () => {
        void router.push('/apps')
      },
    })
  }
  for (const nav of props.navItems) {
    list.push({
      id: `nav:${nav.path}`,
      kind: 'nav',
      title: nav.label,
      subtitle: nav.path,
      badge: '菜单',
      icon: nav.icon,
      run: () => {
        void router.push(nav.path)
      },
    })
  }
  if (session.customers.length > 1) {
    list.push({
      id: 'customer:__all__',
      kind: 'customer',
      title: '切换到：全部客户',
      subtitle: `查看有权访问的 ${session.customers.length} 个客户`,
      badge: '客户',
      icon: Building2,
      run: () => {
        session.selectCustomer('__all__')
      },
    })
  }
  for (const cust of session.customers) {
    list.push({
      id: `customer:${cust.id}`,
      kind: 'customer',
      title: `切换到客户：${cust.name}`,
      subtitle: cust.description || '切换当前工作客户上下文',
      badge: session.currentCustomerId === cust.id && !session.isAllCustomers ? '当前' : '客户',
      icon: Building2,
      run: () => {
        session.selectCustomer(cust.id)
      },
    })
  }
  return list
})

const filtered = computed(() => {
  const q = query.value.trim().toLowerCase()
  if (!q) return allItems.value.slice(0, 14)
  return allItems.value
    .filter((item) => `${item.title} ${item.subtitle} ${item.badge ?? ''}`.toLowerCase().includes(q))
    .slice(0, 16)
})

watch(
  () => props.open,
  (isOpen) => {
    if (isOpen) {
      query.value = ''
      selectedIndex.value = 0
      void nextTick(() => {
        inputRef.value?.focus()
        inputRef.value?.select()
      })
    }
  },
)

watch(filtered, () => {
  selectedIndex.value = 0
})

function execute(item: PaletteItem | undefined): void {
  if (!item) return
  emit('close')
  item.run()
}

function handleKeydown(event: KeyboardEvent): void {
  if (!props.open) return
  if (event.key === 'Escape') {
    event.preventDefault()
    emit('close')
    return
  }
  if (event.key === 'ArrowDown') {
    event.preventDefault()
    if (filtered.value.length > 0) {
      selectedIndex.value = (selectedIndex.value + 1) % filtered.value.length
    }
    return
  }
  if (event.key === 'ArrowUp') {
    event.preventDefault()
    if (filtered.value.length > 0) {
      selectedIndex.value = (selectedIndex.value - 1 + filtered.value.length) % filtered.value.length
    }
    return
  }
  if (event.key === 'Enter') {
    event.preventDefault()
    execute(filtered.value[selectedIndex.value])
  }
}

onMounted(() => window.addEventListener('keydown', handleKeydown))
onBeforeUnmount(() => window.removeEventListener('keydown', handleKeydown))
</script>

<template>
  <Teleport to="body">
    <div v-if="open" class="palette-backdrop" role="dialog" aria-modal="true" aria-label="快捷跳转" @click.self="emit('close')">
      <div class="palette-card">
        <div class="palette-input-row">
          <Search :size="17" class="palette-search-icon" aria-hidden="true" />
          <input
            ref="inputRef"
            v-model="query"
            type="search"
            class="palette-input"
            placeholder="搜索业务应用、平台页面或切换客户…"
            autocomplete="off"
          />
          <kbd class="palette-kbd">ESC</kbd>
        </div>

        <div class="palette-list" role="listbox">
          <div v-if="filtered.length === 0" class="palette-empty">未找到匹配的应用、页面或客户</div>
          <button
            v-for="(item, idx) in filtered"
            :key="item.id"
            type="button"
            role="option"
            :aria-selected="idx === selectedIndex"
            class="palette-item"
            :class="{ 'palette-item--active': idx === selectedIndex }"
            @mouseenter="selectedIndex = idx"
            @click="execute(item)"
          >
            <span class="palette-item__icon">
              <component :is="item.appIcon ? resolveAppIcon(item.appIcon) : item.icon" :size="17" aria-hidden="true" />
            </span>
            <span class="palette-item__copy">
              <strong>
                {{ item.title }}
                <Star v-if="item.pinned" :size="12" class="palette-pin-icon" aria-hidden="true" />
              </strong>
              <small>{{ item.subtitle }}</small>
            </span>
            <span v-if="item.badge" class="palette-item__badge">{{ item.badge }}</span>
            <CornerDownLeft v-if="idx === selectedIndex" :size="14" class="palette-enter-icon" aria-hidden="true" />
          </button>
        </div>

        <footer class="palette-foot">
          <span>↑↓ 选择 · Enter 打开 · ESC 关闭</span>
          <span>随时按 Ctrl + K 呼出</span>
        </footer>
      </div>
    </div>
  </Teleport>
</template>
