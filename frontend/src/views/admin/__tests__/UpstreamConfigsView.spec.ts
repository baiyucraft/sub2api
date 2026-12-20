import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent } from 'vue'
import { flushPromises, mount } from '@vue/test-utils'

import UpstreamConfigsView from '../UpstreamConfigsView.vue'
import enUpstreamConfigs from '@/i18n/locales/en/admin/upstreamConfigs'
import zhUpstreamConfigs from '@/i18n/locales/zh/admin/upstreamConfigs'

const {
  listMock, getByIdMock, createMock, updateMock, removeMock, testMock, syncKeysMock, syncAllKeysMock,
  getSettingsMock, updateSettingsMock, listSyncRunsMock, getSyncRunMock, listEventsMock,
  listIncidentsMock, listBalanceHistoryMock, getUsageTrendMock, proxiesMock, showErrorMock, showSuccessMock,
  listKeyRateTrendKeysMock, getKeyRateTrendMock, listKeysMock, updateKeyPlatformMock, updateKeyBaseURLMock, updateSchedulingMock, groupsMock,
  bindKeyCredentialMock, routeState
} = vi.hoisted(() => ({
  listMock: vi.fn(),
  getByIdMock: vi.fn(),
  createMock: vi.fn(),
  updateMock: vi.fn(),
  removeMock: vi.fn(),
  testMock: vi.fn(),
  syncKeysMock: vi.fn(),
  syncAllKeysMock: vi.fn(),
  getSettingsMock: vi.fn(),
  updateSettingsMock: vi.fn(),
  listSyncRunsMock: vi.fn(),
  getSyncRunMock: vi.fn(),
  listEventsMock: vi.fn(),
  listIncidentsMock: vi.fn(),
  listBalanceHistoryMock: vi.fn(),
  getUsageTrendMock: vi.fn(),
  listKeyRateTrendKeysMock: vi.fn(),
  getKeyRateTrendMock: vi.fn(),
  listKeysMock: vi.fn(),
  updateKeyPlatformMock: vi.fn(),
  updateKeyBaseURLMock: vi.fn(),
  bindKeyCredentialMock: vi.fn(),
  updateSchedulingMock: vi.fn(),
  groupsMock: vi.fn(),
  routeState: { query: {} as Record<string, string> },
  proxiesMock: vi.fn(),
  showErrorMock: vi.fn(),
  showSuccessMock: vi.fn()
}))

vi.mock('@/api/admin/upstreamConfigs', () => ({
  default: {
    list: listMock,
    getById: getByIdMock,
    create: createMock,
    update: updateMock,
    remove: removeMock,
    test: testMock,
    syncKeys: syncKeysMock,
    syncAllKeys: syncAllKeysMock,
    getSettings: getSettingsMock,
    updateSettings: updateSettingsMock,
    listSyncRuns: listSyncRunsMock,
    getSyncRun: getSyncRunMock,
    listEvents: listEventsMock,
    listIncidents: listIncidentsMock,
    listBalanceHistory: listBalanceHistoryMock,
    getUsageTrend: getUsageTrendMock,
    listKeyRateTrendKeys: listKeyRateTrendKeysMock,
    getKeyRateTrend: getKeyRateTrendMock,
    listKeys: listKeysMock,
    updateKeyPlatform: updateKeyPlatformMock,
    updateKeyBaseURL: updateKeyBaseURLMock,
    bindKeyCredential: bindKeyCredentialMock,
    updateScheduling: updateSchedulingMock
  }
}))

vi.mock('vue-router', () => ({
  useRoute: () => routeState
}))

vi.mock('@/api/admin', () => ({
  adminAPI: {
    proxies: {
      getAllWithCount: proxiesMock
    },
    groups: {
      getAllIncludingInactive: groupsMock
    }
  }
}))

vi.mock('@/stores/app', () => ({
  useAppStore: () => ({
    showError: showErrorMock,
    showSuccess: showSuccessMock
  })
}))

vi.mock('@/composables/usePersistedPageSize', () => ({
  getPersistedPageSize: () => 20
}))

vi.mock('vue-i18n', async () => {
  const actual = await vi.importActual<typeof import('vue-i18n')>('vue-i18n')
  return {
    ...actual,
    useI18n: () => ({
      t: (key: string, params?: Record<string, unknown>) =>
        params ? `${key}:${JSON.stringify(params)}` : key
    })
  }
})

const AppLayoutStub = defineComponent({
  template: '<div data-test="app-layout"><slot /></div>'
})

const TablePageLayoutStub = defineComponent({
  template: `
    <div data-test="table-page-layout">
      <div data-test="filters"><slot name="filters" /></div>
      <div data-test="table"><slot name="table" /></div>
      <div data-test="pagination"><slot name="pagination" /></div>
    </div>
  `
})

const DataTableStub = defineComponent({
  props: [
    'columns', 'data', 'rowKey', 'serverSideSort', 'defaultSortKey',
    'defaultSortOrder', 'sortStorageKey'
  ],
  emits: ['sort'],
  template: `
    <div
      data-test="data-table"
      :data-row-key="rowKey"
      :data-server-side-sort="String(serverSideSort)"
      :data-default-sort-key="defaultSortKey"
      :data-default-sort-order="defaultSortOrder"
      :data-sort-storage-key="sortStorageKey"
    >
      <div data-test="columns">{{ columns.map((column) => column.key).join(',') }}</div>
      <div data-test="sortable-columns">{{ columns.filter((column) => column.sortable).map((column) => column.key).join(',') }}</div>
      <div data-test="actions-column-class">{{ columns.find((column) => column.key === 'actions')?.class }}</div>
      <div data-test="upstream-concurrency-header">
        <slot name="header-upstream_concurrency" :column="columns.find((column) => column.key === 'upstream_concurrency')" />
      </div>
      <div v-for="row in data" :key="typeof rowKey === 'function' ? rowKey(row) : row.id" data-test="row">
        <slot v-if="columns.find((column) => column.key === 'id')" name="cell-id" :row="row" :value="row.id">{{ row.id }}</slot>
        <slot name="cell-name" :row="row" :value="row.name" />
        <slot v-if="columns.find((column) => column.key === 'provider')" name="cell-provider" :row="row" :value="row.provider" />
        <slot v-if="columns.find((column) => column.key === 'urls')" name="cell-urls" :row="row" :value="row.site_url" />
        <slot v-if="columns.find((column) => column.key === 'balance')" name="cell-balance" :row="row" />
        <slot v-if="columns.find((column) => column.key === 'upstream_concurrency')" name="cell-upstream_concurrency" :row="row" />
        <slot v-if="columns.find((column) => column.key === 'rates')" name="cell-rates" :row="row" />
        <slot v-if="columns.find((column) => column.key === 'scheduling')" name="cell-scheduling" :row="row" />
        <slot v-if="columns.find((column) => column.key === 'auth_mode')" name="cell-auth_mode" :row="row" :value="row.auth_mode" />
        <slot v-if="columns.find((column) => column.key === 'credentials')" name="cell-credentials" :row="row" />
        <slot v-if="columns.find((column) => column.key === 'last_success_at')" name="cell-last_success_at" :row="row" :value="row.last_success_at" />
        <slot v-if="columns.find((column) => column.key === 'key')" name="cell-key" :row="row" />
        <slot v-if="columns.find((column) => column.key === 'group')" name="cell-group" :row="row" />
        <slot v-if="columns.find((column) => column.key === 'detected_platform')" name="cell-detected_platform" :row="row" />
        <slot v-if="columns.find((column) => column.key === 'platform')" name="cell-platform" :row="row" />
        <slot v-if="columns.find((column) => column.key === 'source')" name="cell-source" :row="row" />
        <slot v-if="columns.find((column) => column.key === 'bound_account_count')" name="cell-bound_account_count" :row="row" />
        <slot v-if="columns.find((column) => column.key === 'final_cost')" name="cell-final_cost" :row="row" />
        <slot v-if="columns.find((column) => column.key === 'pricing_status')" name="cell-pricing_status" :row="row" />
        <slot v-if="columns.find((column) => column.key === 'status')" name="cell-status" :row="row" />
        <slot v-if="columns.find((column) => column.key === 'base_url')" name="cell-base_url" :row="row" />
        <slot name="cell-actions" :row="row" />
      </div>
      <slot v-if="!data.length" name="empty" />
    </div>
  `
})

const PaginationStub = defineComponent({
  props: ['page', 'total', 'pageSize'],
  emits: ['update:page', 'update:pageSize'],
  template: `
    <div data-test="pagination-component">
      <button data-test="page-2" @click="$emit('update:page', 2)">page 2</button>
      <button data-test="page-size-50" @click="$emit('update:pageSize', 50)">size 50</button>
    </div>
  `
})

const SelectStub = defineComponent({
  props: ['modelValue', 'options', 'multiple'],
  emits: ['update:modelValue', 'change'],
  template: `
    <div>
      <slot
        name="selected"
        :option="options.find((option) => option.value === modelValue) || null"
        :options="multiple ? options.filter((option) => (modelValue || []).includes(option.value)) : []"
      />
      <select
        :multiple="multiple"
        :value="modelValue"
        @change="$emit('update:modelValue', multiple ? Array.from($event.target.selectedOptions).map((option) => Number(option.value)) : $event.target.value); $emit('change', multiple ? Array.from($event.target.selectedOptions).map((option) => Number(option.value)) : $event.target.value, null)"
      >
        <option v-for="option in options" :key="option.value" :value="option.value" :selected="multiple && modelValue?.includes(option.value)">{{ option.label }}</option>
      </select>
      <div v-for="option in options" :key="'slot-' + option.value" data-test="select-option-slot">
        <slot name="option" :option="option" :selected="multiple ? modelValue?.includes(option.value) : option.value === modelValue" />
      </div>
    </div>
  `
})

const BaseDialogStub = defineComponent({
  props: ['show', 'title', 'width', 'closeOnEscape', 'showCloseButton'],
  emits: ['close'],
  template: `
    <div v-if="show" data-test="base-dialog" :data-width="width" :data-close-on-escape="closeOnEscape" :data-show-close-button="showCloseButton">
      <div data-test="dialog-title">{{ title }}</div>
      <button data-test="dialog-close" @click="$emit('close')">close</button>
      <slot />
      <slot name="footer" />
    </div>
  `
})

const ConfirmDialogStub = defineComponent({
  props: ['show', 'title', 'message'],
  emits: ['confirm', 'cancel'],
  template: `
    <div v-if="show" data-test="confirm-dialog">
      <div>{{ title }}</div>
      <div>{{ message }}</div>
      <button data-test="confirm-delete" @click="$emit('confirm')">confirm</button>
      <button data-test="cancel-delete" @click="$emit('cancel')">cancel</button>
    </div>
  `
})

const ProxySelectorStub = defineComponent({
  props: ['modelValue', 'proxies', 'disabled'],
  emits: ['update:modelValue'],
  template: `
    <div data-test="proxy-selector">
      <button type="button" data-test="proxy-none" @click="$emit('update:modelValue', null)">none</button>
      <button type="button" data-test="proxy-pick" @click="$emit('update:modelValue', 7)">proxy</button>
    </div>
  `
})

const UpstreamActionMenuStub = defineComponent({
  props: ['show', 'anchorEl', 'config', 'width'],
  emits: ['close', 'test', 'rateTrend', 'delete'],
  template: `
    <div v-if="show" data-test="upstream-action-menu" :data-width="width">
      <button data-test="menu-test" @click="$emit('test', config); $emit('close')">test</button>
      <button data-test="menu-rate-trend" @click="$emit('rateTrend', config); $emit('close')">rate trend</button>
      <button data-test="menu-delete" @click="$emit('delete', config); $emit('close')">delete</button>
    </div>
  `
})

