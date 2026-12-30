<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'

import FeatureConfigDrawer from '@/components/FeatureConfigDrawer.vue'
import ModalDialog from '@/components/ModalDialog.vue'
import PaginationBar from '@/components/PaginationBar.vue'
import { ApiError, apiRequest, downloadFile } from '@/lib/api'
import { featurePackageExtensions, uploadFeaturePackage } from '@/lib/featurePackages'
import { notify } from '@/lib/notify'
import { useSessionStore } from '@/stores/session'
import type { Customer, CustomerFeature, FeatureDefinition, FeatureVersion, Paginated, Pagination } from '@/types'

interface CopyResult {
  customerId: string
  status: 'COPIED' | 'SKIPPED_EXISTS' | 'FAILED'
  customerFeatureId: string | null
  message: string
  errorCode?: string
}

type DangerAction =
  | { kind: 'remove_customer_feature'; feature: CustomerFeature }
  | { kind: 'delete_version'; definition: FeatureDefinition; version: FeatureVersion }
  | { kind: 'delete_definition'; definition: FeatureDefinition }

const session = useSessionStore()
const router = useRouter()
const route = useRoute()
const definitions = ref<FeatureDefinition[]>([])
const customerFeatures = ref<CustomerFeature[]>([])
const customers = ref<Customer[]>([])
const packageFile = ref<File | null>(null)
const fileInputRef = ref<HTMLInputElement | null>(null)
const activateAfterUpload = ref(false)
const loading = ref(true)
const busy = ref(false)
const runningId = ref<string | null>(null)
const error = ref('')
const reauthOpen = ref(false)
const reauthPassword = ref('')
const reauthError = ref('')
const copyOpen = ref(false)
const copySource = ref<CustomerFeature | null>(null)
const copyTargetIds = ref<string[]>([])
const copyResults = ref<CopyResult[]>([])
const configFeature = ref<{ id: string; name: string } | null>(null)
const dangerAction = ref<DangerAction | null>(null)
const dangerBusy = ref(false)
const dangerPassword = ref('')
const dangerError = ref('')
const scopeTab = ref<'installed' | 'library'>('installed')
const installedCount = ref(0)
const libraryCount = ref(0)
const search = ref('')
const kindFilter = ref('')
const groupFilter = ref('')
const availableGroups = ref<string[]>([])
const hasActiveFilter = computed(() => Boolean(search.value.trim() || kindFilter.value || groupFilter.value))

const visibleDefinitions = computed(() => definitions.value)

const dangerTitle = computed(() => {
  const action = dangerAction.value
  if (!action) return ''
  if (action.kind === 'remove_customer_feature') return '从当前客户移除功能'
  if (action.kind === 'delete_version') return '删除单个代码版本'
  return '彻底清理废弃功能'
})

const dangerDescription = computed(() => {
  const action = dangerAction.value
  if (!action) return ''
  if (action.kind === 'remove_customer_feature') {
    return '仅移除当前客户的该功能登记（清除当前客户的配置、数据源、私有存储和定时任务）；不影响其他客户，也不删除平台功能库中的代码版本。'
  }
  if (action.kind === 'delete_version') {
    return '仅删除所选的这一个未在使用且无运行记录的历史代码版本，功能定义与其他版本不受影响。'
  }
  return '彻底删除该废弃功能定义及其下全部代码版本与静态资源。删除后不可恢复。'
})

const allowedFormats = ref<string[]>(['zip'])
const uploadExtensions = computed(() => featurePackageExtensions(allowedFormats.value))
const uploadAccept = computed(() => uploadExtensions.value.join(','))
const uploadFormatLabel = computed(() => uploadExtensions.value.join('、'))
let pending: (() => Promise<void>) | null = null
let refreshTimer: number | null = null
let loadSequence = 0
let customerFeatureSequence = 0
const pagination = ref<Pagination>({ page: 1, pageSize: 20, total: 0, totalPages: 1 })

onMounted(async () => {
  await load()
  refreshTimer = window.setInterval(() => {
    if (definitions.value.some((definition) => definition.versions.some((version) => version.status === 'PREPARING'))) {
      void refreshPreparing()
    }
  }, 2000)
})
onBeforeUnmount(() => { if (refreshTimer !== null) window.clearInterval(refreshTimer) })
watch([() => session.currentCustomerId, () => session.customerScopeMode], () => {
  copyOpen.value = false
  scopeTab.value = 'installed'
  pagination.value.page = 1
  void load()
})

