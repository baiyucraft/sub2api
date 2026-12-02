import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

import type { DashboardStats } from '@/types'
import DashboardView from '../DashboardView.vue'
import AccountCostAmount from '@/components/admin/usage/AccountCostAmount.vue'
import ExtraCostsDialog from '@/components/admin/usage/ExtraCostsDialog.vue'

const { getStats, getSnapshotV2, getModelStats, getUserUsageTrend, getUserSpendingRanking } = vi.hoisted(() => ({
  getStats: vi.fn(),
  getSnapshotV2: vi.fn(),
  getModelStats: vi.fn(),
  getUserUsageTrend: vi.fn(),
  getUserSpendingRanking: vi.fn()
}))

vi.mock('vue-chartjs', () => ({
  Line: { name: 'Line', props: ['data', 'options'], template: '<div class="line-chart" />' }
}))

vi.mock('@/api/admin', () => ({
  adminAPI: {
    dashboard: {
      getStats,
      getSnapshotV2,
      getModelStats,
      getUserUsageTrend,
      getUserSpendingRanking
    }
  }
}))

vi.mock('@/stores/app', () => ({
  useAppStore: () => ({
    showError: vi.fn()
  })
}))

vi.mock('vue-router', () => ({
  useRouter: () => ({
    push: vi.fn()
  })
}))

vi.mock('vue-i18n', async () => {
  const actual = await vi.importActual<typeof import('vue-i18n')>('vue-i18n')
  return {
    ...actual,
    useI18n: () => ({
      t: (key: string) => key
    })
  }
})

const formatLocalDate = (date: Date): string => {
  const year = date.getFullYear()
  const month = String(date.getMonth() + 1).padStart(2, '0')
  const day = String(date.getDate()).padStart(2, '0')
  return `${year}-${month}-${day}`
}

const createDashboardStats = (): DashboardStats => ({
  total_users: 0,
  today_new_users: 0,
  active_users: 0,
  hourly_active_users: 0,
  stats_updated_at: '',
  stats_stale: false,
  total_api_keys: 0,
  active_api_keys: 0,
  total_accounts: 0,
  normal_accounts: 0,
  error_accounts: 0,
  ratelimit_accounts: 0,
  overload_accounts: 0,
  total_requests: 0,
  total_input_tokens: 0,
  total_output_tokens: 0,
  total_cache_creation_tokens: 0,
  total_cache_read_tokens: 0,
  total_tokens: 0,
  total_cost: 0,
  total_actual_cost: 0,
  today_requests: 0,
  today_input_tokens: 0,
  today_output_tokens: 0,
  today_cache_creation_tokens: 0,
  today_cache_read_tokens: 0,
  today_tokens: 0,
  today_cost: 0,
  today_actual_cost: 0,
  average_duration_ms: 0,
  uptime: 0,
  rpm: 0,
  tpm: 0
})

