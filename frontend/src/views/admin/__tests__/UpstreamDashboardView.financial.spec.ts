import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import type { UpstreamDashboardCard } from '@/api/admin/upstreamConfigs'
import zh from '@/i18n/locales/zh/admin/upstreamDashboard'
import View from '../UpstreamDashboardView.vue'

const { dashboard, detail, push } = vi.hoisted(() => ({ dashboard: vi.fn(), detail: vi.fn(), push: vi.fn() }))
vi.mock('@/api/admin/upstreamConfigs', () => ({ getDashboard: dashboard, getDashboardDetailSection: detail }))
vi.mock('@/components/layout/AppLayout.vue', () => ({ default: { template: '<main><slot /></main>' } }))
vi.mock('vue-router', () => ({ useRouter: () => ({ push }) }))
function lookupMessage(key: string) {
  let result: unknown = zh
  for (const part of key.replace(/^admin\./, '').split('.')) result = (result as Record<string, unknown>)?.[part]
  return typeof result === 'string' ? result : undefined
}
vi.mock('vue-i18n', () => ({ useI18n: () => ({
  t: (key: string, values: Record<string, string | number> = {}) => {
    return lookupMessage(key)?.replace(/\{(\w+)\}/g, (_, name: string) => String(values[name] ?? '')) ?? key
  },
  te: (key: string) => lookupMessage(key) !== undefined,
  locale: { value: 'zh-CN' }
}) }))

const card = (overrides: Partial<UpstreamDashboardCard> = {}): UpstreamDashboardCard => ({
  id: 42, name: '测试上游', provider: 'sub2api', site_url: 'https://upstream.example',
  enabled: true, config_status: 'active', overall_status: 'operational',
  requests: 13260, completed_requests: 13210, failed_requests: 50, success_rate: 0.996,
  error_429: 4, error_5xx: 46, timeouts: 0, auth_config_errors: 0,
  account_count: 8, schedulable_account_count: 7, temp_unschedulable_count: 0,
  revenue: 425.256, upstream_cost: 220.96, estimated_gross_profit: 204.296,
  estimated_gross_profit_rate: 204.296 / 425.256,
  balance_available: true, balance_cny: 67.63, balance_low: false, open_incident_count: 0,
  probe: { samples: 0, healthy_samples: 0, confidence_samples: 0 }, data_quality: 'sufficient', ...overrides
})

let wrapper: VueWrapper | undefined
const windowEnd = '2026-12-01T02:00:00Z'
async function render(item: UpstreamDashboardCard, detailOverrides: Record<string, unknown> = {}) {
  dashboard.mockResolvedValue({ items: [item], end_at: windowEnd })
  detail.mockResolvedValue({ traffic: { models: [] }, recent_errors: [], recent_incidents: [], recent_rate_changes: [], ...detailOverrides })
  wrapper = mount(View, { global: { stubs: {
    AppLayout: { template: '<main><slot /></main>' },
    BaseDialog: { props: ['show'], template: '<section v-if="show" role="dialog"><slot /></section>' },
    Select: true, Icon: true
  } } })
  await flushPromises()
  return wrapper
}

function expectFinancials(view: VueWrapper, values: string[]) {
  const group = view.get('[data-test="detail-financials"]')
  const labels = ['渠道收入', '上游消费', '估算毛利', '毛利率']
  const metrics = ['revenue', 'cost', 'profit', 'margin']
  metrics.forEach((metric, index) => {
    const item = group.get(`[data-test="financial-${metric}"]`)
    expect(item.get('span').text()).toBe(labels[index])
    expect(item.get('strong').text()).toBe(values[index])
  })
}

beforeEach(() => vi.clearAllMocks())
afterEach(() => { wrapper?.unmount(); wrapper = undefined })