function buildDefinitionQuery(page: number, pageSize: number): URLSearchParams {
  const defQuery = new URLSearchParams({
    page: String(page),
    pageSize: String(pageSize),
  })
  if (search.value.trim()) defQuery.set('search', search.value.trim())
  if (kindFilter.value) defQuery.set('kind', kindFilter.value)
  if (groupFilter.value) defQuery.set('group', groupFilter.value)
  if (!session.isAllCustomers && session.currentCustomerId) {
    defQuery.set('customerId', session.currentCustomerId)
    defQuery.set('membership', scopeTab.value === 'installed' ? 'installed' : 'available')
  }
  return defQuery
}

async function load(): Promise<void> {
  const sequence = ++loadSequence
  loading.value = true
  error.value = ''
  try {
    const defQuery = buildDefinitionQuery(pagination.value.page, pagination.value.pageSize)
    const [definitionResult, customerResult, settingResult] = await Promise.all([
      apiRequest<Paginated<FeatureDefinition> & { counts?: { installed: number; available: number } }>(
        `/api/admin/feature-definitions?${defQuery}`,
      ),
      apiRequest<{ items: Customer[] }>('/api/customers'),
      apiRequest<{ values: Record<string, unknown> }>('/api/admin/settings'),
    ])
    if (sequence !== loadSequence) return
    definitions.value = definitionResult.items
    availableGroups.value = definitionResult.groups ?? []
    installedCount.value = definitionResult.counts?.installed ?? 0
    libraryCount.value = definitionResult.counts?.available ?? 0
    pagination.value = definitionResult.pagination
    customers.value = customerResult.items
    allowedFormats.value = Array.isArray(settingResult.values['feature.allowed_package_formats'])
      ? settingResult.values['feature.allowed_package_formats'].map(String)
      : ['zip']
    await loadCustomerFeatures()
  } catch (reason) { if (sequence === loadSequence) error.value = message(reason, '功能版本加载失败') }
  finally { if (sequence === loadSequence) loading.value = false }
}

async function loadCustomerFeatures(): Promise<void> {
  const customerId = session.currentCustomerId
  const allCustomers = session.isAllCustomers
  const sequence = ++customerFeatureSequence
  customerFeatures.value = []
  if (!customerId || allCustomers) { customerFeatures.value = []; return }
  const result = await apiRequest<{ items: CustomerFeature[] }>(`/api/customers/${encodeURIComponent(customerId)}/features`)
  if (sequence === customerFeatureSequence && !session.isAllCustomers && session.currentCustomerId === customerId) {
    customerFeatures.value = result.items
    const requested = typeof route.query.config === 'string' ? route.query.config : ''
    if (requested) {
      const match = result.items.find((item) => item.id === requested)
      if (match) configFeature.value = { id: match.id, name: `${match.customerName} · ${match.name}` }
    }
  }
}

async function refreshPreparing(): Promise<void> {
  try {
    const page = pagination.value.page
    const pageSize = pagination.value.pageSize
    const defQuery = buildDefinitionQuery(page, pageSize)
    const result = await apiRequest<Paginated<FeatureDefinition> & { counts?: { installed: number; available: number } }>(
      `/api/admin/feature-definitions?${defQuery}`,
    )
    if (pagination.value.page !== page || pagination.value.pageSize !== pageSize) return
    definitions.value = result.items
    availableGroups.value = result.groups ?? []
    if (result.counts) {
      installedCount.value = result.counts.installed
      libraryCount.value = result.counts.available
    }
    pagination.value = result.pagination
    await loadCustomerFeatures()
    void session.reloadSidebarApps()
  } catch (reason) { error.value = message(reason, '依赖状态刷新失败') }
}

function switchScopeTab(nextTab: 'installed' | 'library'): void {
  if (scopeTab.value === nextTab) return
  scopeTab.value = nextTab
  pagination.value.page = 1
  void load()
}

function onPackage(event: Event): void {
  packageFile.value = (event.target as HTMLInputElement).files?.[0] ?? null
}

async function upload(): Promise<void> {
  if (!packageFile.value || !session.currentCustomerId || session.isAllCustomers) return
  await sensitive(async () => {
    busy.value = true
    try {
      const uploadResult = await uploadFeaturePackage(session.currentCustomerId!, packageFile.value!, {
        activateImmediately: activateAfterUpload.value,
      })
      const uploadedName = packageFile.value!.name
      packageFile.value = null
      if (fileInputRef.value) fileInputRef.value.value = ''
      scopeTab.value = 'installed'
      await load()
      void session.reloadSidebarApps()
      const verNum = uploadResult?.version?.versionNumber
      const verLabel = verNum ? `代码版本 ${verNum}` : uploadedName
      if (uploadResult?.restored) {
        notify.success('功能已恢复', { description: `${uploadedName} · 此前移除的登记已恢复，历史运行记录延续` })
      } else if (uploadResult?.activatedForCustomer) {
        if (uploadResult?.version?.status === 'PREPARING') {
          notify.success('功能包已登记', { description: `${uploadedName}（${verLabel}）正在准备隔离依赖环境` })
        } else {
          notify.success('功能包已登记并已启用', { description: `${uploadedName} · ${verLabel} 已用于当前客户` })
        }
      } else if (uploadResult?.activationNotice) {
        notify.warning('新版本已登记，暂未自动切换', { description: `${verLabel} · ${uploadResult.activationNotice}` })
      } else if (uploadResult?.version?.status === 'PREPARING') {
        notify.success('新版本已登记', { description: `${verLabel} 正在后台准备依赖环境，就绪后请点击「用于当前客户」切换` })
      } else {
        notify.info('新版本已登记（当前客户仍在使用旧版本）', {
          description: `${verLabel} 已就绪，请点击下方「用于当前客户」或顶部一键切换按钮生效。`,
        })
      }
    } finally { busy.value = false }
  })
}