describe('admin DashboardView', () => {
  beforeEach(() => {
    setActivePinia(createPinia())

    getSnapshotV2.mockReset()
    getStats.mockReset()
    getModelStats.mockReset()
    getUserUsageTrend.mockReset()
    getUserSpendingRanking.mockReset()

    getStats.mockResolvedValue(createDashboardStats())
    getSnapshotV2.mockResolvedValue({ trend: [] })
    getModelStats.mockResolvedValue({ models: [] })
    getUserUsageTrend.mockResolvedValue({
      trend: [],
      start_date: '',
      end_date: '',
      granularity: 'hour'
    })
    getUserSpendingRanking.mockResolvedValue({
      ranking: [],
      total_actual_cost: 0,
      total_requests: 0,
      total_tokens: 0,
      start_date: '',
      end_date: ''
    })
  })

  it('shows today and total combined costs without a prefix and with separate hover details', async () => {
    getStats.mockResolvedValueOnce({
      ...createDashboardStats(),
      today_usage_account_cost: 2,
      today_extra_cost: 3,
      today_total_account_cost: 5,
      total_usage_account_cost: 12,
      total_extra_cost: 6,
      total_total_account_cost: 18,
    })
    const wrapper = mount(DashboardView, {
      global: {
        stubs: {
          AppLayout: { template: '<div><slot /></div>' },
          LoadingSpinner: true, Icon: true, DateRangePicker: true, Select: true,
          ModelDistributionChart: true, TokenUsageTrend: true, Line: true,
        },
      },
    })
    await flushPromises()
    const amounts = wrapper.findAllComponents(AccountCostAmount)
    expect(amounts.map((amount) => amount.text())).toEqual(['$5.00', '$18.00'])
    expect(wrapper.text()).not.toContain('admin.dashboard.accountCost')
    expect(wrapper.find('[role="tooltip"]').exists()).toBe(false)
    for (const [index, amount] of amounts.entries()) {
      await amount.trigger('mouseenter')
      const tooltip = amount.get('[role="tooltip"]')
      expect(tooltip.text()).toContain(index === 0 ? '$2.00' : '$12.00')
      expect(tooltip.text()).toContain(index === 0 ? '$3.00' : '$6.00')
      await amount.trigger('mouseleave')
    }
    expect(amounts[0].props('tooltipId')).not.toBe(amounts[1].props('tooltipId'))
    wrapper.unmount()
  })

  it('switches metrics and ignores a stale tokens response', async () => {
    let resolveTokens!: (value: any) => void
    getUserUsageTrend.mockImplementationOnce(() => new Promise(resolve => { resolveTokens = resolve }))
    getUserUsageTrend.mockResolvedValueOnce({ trend: [{ date: '2026-01-01', user_id: 2, username: 'spender', email: '', requests: 1, tokens: 10, cost: 5, actual_cost: 5 }] })
    const wrapper = mount(DashboardView, {
      global: { stubs: {
        AppLayout: { template: '<div><slot /></div>' }, LoadingSpinner: true,
        Icon: true, DateRangePicker: true, Select: true, ModelDistributionChart: true,
        TokenUsageTrend: true
      } }
    })
    await flushPromises()
    expect(getUserUsageTrend).toHaveBeenCalledWith(expect.objectContaining({ metric: 'tokens', limit: 12 }), expect.objectContaining({ snapshotMode: 'prefer' }))
    await wrapper.findAll('button').find(button => button.text() === 'admin.dashboard.actualSpending')!.trigger('click')
    expect(getUserUsageTrend).toHaveBeenCalledWith(expect.objectContaining({ metric: 'actual_cost', limit: 12 }), expect.objectContaining({ snapshotMode: 'prefer' }))
    expect(getUserUsageTrend.mock.calls[0][1].signal.aborted).toBe(true)
    await flushPromises()
    const chart = wrapper.findComponent({ name: 'Line' })
    expect(chart.props('data').datasets[0].data).toEqual([5])
    wrapper.unmount()
    expect(chart.props('options').scales.y.ticks.callback(5)).toBe('$5.00')
    resolveTokens({ trend: [{ date: '2026-01-01', user_id: 1, username: 'tokens', email: '', requests: 1, tokens: 100, cost: 1, actual_cost: 1 }] })
    await flushPromises()
    expect(chart.props('data').datasets[0].data).toEqual([5])
  })

  it('uses last 24 hours as default dashboard range', async () => {
    const wrapper = mount(DashboardView, {
      global: {
        stubs: {
          AppLayout: { template: '<div><slot /></div>' },
          LoadingSpinner: true,
          Icon: true,
          DateRangePicker: true,
          Select: true,
          ModelDistributionChart: true,
          TokenUsageTrend: true,
          Line: true
        }
      }
    })

    await flushPromises()

    const now = new Date()
    const yesterday = new Date(now.getTime() - 24 * 60 * 60 * 1000)

    expect(getSnapshotV2).toHaveBeenCalledTimes(2)
    expect(getSnapshotV2).toHaveBeenCalledWith(expect.objectContaining({
      start_date: formatLocalDate(yesterday),
      end_date: formatLocalDate(now),
      granularity: 'hour',
      include_trend: true,
      include_upstream_costs: false,
      include_upstream_cost_trend: false
    }), expect.objectContaining({ snapshotMode: 'prefer' }))
    expect(getSnapshotV2).toHaveBeenCalledWith(expect.objectContaining({
      include_trend: false,
      include_upstream_costs: true,
      include_upstream_cost_trend: false
    }), expect.objectContaining({ snapshotMode: 'prefer' }))
    const extraCostsDialog = wrapper.findComponent(ExtraCostsDialog)
    expect(extraCostsDialog.props()).toEqual({ show: false })
    wrapper.unmount()
  })

  it('distinguishes a recent usage request failure from an empty result', async () => {
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => undefined)
    getUserUsageTrend.mockRejectedValueOnce(new Error('request failed'))

    const wrapper = mount(DashboardView, {
      global: {
        stubs: {
          AppLayout: { template: '<div><slot /></div>' },
          LoadingSpinner: true,
          Icon: true,
          DateRangePicker: true,
          Select: true,
          ModelDistributionChart: true,
          TokenUsageTrend: true,
          Line: true
        }
      }
    })

    await flushPromises()

    expect(wrapper.text()).toContain('admin.dashboard.userTrendLoadFailed')
    consoleError.mockRestore()
    wrapper.unmount()
  })

  it('shows basic cards while independent charts are still loading and defers ranking', async () => {
    getSnapshotV2.mockImplementation(() => new Promise(() => undefined))
    const wrapper = mount(DashboardView, {
      global: { stubs: {
        AppLayout: { template: '<div><slot /></div>' }, LoadingSpinner: true,
        Icon: true, DateRangePicker: true, Select: true, ModelDistributionChart: true,
        TokenUsageTrend: true
      } }
    })
    await flushPromises()

    expect(wrapper.findAllComponents(AccountCostAmount)).toHaveLength(2)
    expect(getUserSpendingRanking).not.toHaveBeenCalled()
    wrapper.findComponent({ name: 'ModelDistributionChart' }).vm.$emit('update:view', 'spending_ranking')
    await flushPromises()
    expect(getUserSpendingRanking).toHaveBeenCalledTimes(1)

    const trendSignal = getSnapshotV2.mock.calls[0][1].signal
    wrapper.unmount()
    expect(trendSignal.aborted).toBe(true)
  })

  it('shows selected section timestamps on demand and retains them after a failed refresh', async () => {
    getStats.mockResolvedValue({
      ...createDashboardStats(),
      snapshot_generated_at: '2026-12-02T17:00:00Z'
    })
    getModelStats.mockResolvedValue({ models: [], snapshot_generated_at: '2026-12-02T17:01:00Z' })
    getUserSpendingRanking.mockResolvedValue({ ranking: [], snapshot_generated_at: '2026-12-02T17:02:00Z' })
    const wrapper = mount(DashboardView, {
      global: { stubs: {
        AppLayout: { template: '<div><slot /></div>' }, LoadingSpinner: true,
        Icon: true, DateRangePicker: true, Select: true, ModelDistributionChart: true,
        TokenUsageTrend: true, Teleport: true
      } }
    })
    try {
      await flushPromises()
      expect(wrapper.find('time').exists()).toBe(false)

      const trigger = wrapper.get('button[aria-label="common.snapshotDetails"]')
      await trigger.trigger('focusin')
      const tooltip = () => wrapper.get('[role="tooltip"]')
      expect(tooltip().text()).toContain('admin.dashboard.modelDistribution')
      expect(tooltip().get('time[datetime="2026-12-02T17:01:00Z"]').exists()).toBe(true)

      wrapper.findComponent({ name: 'ModelDistributionChart' }).vm.$emit('update:view', 'spending_ranking')
      await flushPromises()
      expect(getUserSpendingRanking).toHaveBeenCalledTimes(1)
      expect(tooltip().text()).toContain('admin.dashboard.spendingRankingTitle')
      expect(tooltip().text()).not.toContain('admin.dashboard.modelDistribution')

      getStats.mockRejectedValueOnce(new Error('refresh failed'))
      getUserSpendingRanking.mockRejectedValueOnce(new Error('refresh failed'))
      await wrapper.findAll('button').find(button => button.text() === 'common.refresh')!.trigger('click')
      await flushPromises()
      expect(tooltip().findAll('time').map(time => time.attributes('datetime'))).toEqual([
        '2026-12-02T17:00:00Z',
        '2026-12-02T17:02:00Z'
      ])
    } finally {
      wrapper.unmount()
    }
  })

  it('changes chart buckets without recalculating cost totals or model distribution', async () => {
    const wrapper = mount(DashboardView, {
      global: { stubs: {
        AppLayout: { template: '<div><slot /></div>' }, LoadingSpinner: true,
        Icon: true, DateRangePicker: true, Select: true, ModelDistributionChart: true,
        TokenUsageTrend: true
      } }
    })
    await flushPromises()

    const select = wrapper.findComponent({ name: 'Select' })
    select.vm.$emit('update:modelValue', 'day')
    select.vm.$emit('change', 'day')
    await flushPromises()

    expect(getStats).toHaveBeenCalledTimes(1)
    expect(getModelStats).toHaveBeenCalledTimes(1)
    expect(getSnapshotV2).toHaveBeenCalledTimes(3)
    expect(getSnapshotV2).toHaveBeenLastCalledWith(
      expect.objectContaining({ granularity: 'day', include_trend: true, include_upstream_costs: false }),
      expect.objectContaining({ snapshotMode: 'prefer' })
    )
    expect(getUserUsageTrend).toHaveBeenCalledTimes(2)
    wrapper.unmount()
  })

  it('requests the new date when the today preset stays open across midnight', async () => {
    vi.useFakeTimers({ toFake: ['Date', 'setTimeout', 'clearTimeout'] })
    vi.setSystemTime(new Date(2026, 11, 1, 23, 59, 59))
    const visibility = vi.spyOn(document, 'hidden', 'get').mockReturnValue(false)
    const wrapper = mount(DashboardView, {
      global: { stubs: {
        AppLayout: { template: '<div><slot /></div>' }, LoadingSpinner: true,
        Icon: true, DateRangePicker: true, Select: true, ModelDistributionChart: true,
        TokenUsageTrend: true
      } }
    })
    try {
      await flushPromises()
      const picker = wrapper.findComponent({ name: 'DateRangePicker' })
      picker.vm.$emit('update:startDate', '2026-12-01')
      picker.vm.$emit('update:endDate', '2026-12-01')
      picker.vm.$emit('change', { startDate: '2026-12-01', endDate: '2026-12-01', preset: 'today' })
      await flushPromises()
      getSnapshotV2.mockClear()

      await vi.advanceTimersByTimeAsync(1000)

      expect(getStats).toHaveBeenCalledTimes(2)
      expect(getSnapshotV2).toHaveBeenCalledTimes(2)
      for (const [params] of getSnapshotV2.mock.calls) {
        expect(params).toMatchObject({ start_date: '2026-12-02', end_date: '2026-12-02' })
      }
    } finally {
      wrapper.unmount()
      visibility.mockRestore()
      vi.useRealTimers()
    }
  })
})