const UpstreamCostTrendChartStub = defineComponent({
  props: ['points', 'loading'],
  template: '<div data-test="cost-trend-chart">{{ points.length }}</div>'
})

const UpstreamKeyRateTrendChartStub = defineComponent({
  props: ['points', 'loading'],
  template: '<div data-test="key-rate-trend-chart">{{ points.length }}</div>'
})

function upstreamConfig(overrides = {}) {
  return {
    id: 10,
    name: 'Sub2API Main',
    provider: 'sub2api',
    site_url: 'https://upstream.example.com',
    auth_mode: 'manual_jwt',
    credentials_status: {
      has_access_token: true,
      has_refresh_token: false
    },
    proxy_id: null,
    recharge_rate: 1,
    balance_to_cny_rate: null,
    status: 'active',
    scheduling_enabled: true,
    last_success_at: null,
    last_error: null,
    created_at: '2026-01-01T00:00:00Z',
    updated_at: '2026-01-01T00:00:00Z',
    ...overrides
  }
}

function paginated(items = [upstreamConfig()], total = items.length) {
  return {
    items,
    total,
    page: 1,
    page_size: 20,
    pages: 1
  }
}

function mockList(items = [upstreamConfig()], total = items.length) {
  listMock.mockResolvedValue(paginated(items, total))
}

function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>((done) => { resolve = done })
  return { promise, resolve }
}

function mountView() {
  return mount(UpstreamConfigsView, {
    global: {
      stubs: {
        AppLayout: AppLayoutStub,
        TablePageLayout: TablePageLayoutStub,
        DataTable: DataTableStub,
        Pagination: PaginationStub,
        Select: SelectStub,
        BaseDialog: BaseDialogStub,
        ConfirmDialog: ConfirmDialogStub,
        ProxySelector: ProxySelectorStub,
        UpstreamActionMenu: UpstreamActionMenuStub,
        UpstreamCostTrendChart: UpstreamCostTrendChartStub,
        UpstreamKeyRateTrendChart: UpstreamKeyRateTrendChartStub,
        Icon: true,
        Teleport: true
      }
    }
  })
}