async function retry(version: FeatureVersion): Promise<void> {
  await sensitive(async () => {
    busy.value = true
    try {
      await apiRequest(`/api/admin/feature-versions/${version.id}/prepare`, { method: 'POST' })
      await load()
      void session.reloadSidebarApps()
      notify.success('依赖准备已重新提交', { description: `代码版本 ${version.versionNumber}` })
    }
    finally { busy.value = false }
  })
}

async function startRun(definitionId: string): Promise<void> {
  const feature = currentCustomerFeature(definitionId)
  if (!feature || feature.status !== 'ACTIVE' || !feature.configurationComplete) return
  runningId.value = feature.id
  error.value = ''
  try {
    const result = await apiRequest<{ run: { requestId: string } }>(`/api/customer-features/${feature.id}/runs`, { method: 'POST' })
    notify.success('任务已提交', { description: `${feature.customerName} · 正在打开实时日志` })
    await router.push(`/runs/${result.run.requestId}`)
  } catch (reason) {
    error.value = message(reason, '任务创建失败')
    notify.error('任务提交失败', { description: error.value })
  } finally {
    runningId.value = null
  }
}

async function downloadDefaultDataSource(version: FeatureVersion): Promise<void> {
  error.value = ''
  try {
    await downloadFile(`/api/admin/feature-versions/${version.id}/default-data-source/download`)
    notify.success('默认数据源已开始下载', { description: version.defaultDataSource?.filename ?? `代码版本 ${version.versionNumber}` })
  } catch (reason) {
    error.value = message(reason, '默认数据源下载失败')
    notify.error('默认数据源下载失败', { description: error.value })
  }
}

async function activate(definition: FeatureDefinition, version: FeatureVersion): Promise<void> {
  const feature = customerFeatures.value.find((item) => item.definitionId === definition.id)
  if (!feature) { error.value = '当前客户尚未开通这个功能，请先点击「为当前客户开通」。'; return }
  await sensitive(async () => {
    busy.value = true
    try {
      await apiRequest(`/api/admin/customer-features/${feature.id}/activate-version`, {
        method: 'POST', body: JSON.stringify({ versionId: version.id, useDefaultDataSource: false }),
      })
      await load()
      void session.reloadSidebarApps()
      notify.success('功能版本已切换', { description: `${definition.name} · 代码版本 ${version.versionNumber}` })
    } finally { busy.value = false }
  })
}

async function toggleEnabled(definition: FeatureDefinition): Promise<void> {
  const feature = currentCustomerFeature(definition.id)
  if (!feature) return
  const nextEnabled = !feature.isEnabled
  await sensitive(async () => {
    busy.value = true
    try {
      await apiRequest(`/api/admin/customer-features/${feature.id}`, {
        method: 'PATCH',
        body: JSON.stringify({ isEnabled: nextEnabled }),
      })
      await loadCustomerFeatures()
      void session.reloadSidebarApps()
      notify.success(nextEnabled ? '功能已重新启用' : '功能已停用（配置与数据均已保留）', {
        description: `${feature.customerName} · ${definition.name}`,
      })
    } finally { busy.value = false }
  })
}

async function installForCurrentCustomer(definition: FeatureDefinition, versionId?: string): Promise<void> {
  if (!session.currentCustomerId || session.isAllCustomers) return
  await sensitive(async () => {
    busy.value = true
    try {
      const result = await apiRequest<{ restored?: boolean }>(`/api/admin/feature-definitions/${definition.id}/install`, {
        method: 'POST',
        body: JSON.stringify({ customerId: session.currentCustomerId, versionId: versionId ?? '' }),
      })
      scopeTab.value = 'installed'
      await load()
      void session.reloadSidebarApps()
      notify.success(result?.restored ? '功能已为当前客户恢复' : '功能已为当前客户开通', {
        description: `${session.currentCustomer?.name ?? ''} · ${definition.name}`,
      })
    } finally { busy.value = false }
  })
}

