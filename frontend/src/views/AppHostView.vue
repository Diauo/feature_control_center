<script setup lang="ts">
import { Printer, RefreshCw, Settings2 } from '@lucide/vue'
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'

import { ApiError, apiRequest } from '@/lib/api'
import { resolveAppIcon } from '@/lib/appIcons'
import { notify } from '@/lib/notify'
import { useSessionStore } from '@/stores/session'
import type { ResolvedMiniApp } from '@/types'

const route = useRoute()
const router = useRouter()
const session = useSessionStore()

interface HostAction {
  id: string
  label: string
  icon?: string
  title?: string
}

const resolved = ref<ResolvedMiniApp | null>(null)
const loading = ref(false)
const error = ref('')
const errorCode = ref('')
const reloadNonce = ref(0)
const versionOutdated = ref(false)
const hostActions = ref<HostAction[]>([])
const iframeRef = ref<HTMLIFrameElement | null>(null)
let requestSequence = 0

const definitionId = computed(() => String(route.params.definitionId ?? ''))
const iframeSrc = computed(() => {
  if (!resolved.value?.installed || !resolved.value.ready || !resolved.value.entryUrl) return ''
  const separator = resolved.value.entryUrl.includes('?') ? '&' : '?'
  return `${resolved.value.entryUrl}${separator}_v=${reloadNonce.value}`
})

const unavailableReason = computed(() => {
  const item = resolved.value
  if (!item || !item.installed || item.ready) return ''
  if (!item.isEnabled) return '该客户的应用当前已停用，请先在功能管理中重新启用。'
  if (item.status === 'PREPARING') return '功能依赖环境正在准备中，完成后刷新即可使用。'
  if (item.status === 'DEPENDENCY_FAILED') return '功能依赖准备失败，请管理员在功能管理中检查并重试。'
  if (item.status === 'WAITING_DATA_SOURCE') return '此应用需要先上传数据源文件，请前往工作台上传后再进入。'
  if (!item.configurationComplete) return '此应用仍有必填配置未完成，请管理员在功能管理中补全配置。'
  return '此应用当前暂不可用，请检查功能状态。'
})

async function load(): Promise<void> {
  const targetDefinition = definitionId.value
  hostActions.value = []
  if (!targetDefinition || session.isAllCustomers || !session.currentCustomerId) {
    resolved.value = null
    error.value = ''
    errorCode.value = ''
    loading.value = false
    return
  }
  const sequence = ++requestSequence
  loading.value = true
  error.value = ''
  errorCode.value = ''
  versionOutdated.value = false
  try {
    const query = new URLSearchParams({ customerId: session.currentCustomerId })
    const result = await apiRequest<ResolvedMiniApp>(`/api/apps/resolve/${encodeURIComponent(targetDefinition)}?${query}`)
    if (sequence !== requestSequence) return
    resolved.value = result
  } catch (reason) {
    if (sequence !== requestSequence) return
    resolved.value = null
    if (reason instanceof ApiError) {
      error.value = reason.message
      errorCode.value = reason.code
    } else {
      error.value = '应用加载失败，请稍后重试'
      errorCode.value = 'LOAD_FAILED'
    }
  } finally {
    if (sequence === requestSequence) loading.value = false
  }
}

function reloadFrame(): void {
  versionOutdated.value = false
  hostActions.value = []
  reloadNonce.value += 1
  void session.reloadSidebarApps()
  void load()
}

function triggerHostAction(actionId: string): void {
  iframeRef.value?.contentWindow?.postMessage(
    { type: 'fcc:host-action', id: actionId },
    window.location.origin,
  )
}

function printFrame(): void {
  try {
    iframeRef.value?.contentWindow?.focus()
    iframeRef.value?.contentWindow?.print()
  } catch {
    notify.error('无法触发打印', { description: '请直接在应用页面内点击打印。' })
  }
}

function openConfig(): void {
  if (!resolved.value?.customerFeatureId) return
  void router.push({ path: '/admin/features', query: { config: resolved.value.customerFeatureId } })
}

function handleBridgeMessage(event: MessageEvent): void {
  if (event.origin !== window.location.origin) return
  if (!iframeRef.value || event.source !== iframeRef.value.contentWindow) return
  const payload = event.data as Record<string, unknown> | null
  if (!payload || typeof payload !== 'object') return
  if (payload.type === 'fcc:open-palette') {
    window.dispatchEvent(new CustomEvent('fcc:open-palette'))
    return
  }
  if (payload.type === 'fcc:set-host-actions') {
    const raw = Array.isArray(payload.actions) ? payload.actions : []
    hostActions.value = raw
      .slice(0, 4)
      .map((item) => {
        const rec = item && typeof item === 'object' ? (item as Record<string, unknown>) : {}
        return {
          id: String(rec.id ?? '').trim().slice(0, 64),
          label: String(rec.label ?? '').trim().slice(0, 24),
          icon: rec.icon ? String(rec.icon).trim().slice(0, 32) : undefined,
          title: rec.title ? String(rec.title).trim().slice(0, 80) : undefined,
        }
      })
      .filter((item) => item.id && item.label)
    return
  }
  if (payload.type === 'fcc:auth-expired') {
    window.dispatchEvent(new CustomEvent('fcc:auth-expired'))
    return
  }
  if (payload.type === 'fcc:version-changed') {
    const activeVersionId = String(payload.activeVersionId ?? '')
    if (activeVersionId && activeVersionId !== resolved.value?.versionId) {
      versionOutdated.value = true
    }
    return
  }
  if (payload.type === 'fcc:notify') {
    const level = String(payload.level ?? 'info')
    const title = String(payload.title ?? '')
    const description = payload.description ? String(payload.description) : undefined
    if (!title) return
    if (level === 'success') notify.success(title, { description })
    else if (level === 'error') notify.error(title, { description })
    else if (level === 'warning') notify.warning(title, { description })
    else notify.info(title, { description })
  }
}