describe('UpstreamConfigsView', () => {
  beforeEach(() => {
    localStorage.clear()
    vi.useRealTimers()
    listMock.mockReset()
    getByIdMock.mockReset()
    createMock.mockReset()
    updateMock.mockReset()
    removeMock.mockReset()
    testMock.mockReset()
    syncKeysMock.mockReset()
    syncAllKeysMock.mockReset()
    getSettingsMock.mockReset()
    updateSettingsMock.mockReset()
    listSyncRunsMock.mockReset()
    getSyncRunMock.mockReset()
    listEventsMock.mockReset()
    listIncidentsMock.mockReset()
    listBalanceHistoryMock.mockReset()
    getUsageTrendMock.mockReset()
    listKeyRateTrendKeysMock.mockReset()
    getKeyRateTrendMock.mockReset()
    listKeysMock.mockReset()
    updateKeyPlatformMock.mockReset()
    updateKeyBaseURLMock.mockReset()
    bindKeyCredentialMock.mockReset()
    updateSchedulingMock.mockReset()
    groupsMock.mockReset()
    proxiesMock.mockReset()
    showErrorMock.mockReset()
    showSuccessMock.mockReset()
    mockList()
    getByIdMock.mockResolvedValue(upstreamConfig())
    routeState.query = {}
    proxiesMock.mockResolvedValue([
      {
        id: 7,
        name: 'HK Proxy',
        protocol: 'http',
        host: '127.0.0.1',
        port: 7890
      }
    ])
    groupsMock.mockResolvedValue([
      {
        id: 1,
        name: 'GPT 稳定',
        platform: 'openai',
        is_exclusive: false,
        status: 'active'
      },
      {
        id: 2,
        name: 'Claude 订阅',
        platform: 'anthropic',
        is_exclusive: true,
        status: 'inactive'
      }
    ])
    createMock.mockResolvedValue(upstreamConfig({ id: 11 }))
    updateMock.mockResolvedValue(upstreamConfig({ id: 10 }))
    removeMock.mockResolvedValue({ message: 'ok' })
    testMock.mockResolvedValue({ ok: true })
    syncKeysMock.mockResolvedValue({ keys: [{ id: 1 }], key_count: 1, updated_account_count: 2 })
    syncAllKeysMock.mockResolvedValue({ results: [{ config_id: 10, name: 'Sub2API Main', success: true, key_count: 3, updated_account_count: 1 }] })
    getSettingsMock.mockResolvedValue({ balance_low_threshold_cny: 10, sub2api_not_in_cn_confirmed: false })
    updateSettingsMock.mockResolvedValue({ balance_low_threshold_cny: 20, sub2api_not_in_cn_confirmed: true })
    listSyncRunsMock.mockResolvedValue({ items: [], total: 0 })
    getSyncRunMock.mockResolvedValue({
      id: 99,
      trigger: 'manual_batch',
      status: 'succeeded',
      total_configs: 1,
      success_configs: 1,
      partial_configs: 0,
      failed_configs: 0,
      started_at: '2026-07-10T00:00:00Z',
      finished_at: '2026-07-10T00:00:01Z',
      results: []
    })
    listEventsMock.mockResolvedValue({ items: [], total: 0 })
    listIncidentsMock.mockResolvedValue({ items: [], total: 0 })
    listBalanceHistoryMock.mockResolvedValue({ items: [], total: 0 })
    getUsageTrendMock.mockResolvedValue({ range: '24h', currency: 'CNY', legacy_attributed_requests: 0, points: [] })
    listKeyRateTrendKeysMock.mockResolvedValue([{ key_id: 7, name: 'Primary', status: 'active', current_rate: 1.2 }])
    getKeyRateTrendMock.mockResolvedValue({
      range: '24h', config_id: 10, key_id: 7, key_name: 'Primary',
      current_rate: 1.2, previous_rate: 1.1,
      points: [], changes: []
    })
    listKeysMock.mockResolvedValue([])
    updateKeyPlatformMock.mockResolvedValue({ id: 21, platform: 'anthropic' })
    updateKeyBaseURLMock.mockImplementation(async (_configId, keyId, payload) => ({
      id: keyId,
      base_url: payload.clear_base_url ? null : payload.base_url,
      updated_at: '2026-07-14T01:02:04Z'
    }))
    updateSchedulingMock.mockImplementation(async (id, enabled) => upstreamConfig({ id, scheduling_enabled: enabled }))
  })

  afterEach(() => {
    localStorage.clear()
    vi.useRealTimers()
  })

  it('renders through admin layout, DataTable, and Pagination', async () => {
    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.get('[data-test="app-layout"]').exists()).toBe(true)
    expect(wrapper.get('[data-test="table-page-layout"]').exists()).toBe(true)
    expect(wrapper.get('[data-test="data-table"]').attributes('data-row-key')).toBe('id')
    expect(wrapper.get('[data-test="data-table"]').attributes('data-actions-count')).toBeUndefined()
    expect(wrapper.get('[data-test="more-upstream-actions"]').element.parentElement?.className).toContain('min-w-[300px]')
    expect(wrapper.get('[data-test="actions-column-class"]').text()).toBe('min-w-[300px]')
    expect(wrapper.get('[data-test="columns"]').text()).toBe(
      'id,name,provider,urls,balance,upstream_concurrency,scheduling,auth_mode,credentials,last_success_at,actions'
    )
    expect(wrapper.get('[data-test="sortable-columns"]').text()).toBe(
      'id,name,provider,balance,upstream_concurrency,scheduling,auth_mode,last_success_at'
    )
    expect(wrapper.get('[data-test="data-table"]').attributes()).toMatchObject({
      'data-server-side-sort': '',
      'data-default-sort-key': 'id',
      'data-default-sort-order': 'asc',
      'data-sort-storage-key': 'upstream-config-sort'
    })
    expect(wrapper.get('[data-test="upstream-concurrency-header"] span').attributes('title')).toBe(
      'admin.upstreamConfigs.concurrency.headerTitle'
    )
    expect(wrapper.text()).toContain('Sub2API Main')
    expect(wrapper.text()).toContain('https://upstream.example.com')
    expect(wrapper.get('[data-test="pagination-component"]').exists()).toBe(true)
  })

  it('loads a single upstream config when the route carries an upstream_config_id filter', async () => {
    const filtered = upstreamConfig({ id: 42, name: 'Filtered upstream' })
    routeState.query = { upstream_config_id: '42' }
    getByIdMock.mockResolvedValue(filtered)

    const wrapper = mountView()
    await flushPromises()

    expect(getByIdMock).toHaveBeenCalledWith(42)
    expect(listMock).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain('Filtered upstream')
  })

  it('requests the default server-side ID ordering', async () => {
    mountView()
    await flushPromises()

    expect(listMock).toHaveBeenNthCalledWith(1, 1, 20, {
      provider: '',
      search: '',
      sort_by: 'id',
      sort_order: 'asc'
    })
  })

  it('maps sortable column keys to API sort keys and persists the selection', async () => {
    const wrapper = mountView()
    await flushPromises()

    wrapper.findComponent(DataTableStub).vm.$emit('sort', 'balance', 'desc')
    await flushPromises()

    expect(listMock).toHaveBeenLastCalledWith(1, 20, {
      provider: '',
      search: '',
      sort_by: 'balance_cny',
      sort_order: 'desc'
    })
    expect(localStorage.getItem('upstream-config-sort')).toBe(JSON.stringify({ key: 'balance', order: 'desc' }))
  })

  it('restores a valid persisted sort and rejects an invalid persisted column', async () => {
    localStorage.setItem('upstream-config-sort', JSON.stringify({ key: 'provider', order: 'desc' }))
    const restored = mountView()
    await flushPromises()

    expect(listMock).toHaveBeenLastCalledWith(1, 20, {
      provider: '', search: '', sort_by: 'provider', sort_order: 'desc'
    })
    expect(restored.get('[data-test="data-table"]').attributes('data-default-sort-key')).toBe('provider')
    restored.unmount()

    listMock.mockClear()
    localStorage.setItem('upstream-config-sort', JSON.stringify({ key: 'credentials', order: 'desc' }))
    const fallback = mountView()
    await flushPromises()

    expect(listMock).toHaveBeenLastCalledWith(1, 20, {
      provider: '', search: '', sort_by: 'id', sort_order: 'asc'
    })
    expect(fallback.get('[data-test="data-table"]').attributes('data-default-sort-key')).toBe('id')
  })

  it('resets to ID ascending when the active sortable column is hidden', async () => {
    localStorage.setItem('upstream-config-sort', JSON.stringify({ key: 'balance', order: 'desc' }))
    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('button[title="admin.upstreamConfigs.columnSettings"]').trigger('click')
    const balanceToggle = wrapper.findAll('button').find((button) =>
      button.text().includes('admin.upstreamConfigs.columns.balance')
    )
    expect(balanceToggle).toBeTruthy()
    await balanceToggle!.trigger('click')
    await flushPromises()

    expect(listMock).toHaveBeenLastCalledWith(1, 20, {
      provider: '', search: '', sort_by: 'id', sort_order: 'asc'
    })
    expect(localStorage.getItem('upstream-config-sort')).toBe(JSON.stringify({ key: 'id', order: 'asc' }))
  })

  it('does not let an older list response overwrite a newer sort result', async () => {
    const first = deferred<ReturnType<typeof paginated>>()
    const second = deferred<ReturnType<typeof paginated>>()
    listMock.mockReset()
      .mockReturnValueOnce(first.promise)
      .mockReturnValueOnce(second.promise)

    const wrapper = mountView()
    wrapper.findComponent(DataTableStub).vm.$emit('sort', 'name', 'desc')

    second.resolve(paginated([upstreamConfig({ id: 2, name: 'Newest result' })]))
    await flushPromises()
    first.resolve(paginated([upstreamConfig({ id: 1, name: 'Stale result' })]))
    await flushPromises()

    expect(wrapper.text()).toContain('Newest result')
    expect(wrapper.text()).not.toContain('Stale result')
  })

  it('updates the upstream scheduling master switch without changing account switches', async () => {
    const wrapper = mountView()
    await flushPromises()

    const toggle = wrapper.get('[data-test="upstream-scheduling-toggle"]')
    expect(toggle.element.parentElement?.className).toContain('min-w-[44px]')
    expect(toggle.attributes('role')).toBe('switch')
    expect(toggle.attributes('aria-checked')).toBe('true')
    expect(toggle.attributes('aria-label')).toBe(
      'admin.upstreamConfigs.scheduling.toggleLabel:{"name":"Sub2API Main"}'
    )
    expect(toggle.attributes('title')).toBe('admin.upstreamConfigs.scheduling.enabledHint')
    expect(wrapper.text()).not.toContain('admin.upstreamConfigs.scheduling.enabled')
    expect(wrapper.text()).not.toContain('admin.upstreamConfigs.scheduling.disabled')

    await toggle.trigger('click')
    await flushPromises()

    expect(updateSchedulingMock).toHaveBeenCalledWith(10, false)
    expect(showSuccessMock).toHaveBeenCalledWith('admin.upstreamConfigs.messages.schedulingDisabled')
    expect(toggle.attributes('aria-checked')).toBe('false')
    expect(toggle.attributes('title')).toBe('admin.upstreamConfigs.scheduling.disabledHint')
    expect(wrapper.text()).not.toContain('admin.upstreamConfigs.scheduling.disabled')
  })

  it('uses localized balance and concurrency column labels', () => {
    expect(zhUpstreamConfigs.upstreamConfigs.columns.id).toBe('ID')
    expect(zhUpstreamConfigs.upstreamConfigs.columns.balance).toBe('余额')
    expect(zhUpstreamConfigs.upstreamConfigs.columns.upstreamConcurrency).toBe('并发')
    expect(enUpstreamConfigs.upstreamConfigs.columns.balance).toBe('Balance')
    expect(enUpstreamConfigs.upstreamConfigs.columns.upstreamConcurrency).toBe('Concurrency')
  })

  it('provides Chinese labels for upstream operation enums', () => {
    const operations = zhUpstreamConfigs.upstreamConfigs.operations
    expect(operations.eventTypes.key_actual_rate_changed).toBe('Key 实际倍率变更')
    expect(operations.eventTypes.key_platform_conflict).toBe('Key 平台冲突')
    expect(operations.eventTypes.group_rate_changed).toBe('远端分组倍率变更')
    expect(operations.severity.critical).toBe('严重错误')
    expect(operations.incidentTypes.balance_low).toBe('余额低于告警阈值')
    expect(operations.eventTypes.unknown).toBe('其他上游事件')
    for (const [key, label] of Object.entries(operations.eventTypes)) {
      if (key !== 'unknown') expect(label).not.toBe(key)
    }
  })

  it('shows rates when toggled and restores the current-version preference', async () => {
    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('button[title="admin.upstreamConfigs.columnSettings"]').trigger('click')
    const ratesToggle = wrapper.findAll('button').find((button) =>
      button.text().includes('admin.upstreamConfigs.columns.rates')
    )
    expect(ratesToggle).toBeTruthy()
    await ratesToggle!.trigger('click')
    await flushPromises()

    expect(wrapper.get('[data-test="columns"]').text()).toContain('rates')
    expect(localStorage.getItem('upstream-config-hidden-columns')).toBe('[]')
    expect(localStorage.getItem('upstream-config-hidden-columns-version')).toBe('1')

    wrapper.unmount()
    const remounted = mountView()
    await flushPromises()
    expect(remounted.get('[data-test="columns"]').text()).toContain('rates')
  })

  it('normalizes saved columns and never hides fixed columns', async () => {
    localStorage.setItem(
      'upstream-config-hidden-columns',
      JSON.stringify(['credentials', 'unknown', 'name', 'actions', 'provider'])
    )
    localStorage.setItem('upstream-config-hidden-columns-version', '1')

    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.get('[data-test="columns"]').text()).toBe(
      'id,name,urls,balance,upstream_concurrency,rates,scheduling,auth_mode,last_success_at,actions'
    )
    expect(localStorage.getItem('upstream-config-hidden-columns')).toBe(
      JSON.stringify(['provider', 'credentials'])
    )
  })

  it('adds the default hidden rates column once when upgrading old preferences', async () => {
    localStorage.setItem('upstream-config-hidden-columns', JSON.stringify(['balance']))

    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.get('[data-test="columns"]').text()).not.toContain('balance')
    expect(wrapper.get('[data-test="columns"]').text()).not.toContain('rates')
    expect(localStorage.getItem('upstream-config-hidden-columns')).toBe(
      JSON.stringify(['balance', 'rates'])
    )
    expect(localStorage.getItem('upstream-config-hidden-columns-version')).toBe('1')
  })

  it('falls back to the default hidden rates column for invalid preferences', async () => {
    localStorage.setItem('upstream-config-hidden-columns', '{invalid')

    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.get('[data-test="columns"]').text()).not.toContain('rates')
    expect(localStorage.getItem('upstream-config-hidden-columns')).toBe(JSON.stringify(['rates']))
  })

  it('closes column settings when clicking outside', async () => {
    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('button[title="admin.upstreamConfigs.columnSettings"]').trigger('click')
    expect(wrapper.text()).toContain('admin.upstreamConfigs.columns.rates')

    document.body.dispatchEvent(new MouseEvent('click', { bubbles: true }))
    await flushPromises()

    expect(wrapper.text()).not.toContain('admin.upstreamConfigs.columns.rates')
  })

  it('renders every upstream concurrency snapshot state', async () => {
    mockList([
      upstreamConfig({
        id: 1,
        extra: { upstream_concurrency_snapshot: { status: 'current', semantics: 'limited', limit: '9223372036854775807' } }
      }),
      upstreamConfig({
        id: 2,
        extra: { upstream_concurrency_snapshot: { status: 'current', semantics: 'unlimited', raw_value: 0 } }
      }),
      upstreamConfig({
        id: 3,
        provider: 'newapi',
        extra: { upstream_concurrency_snapshot: { status: 'current', semantics: 'provider_defined', raw_value: '0042' } }
      }),
      upstreamConfig({
        id: 4,
        extra: {
          upstream_concurrency_snapshot: {
            status: 'stale',
            semantics: 'limited',
            limit: '6000',
            observed_at: '2026-07-12T01:00:00Z',
            last_checked_at: '2026-07-13T02:00:00Z'
          }
        }
      }),
      upstreamConfig({
        id: 5,
        extra: { upstream_concurrency_snapshot: { status: 'unsupported' } }
      }),
      upstreamConfig({
        id: 6,
        extra: {
          upstream_concurrency_snapshot: {
            status: 'stale',
            last_checked_at: '2026-07-13T03:00:00Z'
          }
        }
      }),
      upstreamConfig({
        id: 7,
        extra: {
          upstream_concurrency_snapshot: {
            status: 'stale',
            semantics: 'unlimited',
            raw_value: '0',
            observed_at: '2026-07-12T01:00:00Z',
            last_checked_at: '2026-07-13T02:00:00Z'
          }
        }
      }),
      upstreamConfig({
        id: 8,
        provider: 'newapi',
        extra: {
          upstream_concurrency_snapshot: {
            status: 'stale',
            semantics: 'provider_defined',
            raw_value: '0042',
            observed_at: '2026-07-12T01:00:00Z',
            last_checked_at: '2026-07-13T02:00:00Z'
          }
        }
      })
    ])
    const wrapper = mountView()
    await flushPromises()

    const cells = wrapper.findAll('[data-test="upstream-concurrency"]')
    expect(cells.map((cell) => cell.text())).toEqual([
      'admin.upstreamConfigs.concurrency.defaultValue:{"count":100}',
      'admin.upstreamConfigs.concurrency.unlimited',
      'admin.upstreamConfigs.concurrency.limited:{"count":"42"}',
      'admin.upstreamConfigs.concurrency.defaultValue:{"count":100}',
      'admin.upstreamConfigs.concurrency.defaultValue:{"count":100}',
      'admin.upstreamConfigs.concurrency.defaultValue:{"count":100}',
      'admin.upstreamConfigs.concurrency.defaultValue:{"count":100}',
      'admin.upstreamConfigs.concurrency.defaultValue:{"count":100}'
    ])
    expect(cells[0].attributes('title')).toContain('admin.upstreamConfigs.concurrency.headerTitle')
    expect(cells[0].attributes('title')).toContain('admin.upstreamConfigs.concurrency.sourceTooltip')
    expect(cells[2].attributes('title')).toContain('admin.upstreamConfigs.concurrency.providerReportedHint')
    expect(cells[0].find('div > div').classes()).not.toContain('font-semibold')
    expect(cells[3].attributes('title')).toContain('admin.upstreamConfigs.concurrency.lastObservedAt')
    expect(cells[3].attributes('title')).toContain('admin.upstreamConfigs.concurrency.lastCheckedAt')
    expect(cells[7].attributes('title')).toContain('admin.upstreamConfigs.concurrency.providerReportedHint')
    expect(zhUpstreamConfigs.upstreamConfigs.concurrency.unsupported).toBe('--（未提供）')
    expect(zhUpstreamConfigs.upstreamConfigs.concurrency.initialFailure).toBe('--（同步失败）')
    expect(enUpstreamConfigs.upstreamConfigs.concurrency.unsupported).toBe('-- (Not provided)')
    expect(enUpstreamConfigs.upstreamConfigs.concurrency.initialFailure).toBe('-- (Sync failed)')
  })

  it('renders upstream balance from extra and opens sub2api dashboard URL from the name', async () => {
    const openSpy = vi.spyOn(window, 'open').mockImplementation(() => null)
    mockList([upstreamConfig({
      site_url: 'https://upstream.example.com/base?x=1#frag',
      extra: {
        sub2api_balance: 12.3456,
        sub2api_total_recharged: 169.17,
        sub2api_user_email: 'owner@example.com',
        sub2api_balance_synced_at: '2026-07-09T01:00:00Z'
      }
    })])
    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.text()).toContain('12.3456')
    expect(wrapper.text()).toContain('admin.upstreamConfigs.balance.totalRecharged:{"amount":"$169.17"}')

    await wrapper.get('[data-test="upstream-dashboard-link"]').trigger('click')

    expect(openSpy).toHaveBeenCalledWith('https://upstream.example.com/dashboard', '_blank', 'noopener,noreferrer')
    openSpy.mockRestore()
  })

  it('keeps unsupported providers and invalid URLs non-clickable', async () => {
    mockList([
      upstreamConfig({ id: 11, name: 'Other', provider: 'other' }),
      upstreamConfig({ id: 12, name: 'Broken', provider: 'sub2api', site_url: 'not-a-url' })
    ])
    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.findAll('[data-test="upstream-dashboard-link"]')).toHaveLength(0)
    expect(wrapper.text()).toContain('Other')
    expect(wrapper.text()).toContain('Broken')
  })

  it('renders newapi quota snapshot as money, not raw negative quota', async () => {
    mockList([upstreamConfig({
      provider: 'newapi',
      extra: {
        upstream_provider_snapshot: {
          version: 1,
          provider: 'newapi',
          synced_at: '2026-07-09T01:00:00Z',
          email: 'owner@example.com',
          quota: 86995,
          quota_raw: 86995,
          used_quota: 4913005,
          used_quota_raw: 4913005,
          remain_quota: 86995,
          remain_quota_raw: 86995,
          total_quota: 5000000,
          total_quota_raw: 5000000,
          balance_amount: 0.17399,
          used_amount: 9.82601,
          total_amount: 10,
          currency: 'USD',
          currency_symbol: '$',
          quota_display_type: 'USD',
          quota_per_unit: 500000,
          usd_exchange_rate: 7.2
        }
      }
    })])

    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.text()).toContain('$1.2527')
    expect(wrapper.text()).toContain('admin.upstreamConfigs.balance.totalQuota:{"amount":"$72.00"}')
    expect(wrapper.text()).not.toContain('-4,826,010')
    expect(wrapper.text()).not.toContain('¥')
  })

  it('uses the admin CNY override before the newapi provider display rate', async () => {
    mockList([upstreamConfig({
      provider: 'newapi',
      balance_to_cny_rate: 1,
      extra: {
        balance_cny: 0.0791904,
        total_recharged_cny: 73,
        upstream_provider_snapshot: {
          provider: 'newapi',
          balance_amount: 0.010848,
          used_amount: 9.989152,
          total_amount: 10,
          remain_quota_raw: 5424,
          used_quota_raw: 4994576,
          total_quota_raw: 5000000,
          quota_per_unit: 500000,
          currency: 'USD',
          usd_exchange_rate: 7.3
        }
      }
    })])

    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.text()).toContain('$0.0108')
    expect(wrapper.text()).toContain('admin.upstreamConfigs.balance.totalQuota:{"amount":"$10.00"}')
    expect(wrapper.text()).not.toContain('$73.00')
  })

  it('restores the provider rate immediately after the admin override is cleared', async () => {
    mockList([upstreamConfig({
      provider: 'newapi',
      balance_to_cny_rate: null,
      extra: {
        balance_cny: 0.010848,
        currency_to_cny_rate: 1,
        currency_rate_source: 'admin_override',
        upstream_provider_snapshot: {
          provider: 'newapi',
          balance_amount: 0.010848,
          total_amount: 10,
          currency: 'USD',
          usd_exchange_rate: 7.3
        }
      }
    })])

    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.text()).toContain('$0.0792')
    expect(wrapper.text()).toContain('admin.upstreamConfigs.balance.totalQuota:{"amount":"$73.00"}')
  })

  it('uses the last trusted provider rate when a USD snapshot omits its rate', async () => {
    mockList([upstreamConfig({
      provider: 'newapi',
      balance_to_cny_rate: null,
      extra: {
        currency_to_cny_rate: 7.3,
        currency_rate_source: 'provider',
        upstream_provider_snapshot: {
          provider: 'newapi',
          balance_amount: 0.010848,
          total_amount: 10,
          currency: 'USD'
        }
      }
    })])

    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.text()).toContain('$0.0792')
    expect(wrapper.text()).toContain('admin.upstreamConfigs.balance.totalQuota:{"amount":"$73.00"}')
  })

  it('keeps zero balances and labels derived newapi totals as total quota', async () => {
    mockList([upstreamConfig({
      provider: 'newapi',
      extra: {
        upstream_provider_snapshot: {
          version: 1,
          provider: 'newapi',
          balance_amount: 0,
          used_amount: 2.5,
          currency: 'CNY'
        }
      }
    })])

    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.text()).toContain('0.00')
    expect(wrapper.text()).toContain('admin.upstreamConfigs.balance.totalQuota:{"amount":"$2.50"}')
  })

  it('falls back to converted total quota for legacy newapi snapshots', async () => {
    mockList([upstreamConfig({
      provider: 'newapi',
      extra: {
        upstream_provider_snapshot: {
          version: 1,
          provider: 'newapi',
          balance_amount: 1,
          total_quota: 2500000,
          quota_per_unit: 500000,
          quota_display_type: 'USD',
          usd_exchange_rate: 7
        }
      }
    })])

    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.text()).toContain('admin.upstreamConfigs.balance.totalQuota:{"amount":"$35.00"}')
  })

  it('does not label newapi balances as CNY without an explicit exchange rate', async () => {
    mockList([upstreamConfig({
      provider: 'newapi',
      extra: {
        upstream_provider_snapshot: {
          balance_amount: 2,
          total_amount: 10,
          currency: 'USD'
        }
      }
    })])

    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.text()).not.toContain('$2.00')
    expect(wrapper.text()).not.toContain('$10.00')
  })

  it('highlights low CNY balance and renders only the key rate multiplier summary', async () => {
    localStorage.setItem('upstream-config-hidden-columns', JSON.stringify([]))
    localStorage.setItem('upstream-config-hidden-columns-version', '1')
    mockList([upstreamConfig({
      recharge_rate: 2,
      keys: [
        { id: 1, rate_multiplier: 0.8 },
        { id: 2, rate_multiplier: 1.2 }
      ],
      extra: {
        balance_cny: 5,
        total_recharged_cny: 100
      }
    })])

    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.text()).toContain('admin.upstreamConfigs.balance.lowBalance')
    expect(wrapper.text()).toContain('admin.upstreamConfigs.rates.rateMultiplier:{"value":"0.8 - 1.2"}')
    expect(wrapper.text()).not.toContain('admin.upstreamConfigs.rates.raw')
    expect(wrapper.text()).not.toContain('admin.upstreamConfigs.rates.cost')
    expect(wrapper.text()).not.toContain('admin.upstreamConfigs.rates.recharge')
  })

  it('keeps a legal zero key rate in the multiplier summary', async () => {
    localStorage.setItem('upstream-config-hidden-columns', JSON.stringify([]))
    localStorage.setItem('upstream-config-hidden-columns-version', '1')
    mockList([upstreamConfig({
      provider: 'newapi',
      keys: [{ id: 1, rate_multiplier: 0 }]
    })])

    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.text()).toContain('admin.upstreamConfigs.rates.rateMultiplier:{"value":"0"}')
  })

  it('wires pagination events to upstream list API', async () => {
    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('[data-test="page-2"]').trigger('click')
    await flushPromises()

    expect(listMock).toHaveBeenLastCalledWith(2, 20, {
      provider: '', search: '', sort_by: 'id', sort_order: 'asc'
    })

    await wrapper.get('[data-test="page-size-50"]').trigger('click')
    await flushPromises()

    expect(listMock).toHaveBeenLastCalledWith(1, 50, {
      provider: '', search: '', sort_by: 'id', sort_order: 'asc'
    })
  })

  it('debounces search and resets to the first page', async () => {
    vi.useFakeTimers()
    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('[data-test="page-2"]').trigger('click')
    await flushPromises()
    await wrapper.get('input').setValue('kedaya')
    vi.advanceTimersByTime(300)
    await flushPromises()

    expect(listMock).toHaveBeenLastCalledWith(1, 20, {
      provider: '', search: 'kedaya', sort_by: 'id', sort_order: 'asc'
    })
  })

  it('excludes unlimited upstreams and enables a shared start at the override cap', async () => {
    const config = upstreamConfig({
      extra: { keep: 5 },
      scheduler_concurrency: { source: 'unlimited', unlimited: true, limit: 0 }
    })
    mockList([config])
    updateMock.mockResolvedValueOnce(config)
    const wrapper = mountView()
    await flushPromises()
    await wrapper.get('[data-test="edit-upstream"]').trigger('click')
    expect(wrapper.find('[data-test="adaptive-concurrency"]').exists()).toBe(false)
    await wrapper.get('[data-test="scheduler-concurrency-override"]').trigger('click')
    await wrapper.get('[data-test="scheduler-concurrency-override-input"]').setValue('8')
    await wrapper.get('[data-test="adaptive-concurrency-enabled"]').trigger('click')
    expect(wrapper.get('[data-test="adaptive-concurrency-start"]').attributes('max')).toBe('8')
    await wrapper.get('form#upstream-config-form').trigger('submit')
    await flushPromises()
    expect(updateMock.mock.calls[0][1].extra).toEqual({ adaptive_concurrency: { enabled: true, start: 0 } })
  })

  it('observes the provider cap and explicitly disables a saved shared policy', async () => {
    const config = upstreamConfig({
      extra: {
        upstream_concurrency_snapshot: { status: 'current', semantics: 'limited', limit: 4 },
        adaptive_concurrency: { enabled: true, start: 2 }
      },
      scheduler_concurrency: { source: 'override', override: 9, limit: 9, unlimited: false }
    })
    mockList([config])
    updateMock.mockResolvedValueOnce(config)
    const wrapper = mountView()
    await flushPromises()
    await wrapper.get('[data-test="edit-upstream"]').trigger('click')
    const start = wrapper.get('[data-test="adaptive-concurrency-start"]')
    expect(start.attributes('max')).toBe('4')
    expect(start.element).toHaveProperty('value', '2')
    await start.setValue('5')
    await wrapper.get('form#upstream-config-form').trigger('submit')
    expect(updateMock).not.toHaveBeenCalled()
    await wrapper.get('[data-test="adaptive-concurrency-enabled"]').trigger('click')
    await wrapper.get('form#upstream-config-form').trigger('submit')
    await flushPromises()
    expect(updateMock.mock.calls[0][1].extra.adaptive_concurrency).toEqual({ enabled: false, start: 0 })
  })

  it('opens create dialog and submits through BaseDialog footer', async () => {
    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('button.btn-primary').trigger('click')
    await flushPromises()

    expect(wrapper.get('[data-test="dialog-title"]').text()).toBe('admin.upstreamConfigs.dialog.createTitle')

    const dialog = wrapper.get('[data-test="base-dialog"]')
    expect(wrapper.get('[data-test="filters"] select').findAll('option').map((option) => option.attributes('value')))
      .toEqual(['', 'sub2api', 'kedaya', 'newapi', 'other'])
    expect(dialog.find('select').findAll('option').map((option) => option.attributes('value')))
      .toEqual(['sub2api', 'kedaya', 'newapi', 'other'])
    expect(dialog.findAll('button[data-test^="upstream-auth-mode-"]').map((button) => button.attributes('data-test')))
      .toEqual(['upstream-auth-mode-user_login', 'upstream-auth-mode-manual_jwt'])
    await dialog.get('[data-test="upstream-name-input"]').setValue('New Upstream')
    await dialog.get('[data-test="upstream-site-url-input"]').setValue('https://new.example.com')
    await dialog.get('[data-test="upstream-api-url-input"]').setValue('https://api.new.example.com/v1')
    await dialog.get('[data-test="recharge-rate-input"]').setValue('1.2')
    await dialog.get('[data-test="balance-to-cny-rate-input"]').setValue('7.2')
    await wrapper.get('[data-test="proxy-pick"]').trigger('click')
    await dialog.get('[data-test="upstream-email-input"]').setValue('admin@example.com')
    await dialog.get('[data-test="upstream-password-input"]').setValue('secret-password')
    await wrapper.get('form#upstream-config-form').trigger('submit.prevent')
    await flushPromises()

    expect(createMock).toHaveBeenCalledWith(expect.objectContaining({
      name: 'New Upstream',
      site_url: 'https://new.example.com',
      api_url: 'https://api.new.example.com/v1',
      provider: 'sub2api',
      proxy_id: 7,
      recharge_rate: 1.2,
      balance_to_cny_rate: 7.2,
      credentials: {
        sub2api_login_email: 'admin@example.com',
        sub2api_login_password: 'secret-password'
      }
    }))
    expect(syncKeysMock).toHaveBeenCalledWith(11)
    expect(showSuccessMock).toHaveBeenCalledWith('admin.upstreamConfigs.messages.savedAndSynced:{"keys":1,"accounts":2}')
  })

  it('submits newapi username/password and syncs after save', async () => {
    createMock.mockResolvedValueOnce(upstreamConfig({ id: 12, provider: 'newapi' }))
    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('button.btn-primary').trigger('click')
    await flushPromises()

    const dialog = wrapper.get('[data-test="base-dialog"]')
    await dialog.find('select').setValue('newapi')
    await flushPromises()

    expect(dialog.findAll('button[data-test^="upstream-auth-mode-"]').map((button) => button.attributes('data-test')))
      .toEqual(['upstream-auth-mode-user_login', 'upstream-auth-mode-cookie', 'upstream-auth-mode-access_token'])
    expect(dialog.find('[data-test="upstream-email-input"]').exists()).toBe(false)
    await dialog.get('[data-test="upstream-name-input"]').setValue('NewAPI Upstream')
    await dialog.get('[data-test="upstream-site-url-input"]').setValue('https://www.codexapis.com')
    await dialog.get('[data-test="upstream-username-input"]').setValue('owner@example.com')
    await dialog.get('[data-test="upstream-password-input"]').setValue('secret-password')
    await wrapper.get('form#upstream-config-form').trigger('submit.prevent')
    await flushPromises()

    expect(createMock).toHaveBeenCalledWith(expect.objectContaining({
      name: 'NewAPI Upstream',
      site_url: 'https://www.codexapis.com',
      provider: 'newapi',
      auth_mode: 'user_login',
      credentials: {
        newapi_login_username: 'owner@example.com',
        newapi_login_password: 'secret-password'
      }
    }))
    expect(syncKeysMock).toHaveBeenCalledWith(12)
  })

  it('defaults a new Kedaya channel to JWT and submits its single password outside credentials', async () => {
    createMock.mockResolvedValueOnce(upstreamConfig({ id: 13, provider: 'kedaya' }))
    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('button.btn-primary').trigger('click')
    const dialog = wrapper.get('[data-test="base-dialog"]')
    await dialog.get('[data-test="upstream-provider-input"] select').setValue('kedaya')
    const siteInput = dialog.get<HTMLInputElement>('[data-test="upstream-site-url-input"]')
    expect(siteInput.element.readOnly).toBe(true)
    expect(siteInput.element.value).toBe('https://kedaya.ai')
    expect(dialog.find('[data-test="upstream-email-input"]').exists()).toBe(false)
    expect(dialog.findAll('input[type="password"]')).toHaveLength(1)
    await dialog.get('[data-test="upstream-name-input"]').setValue('Kedaya')
    await dialog.get('[data-test="upstream-api-url-input"]').setValue('https://forwarding.example/v1')
    await dialog.get('[data-test="upstream-refresh-token-input"]').setValue('test-refresh-token')
    await dialog.get('[data-test="upstream-kedaya-password-input"]').setValue('test-kedaya-password')
    await wrapper.get('form#upstream-config-form').trigger('submit')
    await flushPromises()

    expect(createMock).toHaveBeenCalledWith(expect.objectContaining({
      provider: 'kedaya',
      site_url: 'https://kedaya.ai',
      api_url: 'https://forwarding.example/v1',
      auth_mode: 'manual_jwt',
      kedaya_password: 'test-kedaya-password',
      credentials: { sub2api_refresh_token: 'test-refresh-token' }
    }))
    expect(syncKeysMock).toHaveBeenCalledWith(13)
  })

  it('keeps an existing Kedaya email login and omits a blank saved password', async () => {
    const config = upstreamConfig({
      provider: 'kedaya',
      site_url: 'https://kedaya.ai',
      auth_mode: 'user_login',
      credentials_status: { has_login_email: true, has_kedaya_password: true }
    })
    mockList([config])
    updateMock.mockResolvedValueOnce(config)
    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('[data-test="edit-upstream"]').trigger('click')
    const dialog = wrapper.get('[data-test="base-dialog"]')
    const password = dialog.get<HTMLInputElement>('[data-test="upstream-kedaya-password-input"]')
    expect(password.element.value).toBe('')
    expect(password.attributes('placeholder')).toBe('admin.upstreamConfigs.fields.keepPasswordPlaceholder')
    expect(dialog.find('[data-test="upstream-email-input"]').exists()).toBe(true)
    await wrapper.get('form#upstream-config-form').trigger('submit')
    await flushPromises()

    expect(updateMock).toHaveBeenCalledWith(10, expect.objectContaining({
      provider: 'kedaya', auth_mode: 'user_login', credentials: {}
    }))
    expect(updateMock.mock.calls[0][1]).not.toHaveProperty('kedaya_password')
  })

  it('converts an official Sub2API channel in place using its saved email', async () => {
    mockList([upstreamConfig({
      site_url: 'https://kedaya.ai/',
      api_url: 'https://forwarding.example/v1',
      auth_mode: 'user_login',
      credentials_status: { has_login_email: true, has_login_password: true }
    })])
    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('[data-test="edit-upstream"]').trigger('click')
    const dialog = wrapper.get('[data-test="base-dialog"]')
    await dialog.get('[data-test="upstream-provider-input"] select').setValue('kedaya')
    const password = dialog.get<HTMLInputElement>('[data-test="upstream-kedaya-password-input"]')
    expect(password.element.required).toBe(true)
    await password.setValue('test-kedaya-password')
    await wrapper.get('form#upstream-config-form').trigger('submit')
    await flushPromises()

    expect(updateMock).toHaveBeenCalledWith(10, expect.objectContaining({
      provider: 'kedaya',
      site_url: 'https://kedaya.ai',
      api_url: 'https://forwarding.example/v1',
      auth_mode: 'user_login',
      kedaya_password: 'test-kedaya-password',
      credentials: {}
    }))
  })

  it('clears an existing API URL while preserving the site URL', async () => {
    mockList([upstreamConfig({ api_url: 'https://api.upstream.example.com/v1' })])
    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('[data-test="edit-upstream"]').trigger('click')
    await flushPromises()

    const dialog = wrapper.get('[data-test="base-dialog"]')
    expect((dialog.get('[data-test="upstream-site-url-input"]').element as HTMLInputElement).value).toBe('https://upstream.example.com')
    expect((dialog.get('[data-test="upstream-api-url-input"]').element as HTMLInputElement).value).toBe('https://api.upstream.example.com/v1')
    await dialog.get('[data-test="upstream-api-url-input"]').setValue('')
    await wrapper.get('form#upstream-config-form').trigger('submit.prevent')
    await flushPromises()

    expect(updateMock).toHaveBeenCalledWith(10, expect.objectContaining({
      site_url: 'https://upstream.example.com',
      api_url: null,
      clear_api_url: true
    }))
  })

  it('fills manual JWT fields from local token helper before saving', async () => {
    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('button.btn-primary').trigger('click')
    await flushPromises()

    const dialog = wrapper.get('[data-test="base-dialog"]')
    await dialog.get('[data-test="upstream-name-input"]').setValue('JWT Upstream')
    await dialog.get('[data-test="upstream-site-url-input"]').setValue('https://jwt.example.com')

    await dialog.get('[data-test="upstream-auth-mode-manual_jwt"]').trigger('click')
    await flushPromises()

    await wrapper.get('[data-test="open-token-assistant"]').trigger('click')
    await flushPromises()

    const accessToken = 'eyJhbGciOiJIUzI1NiJ9.eyJleHAiOjE3ODM1OTgxNTR9.signature'
    const refreshToken = `rt_${'b'.repeat(64)}`
    await wrapper.get('[data-test="token-paste-input"]').setValue([
      `auth_token\t${accessToken}`,
      'auth_user\t{"id":27,"email":"owner@example.com","total_recharged":169.169316}',
      `refresh_token\t${refreshToken}`,
      'token_expires_at\t1783598152643'
    ].join('\n'))
    await wrapper.get('[data-test="apply-token-candidates"]').trigger('click')
    await flushPromises()

    const textareas = wrapper.get('form#upstream-config-form').findAll('textarea')
    expect((textareas[0].element as HTMLTextAreaElement).value).toBe(accessToken)
    expect((textareas[1].element as HTMLTextAreaElement).value).toBe(refreshToken)

    await wrapper.get('form#upstream-config-form').trigger('submit.prevent')
    await flushPromises()

    expect(createMock).toHaveBeenCalledWith(expect.objectContaining({
      name: 'JWT Upstream',
      site_url: 'https://jwt.example.com',
      provider: 'sub2api',
      auth_mode: 'manual_jwt',
      credentials: {
        sub2api_access_token: accessToken,
        sub2api_refresh_token: refreshToken
      }
    }))
    expect(syncKeysMock).toHaveBeenCalledWith(11)
  })

  it('keeps save success visible when the post-save sync fails', async () => {
    syncKeysMock.mockRejectedValueOnce({
      response: {
        data: {
          detail: 'refresh token invalid'
        }
      }
    })
    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('button.btn-primary').trigger('click')
    await flushPromises()

    const dialog = wrapper.get('[data-test="base-dialog"]')
    expect(wrapper.get('[data-test="filters"] select').findAll('option').map((option) => option.attributes('value')))
      .toEqual(['', 'sub2api', 'kedaya', 'newapi', 'other'])
    expect(dialog.find('select').findAll('option').map((option) => option.attributes('value')))
      .toEqual(['sub2api', 'kedaya', 'newapi', 'other'])
    expect(dialog.findAll('button[data-test^="upstream-auth-mode-"]').map((button) => button.attributes('data-test')))
      .toEqual(['upstream-auth-mode-user_login', 'upstream-auth-mode-manual_jwt'])
    await dialog.get('[data-test="upstream-name-input"]').setValue('New Upstream')
    await dialog.get('[data-test="upstream-site-url-input"]').setValue('https://new.example.com')
    await dialog.get('[data-test="upstream-email-input"]').setValue('admin@example.com')
    await dialog.get('[data-test="upstream-password-input"]').setValue('secret-password')
    await wrapper.get('form#upstream-config-form').trigger('submit.prevent')
    await flushPromises()

    expect(createMock).toHaveBeenCalledTimes(1)
    expect(syncKeysMock).toHaveBeenCalledWith(11)
    expect(showErrorMock).toHaveBeenCalledWith('admin.upstreamConfigs.messages.savedButSyncFailed:{"error":"refresh token invalid"}')
  })

  it('uses ConfirmDialog for delete', async () => {
    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('[data-test="more-upstream-actions"]').trigger('click')
    await wrapper.get('[data-test="menu-delete"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-test="confirm-dialog"]').exists()).toBe(true)

    await wrapper.get('[data-test="confirm-delete"]').trigger('click')
    await flushPromises()

    expect(removeMock).toHaveBeenCalledWith(10)
  })

  it('requires explicit cascade confirmation when loaded keys have bindings', async () => {
    mockList([upstreamConfig({
      keys: [
        { id: 21, bound_account_count: 2 },
        { id: 22, bound_account_count: 1 }
      ]
    })])
    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('[data-test="more-upstream-actions"]').trigger('click')
    await wrapper.get('[data-test="menu-delete"]').trigger('click')
    await flushPromises()

    expect(wrapper.get('[data-test="confirm-dialog"]').text()).toContain('"accountCount":3')
    expect(wrapper.get('[data-test="confirm-dialog"]').text()).toContain('"keyCount":2')
    await wrapper.get('[data-test="confirm-delete"]').trigger('click')
    await flushPromises()

    expect(removeMock).toHaveBeenCalledWith(10, { delete_sync_managed_accounts: true })
  })

  it('refreshes after a cascade conflict without showing success or retrying', async () => {
    mockList([upstreamConfig({ keys: [{ id: 21, bound_account_count: 1 }] })])
    removeMock.mockRejectedValueOnce({ response: { data: { message: 'cascade rejected' } } })
    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('[data-test="more-upstream-actions"]').trigger('click')
    await wrapper.get('[data-test="menu-delete"]').trigger('click')
    await wrapper.get('[data-test="confirm-delete"]').trigger('click')
    await flushPromises()

    expect(removeMock).toHaveBeenCalledTimes(1)
    expect(showSuccessMock).not.toHaveBeenCalledWith('admin.upstreamConfigs.messages.deleted')
    expect(showErrorMock).toHaveBeenCalledWith('cascade rejected')
    expect(listMock).toHaveBeenCalledTimes(2)
  })

  it('syncs all upstream configs from toolbar', async () => {
    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('button[title="admin.upstreamConfigs.actions.syncAll"]').trigger('click')
    await flushPromises()

    expect(syncAllKeysMock).toHaveBeenCalledTimes(1)
    expect(showSuccessMock).toHaveBeenCalledWith('admin.upstreamConfigs.messages.syncAllSuccess:{"success":1,"keys":3}')
    expect(listMock).toHaveBeenCalledTimes(2)
  })

  it('opens the batch sync result dialog by run_id', async () => {
    syncAllKeysMock.mockResolvedValueOnce({
      run_id: 99,
      results: [{ config_id: 10, name: 'Sub2API Main', success: true, key_count: 3, updated_account_count: 1 }]
    })
    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('button[title="admin.upstreamConfigs.actions.syncAll"]').trigger('click')
    await flushPromises()

    expect(getSyncRunMock).toHaveBeenCalledWith(99)
    expect(wrapper.get('[data-test="base-dialog"]').attributes('data-width')).toBe('extra-wide')
    expect(wrapper.get('[data-test="sync-run-detail"]').exists()).toBe(true)
  })

  it('loads cost trend and switches between 24h, 7d, and 30d', async () => {
    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('[data-test="open-cost-trend"]').trigger('click')
    await flushPromises()
    expect(getUsageTrendMock).toHaveBeenLastCalledWith(10, '24h')

    await wrapper.get('[data-test="trend-range-7d"]').trigger('click')
    await flushPromises()
    expect(getUsageTrendMock).toHaveBeenLastCalledWith(10, '7d')

    await wrapper.get('[data-test="trend-range-30d"]').trigger('click')
    await flushPromises()
    expect(getUsageTrendMock).toHaveBeenLastCalledWith(10, '30d')
  })

  it('loads a single key rate trend and switches ranges', async () => {
    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('[data-test="open-rate-trend"]').trigger('click')
    await flushPromises()

    expect(listKeyRateTrendKeysMock).toHaveBeenCalledWith(10)
    expect(getKeyRateTrendMock).toHaveBeenLastCalledWith(10, 7, '24h')
    expect(wrapper.get('[data-test="key-rate-trend-chart"]').exists()).toBe(true)

    await wrapper.get('[data-test="rate-trend-range-7d"]').trigger('click')
    await flushPromises()
    expect(getKeyRateTrendMock).toHaveBeenLastCalledWith(10, 7, '7d')
  })

  it('submits NewAPI cookie authentication without exposing saved credentials', async () => {
    createMock.mockResolvedValueOnce(upstreamConfig({ id: 12, provider: 'newapi', auth_mode: 'cookie' }))
    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('button.btn-primary').trigger('click')
    const dialog = wrapper.get('[data-test="base-dialog"]')
    await dialog.findAll('select')[0].setValue('newapi')
    await dialog.get('[data-test="upstream-auth-mode-cookie"]').trigger('click')
    await dialog.get('[data-test="upstream-name-input"]').setValue('NewAPI Cookie')
    await dialog.get('[data-test="upstream-site-url-input"]').setValue('https://newapi.example.com')
    await dialog.get('[data-test="upstream-newapi-user-id-input"]').setValue('7')
    await dialog.get('[data-test="upstream-newapi-cookie-input"]').setValue('session=secret')
    await dialog.find('form').trigger('submit')
    await flushPromises()

    expect(createMock).toHaveBeenCalledWith(expect.objectContaining({
      provider: 'newapi',
      auth_mode: 'cookie',
      credentials: {
        newapi_cookie: 'session=secret',
        newapi_user_id: '7'
      }
    }))
  })

  it('submits NewAPI PAT authentication without requiring a user ID', async () => {
    createMock.mockResolvedValueOnce(upstreamConfig({ id: 13, provider: 'newapi', auth_mode: 'access_token' }))
    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('button.btn-primary').trigger('click')
    const dialog = wrapper.get('[data-test="base-dialog"]')
    await dialog.findAll('select')[0].setValue('newapi')
    await dialog.get('[data-test="upstream-auth-mode-access_token"]').trigger('click')
    await dialog.get('[data-test="upstream-name-input"]').setValue('NewAPI PAT')
    await dialog.get('[data-test="upstream-site-url-input"]').setValue('https://newapi.example.com')
    expect(dialog.get('[data-test="upstream-newapi-user-id-input"]').attributes('required')).toBeUndefined()
    await dialog.get('[data-test="upstream-newapi-access-token-input"]').setValue('nap_test_access_token')
    await dialog.find('form').trigger('submit')
    await flushPromises()

    expect(createMock).toHaveBeenCalledWith(expect.objectContaining({
      provider: 'newapi',
      auth_mode: 'access_token',
      credentials: { newapi_access_token: 'nap_test_access_token' }
    }))
  })

  it('opens row cost trend with the row id and uses an extra-wide dialog', async () => {
    mockList([upstreamConfig({ id: 42 })])
    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('[data-test="row-cost-trend"]').trigger('click')
    await flushPromises()

    expect(getUsageTrendMock).toHaveBeenCalledWith(42, '24h')
    expect(wrapper.get('[data-test="base-dialog"]').attributes('data-width')).toBe('extra-wide')
  })

  it('loads the complete upstream list while opening a row trend', async () => {
    listMock
      .mockReset()
      .mockResolvedValueOnce({
        items: [upstreamConfig({ id: 42, name: 'Visible Row' })],
        total: 1,
        page: 1,
        page_size: 20,
        pages: 1
      })
      .mockResolvedValueOnce({
      items: [upstreamConfig({ id: 42, name: 'Visible Row' }), upstreamConfig({ id: 43, name: 'Another Upstream' })],
      total: 2,
      page: 1,
      page_size: 200,
      pages: 1
      })
    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('[data-test="row-cost-trend"]').trigger('click')
    await flushPromises()

    expect(listMock).toHaveBeenLastCalledWith(1, 200, {})
    expect(wrapper.get('[data-test="trend-upstream-select"]').findAll('option')).toHaveLength(2)
    expect(getUsageTrendMock).toHaveBeenCalledWith(42, '24h')
  })

  it('loads events and incidents for the selected upstream', async () => {
    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('[data-test="open-upstream-events"]').trigger('click')
    await flushPromises()

    expect(listEventsMock).toHaveBeenCalledWith(10, 50, 0)
    expect(listIncidentsMock).toHaveBeenCalledWith(10, 'open', 50, 0)
    expect(listBalanceHistoryMock).toHaveBeenCalledWith(10, 50, 0)
    expect(wrapper.get('[data-test="base-dialog"]').attributes('data-width')).toBe('wide')
  })

  it('localizes unknown upstream enums and never renders the backend message', async () => {
    listEventsMock.mockResolvedValueOnce({
      items: [{
        id: 1,
        config_id: 10,
        type: 'new_backend_event_type',
        severity: 'unexpected_severity',
        message: 'Upstream internal exception in English',
        payload: {},
        created_at: '2026-07-10T00:00:00Z'
      }],
      total: 1
    })
    listIncidentsMock.mockResolvedValueOnce({
      items: [{
        id: 2,
        config_id: 10,
        type: 'new_incident_type',
        status: 'open',
        opened_at: '2026-07-10T00:00:00Z',
        last_observed_at: '2026-07-10T00:00:00Z'
      }],
      total: 1
    })

    const wrapper = mountView()
    await flushPromises()
    await wrapper.get('[data-test="open-upstream-events"]').trigger('click')
    await flushPromises()

    expect(wrapper.text()).toContain('admin.upstreamConfigs.operations.eventTypes.unknown')
    expect(wrapper.text()).toContain('admin.upstreamConfigs.operations.incidentTypes.unknown')
    expect(wrapper.text()).toContain('admin.upstreamConfigs.operations.severity.unknown')
    expect(wrapper.text()).not.toContain('new_backend_event_type')
    expect(wrapper.text()).not.toContain('unexpected_severity')
    expect(wrapper.text()).not.toContain('Upstream internal exception in English')
  })

  it('loads every operation config page and deduplicates ids', async () => {
    const firstPage = Array.from({ length: 200 }, (_, index) => upstreamConfig({ id: index + 1, name: `Upstream ${index + 1}` }))
    listMock
      .mockResolvedValueOnce({ items: [upstreamConfig()], total: 1, page: 1, page_size: 20, pages: 1 })
      .mockResolvedValueOnce({ items: firstPage, total: 201, page: 1, page_size: 200, pages: 2 })
      .mockResolvedValueOnce({ items: [upstreamConfig({ id: 200 }), upstreamConfig({ id: 201 })], total: 201, page: 2, page_size: 200, pages: 2 })
    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('[data-test="open-cost-trend"]').trigger('click')
    await flushPromises()

    expect(listMock).toHaveBeenNthCalledWith(2, 1, 200, {})
    expect(listMock).toHaveBeenNthCalledWith(3, 2, 200, {})
    const options = wrapper.get('[data-test="trend-upstream-select"]').findAll('option')
    expect(options).toHaveLength(201)
  })

  it('renders newapi history as balance plus total used', async () => {
    mockList([upstreamConfig({ provider: 'newapi' })])
    listBalanceHistoryMock.mockResolvedValueOnce({
      items: [{
        id: 1,
        config_id: 10,
        provider: 'newapi',
        balance_cny: 0.010848,
        used_cny: 9.989152,
        total_recharged_cny: 10,
        currency_source: 'USD',
        currency_rate_source: 'admin_override',
        observed_at: '2026-07-11T06:30:40Z'
      }],
      total: 1
    })
    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('[data-test="open-upstream-events"]').trigger('click')
    await flushPromises()

    expect(wrapper.text()).toContain('admin.upstreamConfigs.balance.totalUsed:{"amount":"$9.9892"}')
    expect(wrapper.text()).not.toContain('admin.upstreamConfigs.balance.totalRecharged:{"amount":"$10.00"}')
  })

  it('updates all upstream settings including the compliance declaration', async () => {
    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('[data-test="open-upstream-settings"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-test="base-dialog"]').attributes('data-width')).toBe('normal')
    expect((wrapper.get('[data-test="sub2api-not-in-cn-confirmed"]').element as HTMLInputElement).checked).toBe(false)
    await wrapper.get('[data-test="low-balance-threshold-input"]').setValue('20')
    await wrapper.get('[data-test="sub2api-not-in-cn-confirmed"]').setValue(true)
    await wrapper.get('[data-test="upstream-settings-form"]').trigger('submit.prevent')
    await flushPromises()

    expect(updateSettingsMock).toHaveBeenCalledWith({
      balance_low_threshold_cny: 20,
      sub2api_not_in_cn_confirmed: true,
      cost_included_group_ids: []
    })
    expect(showSuccessMock).toHaveBeenCalledWith('admin.upstreamConfigs.messages.settingsSaved')
  })

  it('renders cost groups with platform and subscription type in a bounded multi-select', async () => {
    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('[data-test="open-upstream-settings"]').trigger('click')
    await flushPromises()

    expect(groupsMock).toHaveBeenCalledOnce()
    expect(wrapper.get('[data-test="cost-groups-select"] select').attributes('multiple')).toBeDefined()
    expect(wrapper.get('[data-test="cost-groups-selected-summary"]').text()).toBe('admin.upstreamConfigs.settings.noGroupsSelected')
    expect(wrapper.text()).toContain('GPT 稳定')
    expect(wrapper.text()).toContain('Claude 订阅')
    expect(wrapper.text()).toContain('admin.upstreamConfigs.settings.public')
    expect(wrapper.text()).toContain('admin.upstreamConfigs.settings.exclusive')
    expect(wrapper.findAll('[data-test="platform-badge"]').some((badge) => badge.attributes('data-platform') === 'openai')).toBe(true)
    expect(wrapper.findAll('[data-test="platform-badge"]').some((badge) => badge.attributes('data-platform') === 'anthropic')).toBe(true)
    expect(wrapper.text()).toContain('admin.upstreamConfigs.settings.inactiveGroup')
  })

  it('keeps selected deleted cost group ids when saving', async () => {
    getSettingsMock.mockResolvedValue({
      balance_low_threshold_cny: 10,
      sub2api_not_in_cn_confirmed: false,
      cost_included_group_ids: [2, 99]
    })
    updateSettingsMock.mockResolvedValueOnce({
      balance_low_threshold_cny: 10,
      sub2api_not_in_cn_confirmed: false,
      cost_included_group_ids: [2, 99]
    })
    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('[data-test="open-upstream-settings"]').trigger('click')
    await flushPromises()

    expect(wrapper.get('[data-test="cost-groups-selected-summary"]').text()).toBe('admin.upstreamConfigs.settings.selectedGroups:{"count":2}')
    expect(wrapper.text()).toContain('admin.upstreamConfigs.settings.deletedGroup')
    await wrapper.get('[data-test="upstream-settings-form"]').trigger('submit.prevent')
    await flushPromises()

    expect(updateSettingsMock).toHaveBeenCalledWith(expect.objectContaining({ cost_included_group_ids: [2, 99] }))
  })

  it('explicitly saves a false compliance declaration', async () => {
    getSettingsMock.mockResolvedValue({ balance_low_threshold_cny: 10, sub2api_not_in_cn_confirmed: true })
    updateSettingsMock.mockResolvedValueOnce({ balance_low_threshold_cny: 10, sub2api_not_in_cn_confirmed: false })
    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('[data-test="open-upstream-settings"]').trigger('click')
    await flushPromises()
    const checkbox = wrapper.get('[data-test="sub2api-not-in-cn-confirmed"]')
    expect((checkbox.element as HTMLInputElement).checked).toBe(true)
    await checkbox.setValue(false)
    await wrapper.get('[data-test="upstream-settings-form"]').trigger('submit.prevent')
    await flushPromises()

    expect(updateSettingsMock).toHaveBeenCalledWith({
      balance_low_threshold_cny: 10,
      sub2api_not_in_cn_confirmed: false,
      cost_included_group_ids: []
    })
  })

  it('does not expose or submit stale settings when reloading fails', async () => {
    getSettingsMock
      .mockResolvedValueOnce({ balance_low_threshold_cny: 10, sub2api_not_in_cn_confirmed: true })
      .mockRejectedValueOnce(new Error('settings unavailable'))
    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('[data-test="open-upstream-settings"]').trigger('click')
    await flushPromises()

    expect(wrapper.find('[data-test="upstream-settings-form"]').exists()).toBe(false)
    expect(wrapper.get('[data-test="upstream-settings-unavailable"]').exists()).toBe(true)
    expect(updateSettingsMock).not.toHaveBeenCalled()
  })

  it('prevents settings dialog close while saving', async () => {
    const pending = deferred<{ balance_low_threshold_cny: number; sub2api_not_in_cn_confirmed: boolean }>()
    updateSettingsMock.mockReturnValueOnce(pending.promise)
    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('[data-test="open-upstream-settings"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-test="upstream-settings-form"]').trigger('submit.prevent')
    await wrapper.get('[data-test="dialog-close"]').trigger('click')

    expect(wrapper.get('[data-test="base-dialog"]').exists()).toBe(true)
    expect(wrapper.get('[data-test="base-dialog"]').attributes('data-close-on-escape')).toBe('false')
    expect(wrapper.get('[data-test="base-dialog"]').attributes('data-show-close-button')).toBe('false')

    pending.resolve({ balance_low_threshold_cny: 10, sub2api_not_in_cn_confirmed: false })
    await flushPromises()
  })

  it('opens the extra-wide key management dialog from a direct row action', async () => {
    listKeysMock.mockResolvedValueOnce([{
      id: 21,
      upstream_config_id: 10,
      name: 'Primary key',
      key_status: { has_key: true, suffix: '1234' },
      upstream_group_id: null,
      upstream_group_name: '',
      detected_platform: 'anthropic',
      platform: 'openai',
      platform_source: 'auto',
      platform_detection_status: 'detected',
      bound_account_count: 2,
      status: 'active',
      created_at: '',
      updated_at: '2026-07-14T01:02:03Z'
    }])
    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('[data-test="row-key-management"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-test="key-management-platform-tab"]').trigger('click')

    expect(listKeysMock).toHaveBeenCalledWith(10)
    expect(
      wrapper.get('[data-test="key-management-dialog"]').element
        .closest('[data-test="base-dialog"]')
        ?.getAttribute('data-width')
    ).toBe('extra-wide')
    const platformTable = wrapper.findAll('[data-test="data-table"]').find((table) =>
      table.get('[data-test="columns"]').text().startsWith('key,group,detected_platform')
    )
    expect(platformTable?.get('[data-test="columns"]').text()).toBe(
      'key,group,detected_platform,platform,source,bound_account_count,status,base_url'
    )
    expect(wrapper.text()).toContain('••••1234')
    expect(wrapper.text()).toContain('admin.upstreamConfigs.keyPlatforms.unassignedGroup')
    expect(wrapper.findAll('[data-test="platform-badge"]').some((badge) =>
      badge.attributes('data-platform') === 'anthropic'
    )).toBe(true)
    expect(wrapper.find('[data-test="selected-platform-check"]').exists()).toBe(true)
    expect(wrapper.text()).not.toContain('admin.upstreamConfigs.keyPlatforms.status.conflict')
  })

  it('opens an in-app Base URL dialog and saves the key URL', async () => {
    listKeysMock.mockResolvedValueOnce([{
      id: 21,
      upstream_config_id: 10,
      name: 'Primary key',
      base_url: null,
      platform: 'openai',
      bound_account_count: 0,
      status: 'active',
      created_at: '',
      updated_at: '2026-07-14T01:02:03Z'
    }])
    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('[data-test="row-key-management"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-test="key-management-platform-tab"]').trigger('click')
    const setButton = wrapper.findAll('button').find((button) => button.text() === 'common.set')
    expect(setButton).toBeTruthy()
    await setButton!.trigger('click')

    expect(wrapper.get('[data-test="key-base-url-input"]').exists()).toBe(true)
    await wrapper.get('[data-test="key-base-url-input"]').setValue('https://image.example.com/v1')
    await wrapper.get('[data-test="key-base-url-form"]').trigger('submit')
    await flushPromises()

    expect(updateKeyBaseURLMock).toHaveBeenCalledWith(10, 21, {
      base_url: 'https://image.example.com/v1',
      expected_updated_at: '2026-07-14T01:02:03Z'
    })
    expect(wrapper.find('[data-test="key-base-url-input"]').exists()).toBe(false)
    expect(showSuccessMock).toHaveBeenCalledWith('admin.upstreamConfigs.keyPlatforms.updated')
  })

  it('binds a missing credential by remote ID and keeps other unresolved keys visible', async () => {
    const missingKey = {
      id: 0,
      upstream_config_id: 10,
      remote_key_id: 100,
      name: 'New upstream key',
      key_masked: 'sk-abc***',
      credential_status: 'missing',
      platform: 'openai',
      status: 'active',
      created_at: '',
      updated_at: ''
    }
    listKeysMock.mockResolvedValueOnce([
      missingKey,
      { ...missingKey, remote_key_id: 200, name: 'Second upstream key' }
    ])
    bindKeyCredentialMock.mockResolvedValueOnce({
      ...missingKey,
      id: 21,
      credential_status: 'bound'
    })
    const wrapper = mountView()
    await flushPromises()
    await wrapper.get('[data-test="row-key-management"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-test="key-management-platform-tab"]').attributes('aria-selected')).toBe('true')
    expect(wrapper.findAll('[data-test="key-credential-status"]')).toHaveLength(2)

    await wrapper.get('[data-test="key-credential-bind-100"]').trigger('click')
    const input = wrapper.get('[data-test="key-credential-input"]')
    expect(input.attributes('type')).toBe('password')
    await input.setValue('sk-abc-test-only')
    await wrapper.get('[data-test="key-credential-form"]').trigger('submit')
    await flushPromises()

    expect(bindKeyCredentialMock).toHaveBeenCalledWith(10, 100, 'sk-abc-test-only', expect.anything())
    expect(wrapper.find('[data-test="key-credential-input"]').exists()).toBe(false)
    expect(wrapper.findAll('[data-test="key-credential-status"]')).toHaveLength(1)
    expect(wrapper.get('[data-test="key-credential-bind-200"]').exists()).toBe(true)
    expect(showSuccessMock).toHaveBeenCalledWith('admin.upstreamConfigs.keyManagement.credentials.saved')
  })

  it('confirms Base URL clearing in-app without using window.confirm', async () => {
    listKeysMock.mockResolvedValueOnce([{
      id: 21,
      upstream_config_id: 10,
      name: 'Primary key',
      base_url: 'https://image.example.com/v1',
      platform: 'openai',
      bound_account_count: 0,
      status: 'active',
      created_at: '',
      updated_at: '2026-07-14T01:02:03Z'
    }])
    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('[data-test="row-key-management"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-test="key-management-platform-tab"]').trigger('click')
    const clearButton = wrapper.findAll('button').find((button) => button.text() === 'common.clear')
    expect(clearButton).toBeTruthy()
    await clearButton!.trigger('click')
    expect(wrapper.get('[data-test="confirm-dialog"]').exists()).toBe(true)
    await wrapper.get('[data-test="confirm-dialog"] [data-test="confirm-delete"]').trigger('click')
    await flushPromises()

    expect(updateKeyBaseURLMock).toHaveBeenCalledWith(10, 21, {
      clear_base_url: true,
      expected_updated_at: '2026-07-14T01:02:03Z'
    })
  })

  it('updates a key platform without disabling bindings on the normal path', async () => {
    listKeysMock.mockResolvedValueOnce([{
      id: 21,
      upstream_config_id: 10,
      name: 'Primary key',
      platform: 'openai',
      detected_platform: 'anthropic',
      bound_account_count: 0,
      status: 'active',
      created_at: '',
      updated_at: '2026-07-14T01:02:03Z'
    }])
    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('[data-test="row-key-management"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-test="key-management-platform-tab"]').trigger('click')
    await wrapper.get('[data-test="key-platform-select-21"] select').setValue('anthropic')
    await flushPromises()

    expect(updateKeyPlatformMock).toHaveBeenCalledTimes(1)
    expect(updateKeyPlatformMock).toHaveBeenCalledWith(10, 21, {
      platform: 'anthropic',
      expected_updated_at: '2026-07-14T01:02:03Z'
    })
    expect(wrapper.find('[data-test="confirm-dialog"]').exists()).toBe(false)
    expect(showSuccessMock).toHaveBeenCalledWith('admin.upstreamConfigs.keyPlatforms.updated')
  })

  it('renders unassigned and explicit conflict states from backend evidence', async () => {
    listKeysMock.mockResolvedValueOnce([
      {
        id: 21,
        upstream_config_id: 10,
        name: 'Unassigned key',
        platform: null,
        platform_source: 'unassigned',
        platform_detection_status: 'unresolved',
        bound_account_count: 0,
        status: 'active',
        created_at: '',
        updated_at: '2026-07-14T01:02:03Z'
      },
      {
        id: 22,
        upstream_config_id: 10,
        name: 'Conflicting key',
        platform: 'openai',
        detected_platform: 'anthropic',
        platform_source: 'manual',
        platform_detection_status: 'conflict',
        bound_account_count: 1,
        status: 'active',
        created_at: '',
        updated_at: '2026-07-14T01:02:04Z'
      }
    ])
    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('[data-test="row-key-management"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-test="key-management-platform-tab"]').trigger('click')

    expect(wrapper.get('[data-test="key-platform-select-21"]').attributes('placeholder')).toBe(
      'admin.upstreamConfigs.keyPlatforms.unassignedPlatform'
    )
    expect(wrapper.text()).toContain('admin.upstreamConfigs.keyPlatforms.sources.unassigned')
    expect(wrapper.text()).toContain('admin.upstreamConfigs.keyPlatforms.status.unresolved')
    expect(wrapper.text()).toContain('admin.upstreamConfigs.keyPlatforms.status.conflict')
    expect(wrapper.text()).toContain('admin.upstreamConfigs.keyPlatforms.conflict')
  })

  it('renders NewAPI diagnostics and falls back to the legacy evidence field', async () => {
    listKeysMock.mockResolvedValueOnce([
      {
        id: 21,
        upstream_config_id: 10,
        name: 'NewAPI unresolved key',
        platform: null,
        platform_source: 'unassigned',
        platform_detection_status: 'unresolved',
        extra: {
          newapi_platform_evidence: {
            status: 'unknown',
            reason: 'group_exists_without_pricing_binding',
            group_match_mode: 'normalized_name',
            matched_pricing_records: 0,
            matched_models: ['gpt-5.4', 'gpt-5.5']
          }
        },
        bound_account_count: 0,
        status: 'active',
        created_at: '',
        updated_at: '2026-07-14T01:02:03Z'
      },
      {
        id: 22,
        upstream_config_id: 10,
        name: 'Legacy evidence key',
        platform: null,
        platform_source: 'unassigned',
        platform_detection_status: 'unresolved',
        extra: {
          upstream_platform_evidence: {
            status: 'unknown',
            reason: 'pricing_unavailable',
            matched_pricing_records: 3,
            matched_models: ['custom-model']
          }
        },
        bound_account_count: 0,
        status: 'active',
        created_at: '',
        updated_at: '2026-07-14T01:02:04Z'
      }
    ])
    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('[data-test="row-key-management"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-test="key-management-platform-tab"]').trigger('click')

    const newapiDiagnostics = wrapper.get('[data-test="key-platform-diagnostics-21"]')
    expect(newapiDiagnostics.text()).toContain('admin.upstreamConfigs.keyPlatforms.diagnostics.reason')
    expect(newapiDiagnostics.text()).toContain('admin.upstreamConfigs.keyPlatforms.diagnostics.reasons.group_exists_without_pricing_binding')
    expect(newapiDiagnostics.text()).toContain('admin.upstreamConfigs.keyPlatforms.diagnostics.matchModes.normalized_name')
    expect(newapiDiagnostics.text()).toContain('0')
    expect(newapiDiagnostics.text()).toContain('gpt-5.4, gpt-5.5')
    expect(newapiDiagnostics.attributes('title')).toContain('pricingMatches')

    const legacyDiagnostics = wrapper.get('[data-test="key-platform-diagnostics-22"]')
    expect(legacyDiagnostics.text()).toContain('admin.upstreamConfigs.keyPlatforms.diagnostics.reasons.pricing_unavailable')
    expect(legacyDiagnostics.text()).toContain('3')
    expect(legacyDiagnostics.text()).toContain('custom-model')
  })

  it('requires confirmation before retrying a 409 with bound-account disabling', async () => {
    listKeysMock.mockResolvedValueOnce([{
      id: 21,
      upstream_config_id: 10,
      name: 'Primary key',
      platform: 'openai',
      detected_platform: 'anthropic',
      bound_account_count: 2,
      status: 'active',
      created_at: '',
      updated_at: '2026-07-14T01:02:03Z'
    }])
    updateKeyPlatformMock
      .mockRejectedValueOnce({
        status: 409,
        reason: 'UPSTREAM_KEY_PLATFORM_BOUND_ACCOUNT_CONFLICT',
        metadata: { bound_account_count: '3' }
      })
      .mockResolvedValueOnce({ id: 21, platform: 'anthropic', bound_account_count: 0, status: 'active' })
    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('[data-test="row-key-management"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-test="key-management-platform-tab"]').trigger('click')
    await wrapper.get('[data-test="key-platform-select-21"] select').setValue('anthropic')
    await flushPromises()

    expect(updateKeyPlatformMock).toHaveBeenNthCalledWith(1, 10, 21, {
      platform: 'anthropic',
      expected_updated_at: '2026-07-14T01:02:03Z'
    })
    expect(wrapper.get('[data-test="confirm-dialog"]').text()).toContain('"count":3')
    expect(updateKeyPlatformMock).toHaveBeenCalledTimes(1)

    await wrapper.get('[data-test="confirm-delete"]').trigger('click')
    await flushPromises()

    expect(updateKeyPlatformMock).toHaveBeenNthCalledWith(2, 10, 21, {
      platform: 'anthropic',
      expected_updated_at: '2026-07-14T01:02:03Z',
      disable_bound_accounts: true
    })
    expect(wrapper.find('[data-test="confirm-dialog"]').exists()).toBe(false)
  })

  it('reloads a stale 409 instead of offering a destructive retry', async () => {
    const staleKey = {
      id: 21,
      upstream_config_id: 10,
      name: 'Primary key',
      platform: 'openai',
      detected_platform: 'anthropic',
      bound_account_count: 2,
      status: 'active',
      created_at: '',
      updated_at: '2026-07-14T01:02:03Z'
    }
    listKeysMock
      .mockResolvedValueOnce([staleKey])
      .mockResolvedValueOnce([{ ...staleKey, platform: 'gemini', updated_at: '2026-07-14T01:03:00Z' }])
    updateKeyPlatformMock.mockRejectedValueOnce({
      status: 409,
      reason: 'UPSTREAM_KEY_PLATFORM_STALE',
      metadata: { current_updated_at: '2026-07-14T01:03:00Z' }
    })
    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('[data-test="row-key-management"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-test="key-management-platform-tab"]').trigger('click')
    await wrapper.get('[data-test="key-platform-select-21"] select').setValue('anthropic')
    await flushPromises()

    expect(updateKeyPlatformMock).toHaveBeenCalledTimes(1)
    expect(listKeysMock).toHaveBeenCalledTimes(2)
    expect(wrapper.find('[data-test="confirm-dialog"]').exists()).toBe(false)
    expect(showErrorMock).toHaveBeenCalledWith('admin.upstreamConfigs.keyPlatforms.stale')
  })

  it('shows final image costs by default for Sub2API and supports issue filtering', async () => {
    listKeysMock.mockResolvedValueOnce([
      {
        id: 21,
        upstream_config_id: 10,
        name: 'Image key',
        key_status: { has_key: true, suffix: '1234' },
        upstream_group_id: 8,
        upstream_group_name: 'Images',
        platform: 'openai',
        image_pricing: {
          supported: true,
          status: 'partial',
          stale: false,
          currency: 'USD',
          final_cost_1k: 0,
          final_cost_2k: 0.201,
          final_cost_4k: null,
          observed_at: '2026-07-21T01:02:03Z'
        },
        status: 'active',
        created_at: '',
        updated_at: '2026-07-21T01:02:03Z'
      },
      {
        id: 22,
        upstream_config_id: 10,
        name: 'Text key',
        platform: 'openai',
		status: 'active',
		created_at: '',
		updated_at: '2026-07-21T01:02:04Z'
	  },
	  {
		id: 23,
		upstream_config_id: 10,
		name: 'Healthy disabled',
		platform: 'openai',
		image_pricing: {
		  supported: false,
		  status: 'disabled',
		  stale: false,
		  currency: 'USD',
		  final_cost_1k: null,
		  final_cost_2k: null,
		  final_cost_4k: null,
		  observed_at: '2026-07-21T01:02:05Z'
		},
		status: 'active',
		created_at: '',
		updated_at: '2026-07-21T01:02:05Z'
	  },
	  {
		id: 24,
		upstream_config_id: 10,
		name: 'Stale disabled',
		platform: 'openai',
		image_pricing: {
		  supported: false,
		  status: 'disabled',
		  stale: true,
		  currency: 'USD',
		  final_cost_1k: null,
		  final_cost_2k: null,
		  final_cost_4k: null,
		  observed_at: '2026-07-20T01:02:05Z'
		},
		status: 'active',
		created_at: '',
		updated_at: '2026-07-21T01:02:06Z'
	  }
	])
    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('[data-test="row-key-management"]').trigger('click')
    await flushPromises()

    expect(wrapper.get('[data-test="key-management-image-tab"]').attributes('aria-selected')).toBe('true')
    expect(wrapper.text()).toContain('$0.0000')
    expect(wrapper.text()).toContain('$0.2010')
    expect(wrapper.text()).toContain('admin.upstreamConfigs.keyManagement.imagePricing.upstreamDefault')
    expect(wrapper.text()).toContain('admin.upstreamConfigs.keyManagement.status.partial')
    expect(wrapper.text()).not.toContain('Text key')

	await wrapper.get('[data-test="key-management-filter"] select').setValue('issues')
	await flushPromises()
	expect(wrapper.text()).toContain('Text key')
	expect(wrapper.text()).toContain('Stale disabled')
	expect(wrapper.text()).not.toContain('Healthy disabled')
  })

  it('opens platform assignment by default for non-Sub2API upstreams', async () => {
    mockList([upstreamConfig({ provider: 'newapi' })])
    listKeysMock.mockResolvedValueOnce([])
    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('[data-test="row-key-management"]').trigger('click')
    await flushPromises()

    expect(wrapper.find('[data-test="key-management-image-tab"]').exists()).toBe(false)
    expect(wrapper.get('[data-test="key-management-platform-tab"]').attributes('aria-selected')).toBe('true')
  })

  it('provides complete key platform locale labels in both languages', () => {
    expect(zhUpstreamConfigs.upstreamConfigs.actions.keyPlatforms).toBe('Key 平台')
    expect(zhUpstreamConfigs.upstreamConfigs.keyPlatforms.unassignedGroup).toBe('未分配')
    expect(zhUpstreamConfigs.upstreamConfigs.keyPlatforms.status.conflict).toBe('冲突')
    expect(enUpstreamConfigs.upstreamConfigs.actions.keyPlatforms).toBe('Key Platforms')
    expect(enUpstreamConfigs.upstreamConfigs.keyPlatforms.disableBindingsConfirm).toBe('Disable and retry')
    expect(zhUpstreamConfigs.upstreamConfigs.actions.keyManagement).toBe('Key 管理')
    expect(enUpstreamConfigs.upstreamConfigs.keyManagement.status.stale).toBe('Stale')
  })
})