function openConfig(definition: FeatureDefinition): void {
  const feature = currentCustomerFeature(definition.id)
  if (!feature) return
  configFeature.value = { id: feature.id, name: `${feature.customerName} · ${definition.name}` }
}

function closeConfig(): void {
  configFeature.value = null
  if (typeof route.query.config === 'string' && route.query.config) {
    const nextQuery = { ...route.query }
    delete nextQuery.config
    void router.replace({ path: route.path, query: nextQuery })
  }
}

function openDanger(action: DangerAction): void {
  dangerAction.value = action
  dangerPassword.value = ''
  dangerError.value = ''
}

function closeDanger(): void {
  if (dangerBusy.value) return
  dangerAction.value = null
  dangerPassword.value = ''
  dangerError.value = ''
}

async function confirmDanger(): Promise<void> {
  const action = dangerAction.value
  if (!action) return
  if (!dangerPassword.value) {
    dangerError.value = '请输入当前登录账号的密码'
    return
  }
  dangerBusy.value = true
  dangerError.value = ''
  try {
    await session.reauthenticate(dangerPassword.value)
  } catch (reason) {
    dangerError.value = reason instanceof ApiError ? reason.message : '密码验证失败，请重试'
    dangerBusy.value = false
    return
  }
  try {
    if (action.kind === 'remove_customer_feature') {
      await apiRequest(`/api/admin/customer-features/${action.feature.id}`, { method: 'DELETE' })
      notify.success('已从当前客户移除', {
        description: `${action.feature.customerName} · ${action.feature.name}（代码版本仍保留在「平台功能库」，可随时重新开通）`,
      })
    } else if (action.kind === 'delete_version') {
      const res = await apiRequest<{ definitionRemoved?: boolean }>(
        `/api/admin/feature-versions/${action.version.id}`,
        { method: 'DELETE' },
      )
      notify.success('代码版本已删除', {
        description: res?.definitionRemoved
          ? `${action.definition.name} 的最后一个版本已清理`
          : `${action.definition.name} · 代码版本 ${action.version.versionNumber} 已删除`,
      })
    } else {
      await apiRequest(`/api/admin/feature-definitions/${action.definition.id}`, { method: 'DELETE' })
      notify.success('废弃功能已彻底清理', { description: action.definition.name })
    }
    dangerAction.value = null
    dangerPassword.value = ''
    await load()
    void session.reloadSidebarApps()
  } catch (reason) {
    dangerError.value = reason instanceof ApiError ? reason.message : '操作失败，请稍后重试'
    notify.error('操作失败', { description: dangerError.value })
  } finally {
    dangerBusy.value = false
  }
}

function openCopy(definitionId: string): void {
  const source = customerFeatures.value.find((item) => item.definitionId === definitionId)
  if (!source) return
  copySource.value = source
  copyTargetIds.value = []
  copyResults.value = []
  copyOpen.value = true
}

async function copyFeature(): Promise<void> {
  if (!copySource.value || copyTargetIds.value.length === 0) return
  await sensitive(async () => {
    busy.value = true
    try {
      const result = await apiRequest<{ items: CopyResult[] }>(
        `/api/admin/customer-features/${copySource.value!.id}/copy`,
        { method: 'POST', body: JSON.stringify({ targetCustomerIds: copyTargetIds.value }) },
      )
      copyResults.value = result.items
      const copiedCount = result.items.filter((item) => item.status === 'COPIED').length
      void session.reloadSidebarApps()
      notify.success('快捷复制已完成', { description: `成功复制给 ${copiedCount} 个客户` })
    } finally { busy.value = false }
  })
}

async function sensitive(action: () => Promise<void>): Promise<void> {
  error.value = ''
  try { await action() }
  catch (reason) {
    if (reason instanceof ApiError && reason.code === 'REAUTHENTICATION_REQUIRED') {
      pending = action; reauthPassword.value = ''; reauthError.value = ''; reauthOpen.value = true; return
    }
    error.value = message(reason, '操作失败')
    notify.error('功能操作失败', { description: error.value })
  }
}

async function confirmReauth(): Promise<void> {
  if (!pending) return
  busy.value = true
  try {
    await session.reauthenticate(reauthPassword.value)
    const action = pending; pending = null; reauthOpen.value = false; busy.value = false
    await sensitive(action)
  } catch (reason) { reauthError.value = message(reason, '密码验证失败') }
  finally { busy.value = false }
}

