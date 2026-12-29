import { flushPromises, mount } from '@vue/test-utils'
import { createPinia } from 'pinia'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'

import { apiRequest } from '@/lib/api'
import { notify } from '@/lib/notify'
import { useSessionStore } from '@/stores/session'
import AppHostView from '@/views/AppHostView.vue'

vi.mock('@/lib/api', () => ({
  ApiError: class ApiError extends Error {
    code: string

    constructor(code: string, message: string) {
      super(message)
      this.code = code
    }
  },
  apiRequest: vi.fn(),
}))

vi.mock('@/lib/notify', () => ({
  notify: { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() },
}))

async function mountHost(scopeMode: 'customer' | 'all' = 'customer') {
  const pinia = createPinia()
  const session = useSessionStore(pinia)
  session.user = {
    id: 'user-1',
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
  session.customerScopeMode = scopeMode

  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/', component: { template: '<div>home</div>' } },
      { path: '/admin/features', component: { template: '<div>features</div>' } },
      { path: '/apps/:definitionId', component: AppHostView },
    ],
  })
  await router.push('/apps/def-barcode')
  await router.isReady()
  const wrapper = mount(AppHostView, { global: { plugins: [pinia, router] } })
  await flushPromises()
  return { wrapper, router, session }
}

afterEach(() => {
  vi.clearAllMocks()
  document.body.innerHTML = ''
})

describe('AppHostView 微应用宿主', () => {
  it('全部客户模式下提示选择具体客户', async () => {
    const { wrapper } = await mountHost('all')
    expect(wrapper.text()).toContain('请先选择一个具体客户')
    expect(wrapper.text()).toContain('客户甲')
    expect(wrapper.find('iframe').exists()).toBe(false)
    wrapper.unmount()
  })

  it('应用就绪时渲染受控沙箱 iframe 并响应桥接通知', async () => {
    vi.mocked(apiRequest).mockResolvedValue({
      installed: true,
      ready: true,
      definitionId: 'def-barcode',
      customerId: 'cust-1',
      customerName: '客户甲',
      customerFeatureId: 'cf-1',
      versionId: 'ver-1',
      versionNumber: 1,
      title: '商品条码查询',
      icon: 'barcode',
      status: 'ACTIVE',
      isEnabled: true,
      configurationComplete: true,
      entryUrl: '/app-assets/cf-1/ver-1/index.html',
      apiBaseUrl: '/api/apps/cf-1/api',
    })
    const { wrapper } = await mountHost('customer')
    const iframe = wrapper.find('iframe.app-host-iframe')
    expect(iframe.exists()).toBe(true)
    expect(iframe.attributes('src')).toContain('/app-assets/cf-1/ver-1/index.html')
    expect(iframe.attributes('sandbox')).toContain('allow-scripts')
    expect(wrapper.text()).toContain('商品条码查询')

    const iframeEl = iframe.element as HTMLIFrameElement
    window.dispatchEvent(
      new MessageEvent('message', {
        origin: window.location.origin,
        source: iframeEl.contentWindow,
        data: { type: 'fcc:notify', level: 'success', title: '条码已准备', description: 'SKU-001' },
      }),
    )
    expect(vi.mocked(notify.success)).toHaveBeenCalledWith('条码已准备', { description: 'SKU-001' })

    // Receiving a version-changed signal from bridge displays a non-blocking refresh banner
    window.dispatchEvent(
      new MessageEvent('message', {
        origin: window.location.origin,
        source: iframeEl.contentWindow,
        data: { type: 'fcc:version-changed', activeVersionId: 'ver-2' },
      }),
    )
    await flushPromises()
    expect(wrapper.text()).toContain('该应用已发布并切换到新版本')
    expect(wrapper.text()).toContain('立即刷新到新版')

    // Host actions bridge renders custom app button to the left of 配置 and dispatches clicks back
    window.dispatchEvent(
      new MessageEvent('message', {
        origin: window.location.origin,
        source: iframeEl.contentWindow,
        data: {
          type: 'fcc:set-host-actions',
          actions: [{ id: 'open-tpl', label: '标签模板', icon: 'tag', title: '打开模板设计器' }],
        },
      }),
    )
    await flushPromises()
    const actionButtons = wrapper.findAll('.app-host-bar__actions button')
    expect(actionButtons[0]?.text()).toContain('标签模板')
    expect(actionButtons[1]?.text()).toContain('配置')
    const postSpy = vi.fn()
    Object.defineProperty(iframeEl, 'contentWindow', { value: { postMessage: postSpy }, configurable: true })
    await actionButtons[0]!.trigger('click')
    expect(postSpy).toHaveBeenCalledWith({ type: 'fcc:host-action', id: 'open-tpl' }, window.location.origin)
    wrapper.unmount()
  })

  it('应用缺少必填配置时给出明确提示而不加载 iframe', async () => {
    vi.mocked(apiRequest).mockResolvedValue({
      installed: true,
      ready: false,
      definitionId: 'def-barcode',
      customerId: 'cust-1',
      customerName: '客户甲',
      customerFeatureId: 'cf-1',
      versionId: 'ver-1',
      versionNumber: 1,
      title: '商品条码查询',
      icon: 'barcode',
      status: 'ACTIVE',
      isEnabled: true,
      configurationComplete: false,
    })
    const { wrapper } = await mountHost('customer')
    expect(wrapper.find('iframe').exists()).toBe(false)
    expect(wrapper.text()).toContain('仍有必填配置未完成')
    wrapper.unmount()
  })

  it('账号未分配任何客户时展示明确引导而不是白屏', async () => {
    const { wrapper, session } = await mountHost('customer')
    session.customers = []
    session.currentCustomerId = null
    await flushPromises()
    expect(wrapper.find('iframe').exists()).toBe(false)
    expect(wrapper.text()).toContain('暂无可访问的客户')
    wrapper.unmount()
  })
})
