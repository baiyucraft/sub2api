import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'

import AccountsView from '../AccountsView.vue'

const {
  listAccounts,
  listWithEtag,
  getBatchTodayStats,
  getBatchQualityStats,
  getAllProxies,
  getAllGroups
} = vi.hoisted(() => ({
  listAccounts: vi.fn(),
  listWithEtag: vi.fn(),
  getBatchTodayStats: vi.fn(),
  getBatchQualityStats: vi.fn(),
  getAllProxies: vi.fn(),
  getAllGroups: vi.fn()
}))

vi.mock('@/api/admin', () => ({
  adminAPI: {
    accounts: {
      list: listAccounts,
      listWithEtag,
      getBatchTodayStats,
      getBatchQualityStats,
      getUpstreamBillingProbeSettings: vi.fn().mockResolvedValue({ enabled: true, interval_minutes: 30 }),
      delete: vi.fn(),
      batchClearError: vi.fn(),
      batchRefresh: vi.fn(),
      toggleSchedulable: vi.fn()
    },
    proxies: {
      getAllWithCount: getAllProxies
    },
    groups: {
      getAll: getAllGroups
    }
  }
}))

vi.mock('@/stores/app', () => ({
  useAppStore: () => ({
    showError: vi.fn(),
    showSuccess: vi.fn(),
    showInfo: vi.fn()
  })
}))

vi.mock('@/stores/auth', () => ({
  useAuthStore: () => ({
    token: 'test-token'
  })
}))

vi.mock('vue-i18n', async () => {
  const actual = await vi.importActual<typeof import('vue-i18n')>('vue-i18n')
  const { default: locale } = await import('@/i18n/locales/zh/admin/accounts')
  const { default: upstream } = await import('@/i18n/locales/zh/admin/upstreamManagement')
  const i18n = actual.createI18n({
    legacy: false,
    locale: 'zh',
    messages: { zh: { admin: { ...upstream, accounts: { schedulerScore: locale.accounts.schedulerScore } } } },
    missingWarn: false,
    fallbackWarn: false
  })
  return {
    ...actual,
    useI18n: () => i18n.global
  }
})

// Render the scheduler-score cell slot for every row so the fallback logic is observable.
const DataTableStub = {
  props: ['columns', 'data'],
  template: `
    <div data-test="data-table">
      <div v-for="row in data" :key="row.id" :data-test="'scheduler-score-' + row.id">
        <slot name="cell-scheduler_score" :row="row" />
      </div>
    </div>
  `
}

function mountView() {
  return mount(AccountsView, {
    global: {
      stubs: {
        AppLayout: { template: '<div><slot /></div>' },
        TablePageLayout: {
          template: '<div><slot name="filters" /><slot name="table" /><slot name="pagination" /></div>'
        },
        Teleport: true,
        DataTable: DataTableStub,
        HelpTooltip: true,
        Pagination: {
          name: 'Pagination',
          emits: ['update:page', 'update:pageSize'],
          template: '<button data-test="next-page" @click="$emit(\'update:page\', 2)">next</button>'
        },
        ConfirmDialog: true,
        AccountTableActions: { template: '<div><slot name="beforeCreate" /><slot name="after" /></div>' },
        AccountTableFilters: { template: '<div></div>' },
        AccountBulkActionsBar: true,
        AccountActionMenu: true,
        ImportDataModal: true,
        ReAuthAccountModal: true,
        AccountTestModal: true,
        AccountStatsModal: true,
        ScheduledTestsPanel: true,
        SyncFromCrsModal: true,
        TempUnschedStatusModal: true,
        ErrorPassthroughRulesModal: true,
        TLSFingerprintProfilesModal: true,
        CreateAccountModal: true,
        EditAccountModal: true,
        BulkEditAccountModal: true,
        PlatformTypeBadge: true,
        AccountCapacityCell: true,
        AccountStatusIndicator: true,
        AccountTodayStatsCell: true,
        AccountGroupsCell: true,
        AccountUsageCell: true,
        Icon: true
      }
    }
  })
}

const baseAccount = {
  platform: 'openai',
  type: 'apikey',
  status: 'active',
  schedulable: true,
  concurrency: 1,
  priority: 0,
  error_message: null,
  last_used_at: null,
  expires_at: null,
  auto_pause_on_expired: false,
  created_at: '2026-01-01T00:00:00Z',
  updated_at: '2026-01-01T00:00:00Z'
}