function currentVersion(definitionId: string): string | null {
  return currentCustomerFeature(definitionId)?.versionId ?? null
}
function latestNewerReadyVersion(definition: FeatureDefinition): FeatureVersion | null {
  const feature = currentCustomerFeature(definition.id)
  if (!feature) return null
  const activeVersion = definition.versions.find((v) => v.id === feature.versionId)
  const activeNumber = activeVersion?.versionNumber ?? feature.versionNumber ?? 0
  return (
    definition.versions.find(
      (version) => version.status === 'READY' && version.id !== feature.versionId && version.versionNumber > activeNumber,
    ) ?? null
  )
}
function currentCustomerFeature(definitionId: string): CustomerFeature | null { return customerFeatures.value.find((item) => item.definitionId === definitionId) ?? null }
function openAppPage(definitionId: string): void { void router.push(`/apps/${definitionId}`) }
function onConfigSaved(): void { void loadCustomerFeatures(); void session.reloadSidebarApps() }
function versionCapability(version: FeatureVersion): string {
  if (version.hasApp && version.hasJob === false) return '纯页面应用'
  if (version.hasApp) return '任务 + 页面'
  return '批处理任务'
}
function runDisabledReason(feature: CustomerFeature | null): string | undefined {
  if (!feature) return '当前客户尚未开通这个功能'
  if (!feature.isEnabled) return '该功能已停用，请先点击「启用」'
  if (feature.status !== 'ACTIVE') return '功能依赖或数据源尚未准备完成'
  if (!feature.configurationComplete) return '请先完成必填配置（本页「配置管理」）'
  return undefined
}
function customerName(customerId: string): string { return customers.value.find((item) => item.id === customerId)?.name ?? customerId }
function message(reason: unknown, fallback: string): string { return reason instanceof ApiError ? reason.message : fallback }
function formatDate(value: number): string { return new Intl.DateTimeFormat('zh-CN', { dateStyle: 'medium', timeStyle: 'short' }).format(value * 1000) }
function changePage(page: number, pageSize: number): void { pagination.value = { ...pagination.value, page, pageSize }; void load() }
function applyFilters(): void { pagination.value.page = 1; void load() }
function resetFilters(): void {
  search.value = ''
  kindFilter.value = ''
  groupFilter.value = ''
  pagination.value.page = 1
  void load()
}
</script>