describe('upstream financial metrics', () => {
  it('keeps only the channel, status, income, spending and success rate on a legacy card', async () => {
    const view = await render(card())
    const channel = view.get('.dashboard-card')
    expect(channel.text()).toContain('测试上游')
    expect(channel.text()).toContain('正常')
    expect(channel.get('[data-test="financial-revenue"] strong').text()).toBe('$425.26')
    expect(channel.get('[data-test="financial-cost"] strong').text()).toBe('$220.96')
    expect(channel.get('.success-metric').text()).toContain('99.6%')
    expect(channel.find('[data-test="financial-profit"]').exists()).toBe(false)
    expect(channel.find('[data-test="card-cost-note"]').exists()).toBe(false)
  })

  it.each([false, true])('displays the known total and included operations with reports_enabled=%s', async reportsEnabled => {
    const view = await render(card({ costs: {
      reports_enabled: reportsEnabled, business_revenue: 425, business_cost: 220,
      business_retry_cost: 0, operational_cost: 2.25,
      total_cost: 222.25, operational_attempts: 40, quota_only_count: 0,
      unattributed_count: 0, profit_after_operations: 202.75
    } }))
    const channel = view.get('.dashboard-card')
    expect(channel.get('[data-test="financial-revenue"] strong').text()).toBe('$425.00')
    expect(channel.get('[data-test="financial-cost"] dt').text()).toBe('上游总成本')
    expect(channel.get('[data-test="financial-cost"] strong').text()).toBe('$222.25')
    const note = channel.get('[data-test="card-cost-note"]')
    expect(note.text()).toContain('含运营 $2.25')
    expect(note.text().includes('预览')).toBe(!reportsEnabled)
    expect(channel.find('[data-test="upstream-cost-breakdown"]').exists()).toBe(false)
  })

  it('shows the same four amounts and accounting explanation in details for the selected window', async () => {
    const view = await render(card())
    const weekTab = view.findAll('.window-tab').find(tab => tab.text() === '7 天')!
    await weekTab.trigger('click')
    await flushPromises()
    await view.get('.dashboard-card').trigger('click')
    await flushPromises()
    expect(detail).toHaveBeenCalledWith(42, '7d', 'traffic', windowEnd, expect.objectContaining({ snapshotMode: 'prefer' }))
    expect(detail).toHaveBeenCalledWith(42, '7d', 'operations', windowEnd, expect.objectContaining({ snapshotMode: 'prefer' }))
    expectFinancials(view, ['$425.26', '$220.96', '$204.30', '48.0%'])
    expect(view.get('[role="dialog"]').text()).toContain('13,260')
    expect(view.get('[role="dialog"]').text()).toContain('$67.63')
    expect(view.get('[role="dialog"]').text()).toContain('收入按用户实际计费累计；消费沿用余额记账口径；毛利率 = 毛利 ÷ 收入。')
  })

  it('distinguishes zero and subcent operational costs and shows failure reasons', async () => {
    const attempts = [
      { http_status: 403, reason: 'usage_incomplete', label: '上游返回 HTTP 403，未取得用量' },
      { http_status: 502, reason: 'usage_incomplete', label: '上游返回 HTTP 502，未取得用量' },
      { http_status: 503, reason: 'usage_incomplete', label: '上游返回 HTTP 503，未取得用量' },
      { http_status: 200, reason: 'usage_incomplete', label: '未取得完整用量' },
      { http_status: 200, reason: 'response_timeout', label: '请求超时，未取得完整用量' },
      { http_status: 200, reason: 'missing_price', label: '缺少适用的模型价格' },
      { http_status: 404, reason: 'local_gateway_usage_pending', label: '未关联到网关用量流水' },
      { reason: 'future_reason', label: 'future_reason' },
      { http_status: 200, reason: 'response_timeout', label: '请求超时，未取得完整用量', cost_cny: 0.0002718, status: 'estimated' },
    ]
    const view = await render(card(), {
      recent_operational_costs: attempts.map(({ label: _label, ...attempt }, index) => ({
        attempt_id: `attempt-${index}`,
        source: 'health_probe',
        occurred_at: '2026-11-30T16:00:00Z',
        status: 'no_charge',
        cost_cny: 0,
        ...attempt,
      })),
    })
    await view.get('.dashboard-card').trigger('click')
    await flushPromises()
    const list = view.get('[role="dialog"] .model-list')
    const rows = list.findAll('li')
    expect(rows.map(row => row.get('span:last-child small').text())).toEqual(attempts.map(attempt => attempt.label))
    expect(rows.slice(0, -1).every(row => row.text().includes('$0.00'))).toBe(true)
    expect(rows.at(-1)?.text()).toContain('< $0.01')
  })

  it('keeps negative gross profit amounts and margin visible in details', async () => {
    const view = await render(card({ revenue: 20, upstream_cost: 25.25, estimated_gross_profit: -5.25, estimated_gross_profit_rate: -0.2625 }))
    await view.get('.dashboard-card').trigger('click')
    await flushPromises()
    expectFinancials(view, ['$20.00', '$25.25', '$-5.25', '-26.3%'])
    expect(view.get('[data-test="financial-profit"] strong').classes()).toContain('profit-value-negative')
  })

  it.each([
    ['missing', { revenue: null, upstream_cost: null, estimated_gross_profit: null, estimated_gross_profit_rate: null }],
    ['non-finite', { revenue: NaN, upstream_cost: Infinity, estimated_gross_profit: -Infinity, estimated_gross_profit_rate: Infinity }]
  ])('shows unavailable %s values without inventing zero income or profit', async (_, overrides) => {
    const view = await render(card(overrides))
    expect(view.get('.dashboard-card [data-test="financial-revenue"] strong').text()).toBe('-')
    expect(view.get('.dashboard-card [data-test="financial-cost"] strong').text()).toBe('-')
    await view.get('.dashboard-card').trigger('click')
    await flushPromises()
    expectFinancials(view, ['-', '-', '-', '-'])
  })

  it('shows zero income as an amount but does not claim a margin without a positive denominator', async () => {
    const view = await render(card({ revenue: 0, upstream_cost: 2, estimated_gross_profit: -2, estimated_gross_profit_rate: 1 }))
    expect(view.get('.dashboard-card [data-test="financial-revenue"] strong').text()).toBe('$0.00')
    await view.get('.dashboard-card').trigger('click')
    await flushPromises()
    expectFinancials(view, ['$0.00', '$2.00', '$-2.00', '-'])
  })

  it('opens details with known income and spending while both sections load', async () => {
    const view = await render(card({ estimated_gross_profit: null, estimated_gross_profit_rate: null }))
    detail.mockImplementation(() => new Promise(() => {}))
    await view.get('.dashboard-card').trigger('click')
    expectFinancials(view, ['$425.26', '$220.96', '-', '-'])
    expect(view.get('[role="dialog"]').text()).toContain('估算不可用')
  })
})