describe('admin AccountsView scheduler score column', () => {
  const projection = {
    source: 'static_projection', route_state: 'open', account_state: 'healthy', reason: 'route_open',
    failures: 3, samples: 9, probe: true, recent_overload: true, retry_after_seconds: 0,
    configured_concurrency: 12, effective_concurrency: 5
  }
  beforeEach(() => {
    localStorage.clear()

    listAccounts.mockReset()
    listWithEtag.mockReset()
    getBatchTodayStats.mockReset()
    getBatchQualityStats.mockReset()
    getAllProxies.mockReset()
    getAllGroups.mockReset()

    listAccounts.mockResolvedValue({
      items: [
        {
          ...baseAccount,
          id: 1,
          name: 'ungrouped-openai',
          // 未分组账号：后端只返回基础分（scheduler_score），无分组维度分数
          scheduler_score: {
            base_score: 1.234567,
            adaptive_scheduling: projection,
            sticky_score: 0,
            sticky_weighted_enabled: false
          }
        },
        {
          ...baseAccount,
          id: 2,
          name: 'grouped-openai',
          scheduler_score: {
            base_score: 2,
            sticky_score: 3,
            sticky_weighted_enabled: true
          },
          scheduler_scores: [
            {
              group_id: 5,
              group_name: 'group-five',
              base_score: 2,
              sticky_score: 3,
              sticky_weighted_enabled: true,
              candidate_pool_size: 7,
              adaptive_scheduling: { ...projection, failures: 4, source: 'group', low_rate_first: true },
              candidate_pool_fingerprint: 'pool-abc',
              algorithm_version: 'score-v2',
              factors: [
                {
                  name: 'queue_depth',
                  raw: 4,
                  normalized: 0.8,
                  weight: 0.25,
                  contribution: 0.2,
                  available: true,
                  stale: false
                },
                {
                  name: 'upstream_multiplier',
                  raw: 1,
                  normalized: 1 / 3,
                  weight: 1.5,
                  contribution: -0.25,
                  available: true,
                  stale: false,
                  reason: 'billing_rate_fallback'
                },
                {
                  name: 'quota_headroom',
                  raw: 0,
                  normalized: 0,
                  weight: 1,
                  contribution: 0,
                  available: false,
                  stale: true,
                  reason: 'quota_snapshot_stale'
                }
              ]
            }
          ]
        },
        {
          ...baseAccount,
          id: 3,
          name: 'no-score',
          platform: 'anthropic'
        }
      ],
      total: 3,
      page: 1,
      page_size: 20,
      pages: 1
    })
    listWithEtag.mockResolvedValue({
      notModified: true,
      etag: null,
      data: null
    })
    getBatchTodayStats.mockResolvedValue({ stats: {} })
    getBatchQualityStats.mockResolvedValue({ notModified: false, etag: null, data: { stats: {} } })
    getAllProxies.mockResolvedValue([])
    getAllGroups.mockResolvedValue([])
  })

  it('falls back to the base score for ungrouped accounts instead of showing a dash', async () => {
    const wrapper = mountView()
    await flushPromises()

    expect(listAccounts.mock.calls[0]?.[2]).toEqual(expect.objectContaining({
      include_scheduler_score: '0'
    }))

    const ungroupedCell = wrapper.find('[data-test="scheduler-score-1"]')
    expect(ungroupedCell.exists()).toBe(true)
    expect(ungroupedCell.text()).toContain('1.234567')
    expect(ungroupedCell.text()).toContain('未分组')
    expect(ungroupedCell.text()).not.toBe('-')
  })

  it('scopes health to the submitted model and removes the list parameter on clear', async () => {
    const wrapper = mountView()
    await flushPromises()
    expect(listAccounts.mock.calls[0][2]).not.toHaveProperty('scheduler_model')
    const input = wrapper.get('[data-test="scheduler-model"]')
    await input.setValue('  mock-model  ')
    await wrapper.get('[data-test="scheduler-model-query"]').trigger('submit')
    await flushPromises()
    expect(listAccounts.mock.calls.at(-1)?.[2].scheduler_model).toBe('mock-model')
    await wrapper.get('[data-test="scheduler-score-1"] button[aria-haspopup="dialog"]').trigger('click')
    const status = wrapper.get('[data-test="adaptive-status"]')
    expect(status.text()).toContain('mock-model')
    expect(status.text()).toContain('路由健康熔断')
    await input.setValue('')
    await flushPromises()
    expect(listAccounts.mock.calls.at(-1)?.[2]).not.toHaveProperty('scheduler_model')
    expect(wrapper.find('[role="dialog"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('opens the ungrouped projection even when the factor array is absent', async () => {
    const wrapper = mountView()
    await flushPromises()
    await wrapper.get('[data-test="scheduler-score-1"] button[aria-haspopup="dialog"]').trigger('click')
    const status = wrapper.get('[data-test="adaptive-status"]')
    expect(status.text()).toContain('静态推算')
    expect(status.text()).toContain('路由健康未知')
    expect(status.text()).toContain('3 / 9')
    expect(status.text()).toContain('试探中')
    expect(status.text()).toContain('路由熔断')
    wrapper.unmount()
  })

  it('renders a measured multiplier separately from the default', async () => {
    const data = await listAccounts()
    const rate = data.items[1].scheduler_scores[0].factors[1]
    Object.assign(rate, { raw: 0.25, reason: '' })
    const wrapper = mountView()
    await flushPromises()
    await wrapper.get('[data-test="scheduler-score-2"] button[aria-haspopup="dialog"]').trigger('click')
    expect(wrapper.get('[data-factor="upstream_multiplier"]').text()).toContain('实际倍率 0.25×')
    wrapper.unmount()
  })

  it.each([
    ['oauth_default', 'OAuth 默认倍率 1.00×（未配置）'],
    ['oauth_setting', 'OAuth 调度配置倍率 1.00×'],
    ['account', '账号倍率 1.00×'],
    ['upstream', '上游有效倍率 1.00×（含充值倍率）'],
    ['probe', '有效探测倍率 1.00×']
  ])('explains the %s rate and starred exemption separately', async (source, label) => {
    const data = await listAccounts()
    const factors = data.items[1].scheduler_scores[0].factors
    Object.assign(factors[1], {
      rate_source: source, reason: source === 'oauth_default' ? 'billing_rate_fallback' : '',
      preferred_exempt: true, contribution: 0, weight: 0
    })
    Object.assign(factors[2], { raw: 0.75, normalized: 0.375, available: true, stale: false, reason: '', weight: 0 })
    const wrapper = mountView()
    await flushPromises()
    await wrapper.get('[data-test="scheduler-score-2"] button[aria-haspopup="dialog"]').trigger('click')
    const multiplier = wrapper.get('[data-factor="upstream_multiplier"]')
    expect(multiplier.text()).toContain(label)
    expect(multiplier.text()).toContain('本组星标账号不计倍率贡献')
    expect(multiplier.text()).not.toContain('实际倍率')
    expect(multiplier.text()).not.toContain('默认计费倍率')
    const quota = wrapper.get('[data-factor="quota_headroom"]')
    expect(quota.text()).toContain('7 日剩余')
    expect(quota.findAll('dd').map(value => value.text())).toEqual(['75%', '0.375', '0', '0'])
    wrapper.unmount()
  })

  it('renders per-group scores for grouped accounts', async () => {
    const wrapper = mountView()
    await flushPromises()

    const groupedCell = wrapper.find('[data-test="scheduler-score-2"]')
    expect(groupedCell.exists()).toBe(true)
    expect(groupedCell.text()).toContain('group-five')
    expect(groupedCell.text()).toContain('2')
  })

  it('opens the selected breakdown and shows the default multiplier with its signed contribution', async () => {
    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.find('[role="dialog"]').exists()).toBe(false)
    expect(wrapper.find('[data-factor]').exists()).toBe(false)
    const openButton = wrapper.get('[data-test="scheduler-score-2"] button[aria-haspopup="dialog"]')
    expect(openButton.attributes('aria-label')).toContain('grouped-openai')
    await openButton.trigger('click')

    const dialog = wrapper.get('[role="dialog"]')
    expect(dialog.text()).toContain('评分因子明细')
    expect(dialog.text()).toContain('粘性总分')
    expect(dialog.text()).toContain('pool-abc')
    expect(dialog.text()).toContain('score-v2')
    expect(dialog.get('[data-factor="queue_depth"]').text()).toContain('+0.2')

    const multiplier = dialog.get('[data-factor="upstream_multiplier"]')
    expect(dialog.get('[data-test="adaptive-status"]').text()).toContain('4 / 9')
    expect(dialog.get('[data-test="adaptive-status"]').text()).toContain('分组策略')
    expect(dialog.get('[data-test="adaptive-status"]').text()).toContain('低倍率优先是')
    expect(multiplier.text()).toContain('默认倍率 1.00×')
    expect(multiplier.text()).toContain('使用默认计费倍率')
    expect(multiplier.text()).toContain('（归一化值 − 0.5）× 权重')
    expect(multiplier.findAll('dd').map((value) => value.text())).toEqual(['1', '0.333333', '1.5', '-0.25'])

    const staleQuota = dialog.get('[data-factor="quota_headroom"]')
    expect(staleQuota.text()).toContain('过期')
    expect(staleQuota.get('dd').text()).toBe('—')

    await dialog.get('button[aria-label="Close modal"]').trigger('click')
    expect(wrapper.find('[data-factor]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('keeps scheduler score hidden for old saved column settings until the admin opts in again', async () => {
    localStorage.setItem('account-hidden-columns', JSON.stringify(['today_stats']))

    mountView()
    await flushPromises()

    expect(listAccounts.mock.calls[0]?.[2]).toEqual(expect.objectContaining({
      include_scheduler_score: '0'
    }))
    expect(JSON.parse(localStorage.getItem('account-hidden-columns') || '[]')).toContain('scheduler_score')
  })

  it('requests scheduler scores when the migrated column settings explicitly show the column', async () => {
    localStorage.setItem('account-hidden-columns', JSON.stringify(['today_stats']))
    localStorage.setItem('account-hidden-columns-version', 'scheduler-score-hidden-by-default')

    mountView()
    await flushPromises()

    expect(listAccounts.mock.calls[0]?.[2]).toEqual(expect.objectContaining({
      include_scheduler_score: '1'
    }))
    expect(JSON.parse(localStorage.getItem('account-hidden-columns') || '[]')).toEqual(
      expect.arrayContaining(['quality_stats'])
    )
    expect(JSON.parse(localStorage.getItem('account-hidden-columns') || '[]')).not.toContain('quality_stats_1h')
    expect(JSON.parse(localStorage.getItem('account-hidden-columns') || '[]')).not.toContain('scheduler_score')
    expect(localStorage.getItem('account-hidden-columns-version')).toBe('quality-stats-merged-v3')
  })

  it('still shows a dash when no scheduler score is available', async () => {
    const wrapper = mountView()
    await flushPromises()

    const emptyCell = wrapper.find('[data-test="scheduler-score-3"]')
    expect(emptyCell.exists()).toBe(true)
    expect(emptyCell.text()).toBe('-')
  })

  it('loads quality only after opt-in and aborts the stale snapshot on page change', async () => {
    localStorage.setItem(
      'account-hidden-columns',
      JSON.stringify(['today_stats', 'quality_stats_1h', 'quality_stats'])
    )
    localStorage.setItem('account-hidden-columns-version', 'quality-stats-hidden-by-default-v2')

    let firstSignal: AbortSignal | undefined
    getBatchQualityStats.mockImplementationOnce((_ids, options) => {
      firstSignal = options?.signal
      return new Promise(() => {})
    })

    const wrapper = mountView()
    await flushPromises()
    expect(getBatchQualityStats).not.toHaveBeenCalled()

    await wrapper.find('button[title="admin.accounts.moreActions"]').trigger('click')
    const qualityButton = wrapper.findAll('button').find((button) =>
      button.text().includes('admin.accounts.columns.qualityStats')
    )
    expect(qualityButton).toBeDefined()
    await qualityButton!.trigger('click')
    await flushPromises()
    expect(getBatchQualityStats).toHaveBeenCalledTimes(1)
    expect(firstSignal?.aborted).toBe(false)

    getBatchQualityStats.mockResolvedValueOnce({
      notModified: false,
      etag: '"accounts-page-2"',
      data: { stats: {} }
    })
    await wrapper.find('[data-test="next-page"]').trigger('click')
    await flushPromises()

    expect(firstSignal?.aborted).toBe(true)
    expect(getBatchQualityStats).toHaveBeenCalledTimes(2)
  })

  it('keeps the merged quality column visible when either legacy quality column was visible', async () => {
    localStorage.setItem('account-hidden-columns', JSON.stringify(['today_stats', 'quality_stats']))
    localStorage.setItem('account-hidden-columns-version', 'quality-stats-hidden-by-default-v2')

    mountView()
    await flushPromises()

    const stored = JSON.parse(localStorage.getItem('account-hidden-columns') || '[]')
    expect(stored).not.toContain('quality_stats')
    expect(stored).not.toContain('quality_stats_1h')
    expect(getBatchQualityStats).toHaveBeenCalledTimes(1)
  })
})