<template>
  <section>
    <div class="page-heading"><div><h1>功能管理</h1><p>静态校验上传归档，支持按版本细粒度清理、无损停用/启用，以及从平台功能库为客户一键开通或恢复。</p></div></div>
    <p v-if="error" class="form-error page-error">{{ error }}</p>
    <p v-if="session.isAllCustomers" class="inline-notice inline-notice--warning">当前正在查看全部客户。登记新版本、切换客户版本、停用或为客户开通前，请先在顶部选择一个具体客户。</p>
    <article class="content-card upload-panel">
      <div>
        <h2>登记新版本</h2>
        <p>归档根目录必须包含 <code>__init__.py</code>；当前允许 {{ uploadFormatLabel }}，可携带 requirements.txt、wheels/ 和默认数据源。</p>
        <label class="upload-auto-activate">
          <input v-model="activateAfterUpload" type="checkbox" :disabled="busy || session.isAllCustomers" />
          <span>上传且就绪后自动用于当前客户</span>
          <small>（若有任务正在运行、需装依赖或数据源不兼容，会自动跳过切换以保障线上安全）</small>
        </label>
      </div>
      <div class="upload-panel__actions"><label class="secondary-button upload-button">{{ packageFile?.name ?? '选择功能包' }}<input ref="fileInputRef" type="file" :accept="uploadAccept" @change="onPackage" /></label><button class="primary-button" type="button" :disabled="busy || !packageFile || !session.currentCustomerId || session.isAllCustomers" :title="session.isAllCustomers ? '上传前请先选择一个具体客户' : undefined" @click="upload">{{ busy ? '正在处理…' : '上传并校验' }}</button></div>
    </article>

    <div v-if="!session.isAllCustomers && !loading && (installedCount > 0 || libraryCount > 0 || hasActiveFilter)" class="feature-scope-tabs" role="tablist">
      <button
        type="button"
        role="tab"
        :aria-selected="scopeTab === 'installed'"
        class="feature-scope-tab"
        :class="{ 'feature-scope-tab--active': scopeTab === 'installed' }"
        @click="switchScopeTab('installed')"
      >
        当前客户已开通 <span>{{ installedCount }}</span>
      </button>
      <button
        type="button"
        role="tab"
        :aria-selected="scopeTab === 'library'"
        class="feature-scope-tab"
        :class="{ 'feature-scope-tab--active': scopeTab === 'library' }"
        @click="switchScopeTab('library')"
      >
        平台功能库（未开通 / 已移除）<span>{{ libraryCount }}</span>
      </button>
    </div>

    <form v-if="!loading && (definitions.length > 0 || installedCount > 0 || libraryCount > 0 || hasActiveFilter)" class="content-card dashboard-filter dashboard-filter--extended" @submit.prevent="applyFilters">
      <label class="field"><span>搜索功能</span><input v-model="search" placeholder="功能名称、英文 key 或业务分组…" /></label>
      <label class="field"><span>形态</span><select v-model="kindFilter" @change="applyFilters"><option value="">全部形态</option><option value="app">包含交互应用</option><option value="job_only">纯批处理任务</option></select></label>
      <label class="field"><span>业务分组</span><select v-model="groupFilter" @change="applyFilters"><option value="">全部分组</option><option v-for="grp in availableGroups" :key="grp" :value="grp">{{ grp }}</option><option value="__ungrouped__">未分组</option></select></label>
      <div class="dashboard-filter__actions">
        <button class="primary-button" type="submit" :disabled="loading">筛选</button>
        <button v-if="hasActiveFilter" class="secondary-button" type="button" :disabled="loading" @click="resetFilters">重置</button>
      </div>
    </form>

    <div v-if="loading" class="content-card loading-state">正在读取版本…</div>
    <article v-else-if="visibleDefinitions.length === 0" class="content-card empty-state-card">
      <div class="empty-icon">{{ hasActiveFilter ? '⌕' : '＋' }}</div>
      <h2>
        {{
          hasActiveFilter
            ? '未找到匹配的功能'
            : scopeTab === 'library' && !session.isAllCustomers
              ? '平台功能库中的功能均已为当前客户开通'
              : '尚未开通任何功能'
        }}
      </h2>
      <p>
        {{
          hasActiveFilter
            ? '可清空搜索词或切换筛选条件重试。'
            : scopeTab === 'installed' && libraryCount > 0 && !session.isAllCustomers
              ? `平台功能库中还有 ${libraryCount} 个已登记功能，可切到「平台功能库」一键开通或恢复，无需重新上传 ZIP。`
              : '首次上传某个功能时，会为当前客户创建独立的配置和默认数据源副本。'
        }}
      </p>
      <button
        v-if="!hasActiveFilter && scopeTab === 'installed' && libraryCount > 0 && !session.isAllCustomers"
        class="secondary-button"
        type="button"
        @click="switchScopeTab('library')"
      >
        查看平台功能库 ({{ libraryCount }})
      </button>
    </article>

    <div v-else class="definition-list">
      <article v-for="definition in visibleDefinitions" :key="definition.id" class="content-card definition-card">
        <header>
          <div class="definition-title-group">
            <div class="definition-badges">
              <span v-if="definition.group" class="group-badge">{{ definition.group }}</span>
              <span v-else class="mono-tag">未分组</span>
              <span v-if="definition.key" class="mono-tag">{{ definition.key }}</span>
              <span v-if="currentCustomerFeature(definition.id) && !currentCustomerFeature(definition.id)!.isEnabled" class="status-pill status-pill--warn">当前客户已停用</span>
              <span v-else-if="!currentCustomerFeature(definition.id) && !session.isAllCustomers" class="status-pill">当前客户未开通</span>
            </div>
            <h2>{{ definition.name }}</h2>
          </div>
          <div class="row-actions">
            <span>{{ definition.versions.length }} 个版本 · {{ definition.activeCustomerCount ?? 0 }} 个客户在用</span>
            <template v-if="currentCustomerFeature(definition.id)">
              <button v-if="currentCustomerFeature(definition.id)?.hasJob !== false" class="secondary-button secondary-button--compact" type="button" :disabled="busy || runningId !== null || Boolean(runDisabledReason(currentCustomerFeature(definition.id)))" :title="runDisabledReason(currentCustomerFeature(definition.id))" @click="startRun(definition.id)">{{ runningId === currentCustomerFeature(definition.id)?.id ? '正在创建…' : '运行功能' }}</button>
              <button v-if="currentCustomerFeature(definition.id)?.hasApp && session.hasApp(definition.id) && currentCustomerFeature(definition.id)?.isEnabled" class="secondary-button secondary-button--compact" type="button" :disabled="busy || runningId !== null" @click="openAppPage(definition.id)">打开页面</button>
              <button class="secondary-button secondary-button--compact" type="button" :disabled="busy || runningId !== null" @click="openConfig(definition)">配置管理</button>
              <button class="secondary-button secondary-button--compact" type="button" :disabled="busy || runningId !== null" :title="currentCustomerFeature(definition.id)?.isEnabled ? '无损停用：保留配置、数据与定时任务，随时可恢复' : '恢复启用该功能'" @click="toggleEnabled(definition)">{{ currentCustomerFeature(definition.id)?.isEnabled ? '停用' : '启用' }}</button>
              <button v-if="currentVersion(definition.id)" class="secondary-button secondary-button--compact" type="button" :disabled="busy || runningId !== null" @click="openCopy(definition.id)">复制给其他客户</button>
              <button class="secondary-button secondary-button--compact secondary-button--danger" type="button" :disabled="busy || runningId !== null" title="仅移除当前客户的功能绑定，不影响其他客户与版本库" @click="openDanger({ kind: 'remove_customer_feature', feature: currentCustomerFeature(definition.id)! })">从当前客户移除</button>
            </template>
            <template v-else>
              <button
                v-if="!session.isAllCustomers"
                class="primary-button primary-button--compact"
                type="button"
                :disabled="busy || !definition.latestReadyVersionId"
                :title="definition.latestReadyVersionId ? '使用最新就绪版本为当前客户开通或恢复' : '暂无已就绪（READY）的版本'"
                @click="installForCurrentCustomer(definition)"
              >
                为当前客户开通
              </button>
              <button
                class="secondary-button secondary-button--compact secondary-button--danger"
                type="button"
                :disabled="busy || !definition.canDeleteDefinition"
                :title="definition.deleteDefinitionBlockedReason ?? '彻底清理此废弃功能及全部代码版本'"
                @click="openDanger({ kind: 'delete_definition', definition })"
              >
                彻底清理功能
              </button>
            </template>
          </div>
        </header>

        <div v-if="latestNewerReadyVersion(definition)" class="version-upgrade-banner">
          <span>当前客户仍在使用 <strong>代码版本 {{ currentCustomerFeature(definition.id)?.versionNumber }}</strong>，发现更新的就绪版本（代码版本 {{ latestNewerReadyVersion(definition)!.versionNumber }}）。</span>
          <button class="primary-button primary-button--compact" type="button" :disabled="busy" @click="activate(definition, latestNewerReadyVersion(definition)!)">
            切换到代码版本 {{ latestNewerReadyVersion(definition)!.versionNumber }}
          </button>
        </div>

        <div class="table-scroll">
          <table>
            <thead>
              <tr>
                <th>版本</th>
                <th>形态</th>
                <th>状态</th>
                <th>使用情况</th>
                <th>包与时间</th>
                <th>数据源</th>
                <th class="align-right">操作</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="version in definition.versions" :key="version.id">
                <td>
                  <strong>代码版本 {{ version.versionNumber }}</strong>
                  <span v-if="currentVersion(definition.id) === version.id" class="block-copy">当前客户正在使用</span>
                </td>
                <td><span class="capability-badge">{{ versionCapability(version) }}</span></td>
                <td>
                  <span class="status-pill" :class="version.status === 'READY' ? 'status-pill--on' : version.status === 'DEPENDENCY_FAILED' ? 'status-pill--danger' : 'status-pill--warn'">{{ version.status }}</span>
                  <small v-if="version.prepareError" class="error-copy">{{ version.prepareError }}</small>
                </td>
                <td class="muted-cell">
                  {{ version.activeCustomerCount ?? 0 }} 个客户在用
                  <span v-if="(version.runCount ?? 0) > 0" class="block-copy">{{ version.runCount }} 次历史运行</span>
                </td>
                <td class="muted-cell">{{ version.packageFilename }}<span class="block-copy">{{ formatDate(version.createdAt) }}</span></td>
                <td class="muted-cell">{{ version.defaultDataSource?.filename ?? '无默认文件' }}</td>
                <td>
                  <div class="row-actions">
                    <button v-if="version.defaultDataSource" class="text-button" type="button" @click="downloadDefaultDataSource(version)">下载默认文件</button>
                    <button v-if="version.status === 'DEPENDENCY_FAILED'" class="text-button" type="button" :disabled="busy" @click="retry(version)">重试依赖</button>
                    <button v-if="version.status === 'READY' && currentVersion(definition.id) && currentVersion(definition.id) !== version.id" class="text-button" type="button" :disabled="busy" @click="activate(definition, version)">用于当前客户</button>
                    <button v-if="version.status === 'READY' && !currentVersion(definition.id) && !session.isAllCustomers" class="text-button" type="button" :disabled="busy" @click="installForCurrentCustomer(definition, version.id)">以此版本开通</button>
                    <button
                      class="text-button text-button--danger"
                      type="button"
                      :disabled="busy || version.canDelete === false"
                      :title="version.deleteBlockedReason ?? `仅删除代码版本 ${version.versionNumber}`"
                      @click="openDanger({ kind: 'delete_version', definition, version })"
                    >
                      删除此版本
                    </button>
                  </div>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </article>
    </div>

    <PaginationBar v-if="pagination.total > 20" :pagination="pagination" :disabled="loading" @change="changePage" />

    <ModalDialog :open="copyOpen" title="复制功能给其他客户" description="代码版本会共享；配置值、密钥、定时任务、运行日志和来源客户当前数据源不会复制。" width="large" :closeable="!busy" @close="copyOpen = false">
      <div v-if="copySource" class="form-stack">
        <div class="copy-summary"><span>来源功能</span><strong>{{ copySource.name }} · 代码版本 {{ copySource.versionNumber }}</strong><p>每个目标客户会从这个代码版本的包内默认文件，新建自己独立的数据源第 1 版。</p></div>
        <div v-if="copyResults.length" class="copy-results">
          <div v-for="result in copyResults" :key="result.customerId" class="copy-result-row"><div><strong>{{ customerName(result.customerId) }}</strong><small>{{ result.message }}</small></div><span class="status-pill" :class="result.status === 'COPIED' ? 'status-pill--on' : result.status === 'FAILED' ? 'status-pill--danger' : 'status-pill--warn'">{{ result.status === 'COPIED' ? '已复制' : result.status === 'FAILED' ? '失败' : '已存在' }}</span></div>
        </div>
        <div v-else class="check-grid">
          <label v-for="customer in customers.filter((item) => item.isActive && item.id !== session.currentCustomerId)" :key="customer.id" class="check-card"><input v-model="copyTargetIds" type="checkbox" :value="customer.id" /><span><strong>{{ customer.name }}</strong><small>{{ customer.description || '无客户说明' }}</small></span></label>
          <p v-if="customers.filter((item) => item.isActive && item.id !== session.currentCustomerId).length === 0" class="muted-cell">没有其他已启用客户。</p>
        </div>
      </div>
      <template #footer><button class="secondary-button" type="button" :disabled="busy" @click="copyOpen = false">{{ copyResults.length ? '完成' : '取消' }}</button><button v-if="!copyResults.length" class="primary-button" type="button" :disabled="busy || copyTargetIds.length === 0" @click="copyFeature">{{ busy ? '正在复制…' : `复制到 ${copyTargetIds.length} 个客户` }}</button></template>
    </ModalDialog>

    <ModalDialog :open="reauthOpen" title="验证身份" description="上传代码、准备依赖、启停或切换版本属于敏感操作，请输入当前登录账号的密码。" :closeable="!busy" width="small" @close="reauthOpen = false"><form id="feature-reauth" class="form-stack" @submit.prevent="confirmReauth"><label class="field"><span>当前密码</span><input v-model="reauthPassword" type="password" autocomplete="current-password" required /></label><p v-if="reauthError" class="form-error">{{ reauthError }}</p></form><template #footer><button class="secondary-button" type="button" @click="reauthOpen = false">取消</button><button class="primary-button" type="submit" form="feature-reauth" :disabled="busy">继续</button></template></ModalDialog>

    <ModalDialog :open="Boolean(dangerAction)" :title="dangerTitle" :description="dangerDescription" width="small" :closeable="!dangerBusy" @close="closeDanger">
      <form v-if="dangerAction" id="feature-danger" class="form-stack" @submit.prevent="confirmDanger">
        <p v-if="dangerAction.kind === 'remove_customer_feature'" class="notice-copy">
          <strong>{{ dangerAction.feature.customerName }} · {{ dangerAction.feature.name }}</strong>
        </p>
        <p v-else-if="dangerAction.kind === 'delete_version'" class="notice-copy">
          <strong>{{ dangerAction.definition.name }} · 代码版本 {{ dangerAction.version.versionNumber }}</strong>
          （{{ dangerAction.version.packageFilename }}）
        </p>
        <p v-else class="notice-copy">
          <strong>{{ dangerAction.definition.name }}</strong>（共 {{ dangerAction.definition.versions.length }} 个版本）
        </p>
        <p v-if="dangerAction.kind === 'remove_customer_feature'" class="notice-copy">
          若只是暂时不想用、希望保留配置和数据，建议点「取消」后使用卡片顶栏的 <strong>「停用」</strong> 按钮。
        </p>
        <label class="field"><span>当前登录账号的密码</span><input v-model="dangerPassword" type="password" autocomplete="current-password" :disabled="dangerBusy" required /></label>
        <p v-if="dangerError" class="form-error" role="alert">{{ dangerError }}</p>
      </form>
      <template #footer>
        <button class="secondary-button" type="button" :disabled="dangerBusy" @click="closeDanger">取消</button>
        <button class="danger-button" type="submit" form="feature-danger" :disabled="dangerBusy">{{ dangerBusy ? '正在验证并执行…' : '确认执行' }}</button>
      </template>
    </ModalDialog>

    <FeatureConfigDrawer v-if="configFeature" :feature-id="configFeature.id" :feature-name="configFeature.name" @close="closeConfig" @saved="onConfigSaved" />
  </section>
</template>