onMounted(() => {
  window.addEventListener('message', handleBridgeMessage)
})
onBeforeUnmount(() => {
  window.removeEventListener('message', handleBridgeMessage)
})

watch(
  [definitionId, () => session.currentCustomerId, () => session.customerScopeMode],
  () => {
    void load()
  },
  { immediate: true },
)
</script>

<template>
  <section class="app-host-shell">
    <article v-if="session.customers.length === 0" class="content-card empty-state-card">
      <div class="empty-icon">⊞</div>
      <h2>暂无可访问的客户</h2>
      <p>业务应用按客户隔离运行。当前账号尚未分配客户权限，请联系管理员在用户管理中分配客户后再试。</p>
      <div class="app-customer-pills">
        <button v-if="session.hasMenu('workspace')" class="secondary-button" type="button" @click="router.push('/')">返回工作台</button>
        <button v-if="session.hasMenu('customers')" class="primary-button" type="button" @click="router.push('/admin/customers')">前往客户管理</button>
      </div>
    </article>

    <article v-else-if="session.isAllCustomers || !session.currentCustomerId" class="content-card empty-state-card">
      <div class="empty-icon">⊞</div>
      <h2>请先选择一个具体客户</h2>
      <p>业务应用的数据、密钥与存储按客户完全隔离。请在左上角选择客户，或直接点击下方客户进入：</p>
      <div class="app-customer-pills">
        <button
          v-for="customer in session.customers"
          :key="customer.id"
          class="secondary-button"
          type="button"
          @click="session.selectCustomer(customer.id)"
        >
          {{ customer.name }}
        </button>
      </div>
    </article>

    <div v-else-if="loading" class="content-card loading-state">正在载入业务应用…</div>

    <article v-else-if="error" class="content-card empty-state-card">
      <div class="empty-icon">!</div>
      <h2>{{ errorCode === 'APP_PERMISSION_REQUIRED' ? '没有该应用的访问权限' : '应用暂时无法打开' }}</h2>
      <p>{{ error }}</p>
      <div class="app-customer-pills">
        <button v-if="session.hasMenu('workspace')" class="secondary-button" type="button" @click="router.push('/')">返回工作台</button>
        <button class="primary-button" type="button" @click="reloadFrame">重试</button>
      </div>
    </article>

    <article v-else-if="resolved && !resolved.installed" class="content-card empty-state-card">
      <div class="empty-icon">⌘</div>
      <h2>{{ resolved.customerName }} 尚未开通「{{ resolved.definitionName }}」</h2>
      <p>可以在功能管理中将该功能复制给当前客户，或上传对应功能包。</p>
      <div class="app-customer-pills">
        <button v-if="session.hasMenu('workspace')" class="secondary-button" type="button" @click="router.push('/')">返回工作台</button>
        <button v-if="session.hasMenu('feature_admin')" class="primary-button" type="button" @click="router.push('/admin/features')">前往功能管理</button>
      </div>
    </article>

    <article v-else-if="resolved && !resolved.ready" class="content-card empty-state-card">
      <div class="empty-icon">⚙</div>
      <h2>{{ resolved.title }} 尚未就绪</h2>
      <p>{{ unavailableReason }}</p>
      <div class="app-customer-pills">
        <button class="secondary-button" type="button" @click="reloadFrame">刷新状态</button>
        <button v-if="session.hasMenu('feature_admin')" class="primary-button" type="button" @click="openConfig">前往配置管理</button>
        <button v-else-if="session.hasMenu('workspace')" class="primary-button" type="button" @click="router.push('/')">返回工作台</button>
      </div>
    </article>

    <div v-else-if="resolved && resolved.ready" class="app-host-frame">
      <header class="app-host-bar">
        <div class="app-host-bar__title">
          <span class="app-host-bar__icon">
            <component :is="resolveAppIcon(resolved.icon)" :size="18" aria-hidden="true" />
          </span>
          <div>
            <h1>{{ resolved.title }}</h1>
            <small>{{ resolved.customerName }} · 代码版本 {{ resolved.versionNumber }}</small>
          </div>
        </div>
        <div class="app-host-bar__actions">
          <button
            v-for="action in hostActions"
            :key="action.id"
            class="secondary-button secondary-button--compact"
            type="button"
            :title="action.title || action.label"
            @click="triggerHostAction(action.id)"
          >
            <component :is="resolveAppIcon(action.icon)" v-if="action.icon" :size="15" aria-hidden="true" />
            {{ action.label }}
          </button>
          <button v-if="session.hasMenu('feature_admin')" class="secondary-button secondary-button--compact" type="button" @click="openConfig">
            <Settings2 :size="15" aria-hidden="true" /> 配置
          </button>
          <button class="secondary-button secondary-button--compact" type="button" @click="printFrame">
            <Printer :size="15" aria-hidden="true" /> 打印
          </button>
          <button class="secondary-button secondary-button--compact" type="button" @click="reloadFrame">
            <RefreshCw :size="15" aria-hidden="true" /> 刷新
          </button>
        </div>
      </header>
      <div v-if="versionOutdated" class="app-version-banner" role="status">
        <span>该应用已发布并切换到新版本，当前页面仍显示旧版界面。</span>
        <button class="primary-button primary-button--compact" type="button" @click="reloadFrame">立即刷新到新版</button>
      </div>
      <iframe
        ref="iframeRef"
        class="app-host-iframe"
        :src="iframeSrc"
        :title="resolved.title"
        sandbox="allow-scripts allow-same-origin allow-forms allow-downloads allow-modals allow-popups"
      ></iframe>
    </div>
  </section>
</template>
