import { flushPromises, mount } from '@vue/test-utils'
import { createPinia } from 'pinia'
import { afterEach, describe, expect, it } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'

import { useSessionStore } from '@/stores/session'
import AppsDirectoryView from '@/views/AppsDirectoryView.vue'

async function mountDirectory() {
  window.localStorage.clear()
  const pinia = createPinia()
  const session = useSessionStore(pinia)
  session.user = {
    id: 'user-dir-1',
    username: 'admin',
    displayName: '管理员',
    role: 'admin',
    mustChangePassword: false,
    menuKeys: ['workspace', 'feature_admin'],
  }
  session.customers = [
    {
      id: 'cust-1',
      name: '客户甲',
      description: '',
      isActive: true,
      createdAt: 1_800_000_000,
      updatedAt: 1_800_000_000,
    },
  ]
  session.currentCustomerId = 'cust-1'
  session.customerScopeMode = 'customer'
  session.sidebarApps = [
    {
      customerFeatureId: 'cf-1',
      definitionId: 'def-wms',
      key: 'warehouse_order_center',
      customerId: 'cust-1',
      customerName: '客户甲',
      versionId: 'v1',
      versionNumber: 1,
      name: '仓配订单中心',
      title: '仓配订单中心',
      description: '订单与商品双向查询',
      group: '仓配物流',
      icon: 'boxes',
      order: 10,
      status: 'ACTIVE',
      configurationComplete: true,
      hasJob: true,
      hasBackend: true,
      storageEnabled: true,
    },
    {
      customerFeatureId: 'cf-2',
      definitionId: 'def-fin',
      key: 'profit_reconcile',
      customerId: 'cust-1',
      customerName: '客户甲',
      versionId: 'v2',
      versionNumber: 2,
      name: '毛利对账中心',
      title: '毛利对账中心',
      description: '平台账单核对',
      group: '财务核算',
      icon: 'table',
      order: 20,
      status: 'ACTIVE',
      configurationComplete: true,
      hasJob: false,
      hasBackend: true,
      storageEnabled: false,
    },
  ]

  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/apps', component: AppsDirectoryView },
      { path: '/apps/:definitionId', component: { template: '<div>app-page</div>' } },
    ],
  })
  await router.push('/apps')
  await router.isReady()
  const wrapper = mount(AppsDirectoryView, { global: { plugins: [pinia, router] } })
  await flushPromises()
  return { wrapper, router }
}

afterEach(() => {
  window.localStorage.clear()
  document.body.innerHTML = ''
})

describe('AppsDirectoryView 应用中心', () => {
  it('按业务分组展示应用并支持分组筛选、置顶与点击进入', async () => {
    const { wrapper, router } = await mountDirectory()
    expect(wrapper.text()).toContain('仓配物流')
    expect(wrapper.text()).toContain('财务核算')
    expect(wrapper.text()).toContain('warehouse_order_center')

    // Pin the first app
    const pinButtons = wrapper.findAll('.app-pin-btn')
    expect(pinButtons.length).toBe(2)
    await pinButtons[0]!.trigger('click')
    expect(wrapper.text()).toContain('常用置顶 (1)')

    // Filter to pinned only -> shows 1 card
    const pinnedFilter = wrapper.findAll('.apps-filter-pill').find((b) => b.text().includes('常用置顶'))
    await pinnedFilter!.trigger('click')
    expect(wrapper.findAll('.app-directory-card').length).toBe(1)
    expect(wrapper.text()).toContain('仓配订单中心')
    expect(wrapper.text()).not.toContain('毛利对账中心')

    // Clicking card opens /apps/def-wms
    await wrapper.get('.app-directory-card').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/apps/def-wms')
    wrapper.unmount()
  })
})
