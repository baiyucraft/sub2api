import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import DailyActivitiesView from '../DailyActivitiesView.vue'

const { getActivitySummary, getActivityRewards, getAffiliateDetail, openDailyActivityGift, drawDailyActivity, resumeDailyActivityDraw } = vi.hoisted(() => ({
  getActivitySummary: vi.fn(),
  getActivityRewards: vi.fn(),
  getAffiliateDetail: vi.fn(),
  openDailyActivityGift: vi.fn(),
  drawDailyActivity: vi.fn(),
  resumeDailyActivityDraw: vi.fn(),
}))

vi.mock('@/api/user', () => ({ default: { getActivitySummary, getActivityRewards, getAffiliateDetail, openDailyActivityGift, drawDailyActivity, resumeDailyActivityDraw } }))
vi.mock('@/stores/app', () => ({ useAppStore: () => ({ showError: vi.fn(), showSuccess: vi.fn() }) }))
vi.mock('@/composables/useClipboard', () => ({ useClipboard: () => ({ copyToClipboard: vi.fn() }) }))
vi.mock('vue-i18n', async (importOriginal) => {
  const actual = await importOriginal<typeof import('vue-i18n')>()
  return { ...actual, useI18n: () => ({ t: (key: string, values?: Record<string, unknown>) => values ? `${key}:${JSON.stringify(values)}` : key }) }
})

describe('DailyActivitiesView', () => {
  const global = {
    stubs: {
      AppLayout: { template: '<main><slot /></main>' },
      Icon: true,
      RouterLink: { props: ['to'], template: '<a :href="to"><slot /></a>' },
    },
  }

  beforeEach(() => {
    vi.clearAllMocks()
    getActivitySummary.mockResolvedValue({
      enabled: true,
      activity_date: '2026-09-02',
      timezone: 'Asia/Shanghai',
      next_reset_at: '2026-09-03T00:00:00+08:00',
      daily_gift: { eligible: true, claimed: false, amount: 0, threshold: 10, reward_min: 0, reward_max: 0.5 },
      recharge: { amount: 10, threshold: 50, available_draws: 0, reward_min: 0.5, reward_max: 1 },
      consumption: { amount: 20, threshold: 50, available_draws: 0, reward_min: 0.5, reward_max: 1 },
      invite: { qualified_count: 3, required_count: 5, available_draws: 0, qualification_amount: 10, reward_min: 5, reward_max: 10 },
    })
    getActivityRewards.mockResolvedValue({ items: [], total: 0, page: 1, page_size: 20 })
    getAffiliateDetail.mockResolvedValue({ aff_code: 'ABC' })
  })

  it('renders server-owned progress and does not calculate a reward amount', async () => {
    const wrapper = mount(DailyActivitiesView, { global })
    await flushPromises()
    expect(wrapper.text()).toContain('activities.invite.qualified')
    expect(wrapper.text()).toContain('3 / 5')
    expect(wrapper.text()).toContain('activities.dailyGift.button')
    expect(wrapper.text()).toContain('activities.rewardRange')
    expect(wrapper.text()).toContain('activities.invite.description')
  })

  it('renders daily gift progress and remaining amount', async () => {
    getActivitySummary.mockResolvedValueOnce({
      enabled: true,
      activity_date: '2026-09-02',
      timezone: 'Asia/Shanghai',
      next_reset_at: '2026-09-03T00:00:00+08:00',
      daily_gift: { eligible: false, claimed: false, amount: 8, threshold: 10, reward_min: 0, reward_max: 0.5 },
      recharge: { amount: 10, threshold: 50, available_draws: 0, reward_min: 0.5, reward_max: 1 },
      consumption: { amount: 20, threshold: 50, available_draws: 0, reward_min: 0.5, reward_max: 1 },
      invite: { qualified_count: 3, required_count: 5, available_draws: 0, qualification_amount: 10, reward_min: 5, reward_max: 10 },
    })
    const progressWrapper = mount(DailyActivitiesView, { global })
    await flushPromises()
    expect(progressWrapper.text()).toContain('activities.dailyGift.progress')
    expect(progressWrapper.text()).toContain('activities.dailyGift.remaining')
    expect(progressWrapper.find('section.border-l-amber-400 .bg-amber-400').attributes('style')).toContain('width: 80%')
  })

  it('caps daily gift progress at 100% after reaching the threshold', async () => {
    getActivitySummary.mockResolvedValueOnce({
      enabled: true,
      activity_date: '2026-09-02',
      timezone: 'Asia/Shanghai',
      next_reset_at: '2026-09-03T00:00:00+08:00',
      daily_gift: { eligible: true, claimed: false, amount: 15, threshold: 10, reward_min: 0, reward_max: 0.5 },
      recharge: { amount: 10, threshold: 50, available_draws: 0, reward_min: 0.5, reward_max: 1 },
      consumption: { amount: 20, threshold: 50, available_draws: 0, reward_min: 0.5, reward_max: 1 },
      invite: { qualified_count: 3, required_count: 5, available_draws: 0, qualification_amount: 10, reward_min: 5, reward_max: 10 },
    })
    const cappedWrapper = mount(DailyActivitiesView, { global })
    await flushPromises()
    expect(cappedWrapper.text()).toContain('activities.dailyGift.eligible')
    expect(cappedWrapper.find('section.border-l-amber-400 .bg-amber-400').attributes('style')).toContain('width: 100%')
  })

  it('opens the daily gift through the user API', async () => {
    openDailyActivityGift.mockResolvedValue({ reward: { id: 1, type: 'daily_gift', amount: 0.25, created_at: '2026-09-02T01:00:00Z' } })
    const wrapper = mount(DailyActivitiesView, { global })
    await flushPromises()
    await wrapper.find('button.btn.btn-primary').trigger('click')
    await flushPromises()
    expect(openDailyActivityGift).toHaveBeenCalledOnce()
  })

  it('draws all consumption opportunities in one request', async () => {
    getActivitySummary.mockResolvedValueOnce({
      enabled: true, activity_date: '2026-12-19', timezone: 'Asia/Shanghai', next_reset_at: '',
      daily_gift: { eligible: false, claimed: false, threshold: 10 },
      recharge: { amount: 0, threshold: 50, available_draws: 0 },
      consumption: { amount: 5050, threshold: 50, available_draws: 101 },
      invite: { qualified_count: 0, required_count: 5, available_draws: 0, qualification_amount: 10 },
    })
    drawDailyActivity.mockResolvedValue({ rewards: [] })
    const wrapper = mount(DailyActivitiesView, { global })
    await flushPromises()
    const card = wrapper.findAll('section.card').find(item => item.text().includes('activities.consumption.title'))!
    await card.findAll('button')[1].trigger('click')
    await flushPromises()
    expect(drawDailyActivity).toHaveBeenCalledWith('consumption', 101, expect.any(String))
  })

  it('resumes an interrupted draw from the server summary', async () => {
    const summary = await getActivitySummary()
    getActivitySummary.mockResolvedValueOnce({ ...summary, pending_draws: [{ id: '53', type: 'spend_draw', count: 101 }] })
    resumeDailyActivityDraw.mockResolvedValue({ rewards: [], summary })
    const wrapper = mount(DailyActivitiesView, { global })
    await flushPromises()
    const pending = wrapper.findAll('section.card').find(item => item.text().includes('activities.pendingDraw'))!
    await pending.get('button').trigger('click')
    await flushPromises()
    expect(resumeDailyActivityDraw).toHaveBeenCalledWith('53')
  })

  it('maps reward types and requests the selected server-side filter', async () => {
    getActivityRewards.mockResolvedValueOnce({ items: [{ id: 2, type: 'spend_draw', amount: 0.75, created_at: '2026-09-02T02:00:00Z' }], total: 1, page: 1, page_size: 20 })
    const wrapper = mount(DailyActivitiesView, { global })
    await flushPromises()
    expect(wrapper.text()).toContain('activities.rewards.consumption')

    getActivityRewards.mockResolvedValueOnce({ items: [], total: 0, page: 1, page_size: 20 })
    await wrapper.find('select').setValue('invite_draw')
    await flushPromises()
    expect(getActivityRewards).toHaveBeenLastCalledWith({ page: 1, page_size: 20, type: 'invite_draw' })
  })

  it('links both recharge activity cards to the recharge store', async () => {
    const wrapper = mount(DailyActivitiesView, { global })
    await flushPromises()

    const rechargeLinks = wrapper.findAll('a[href="/recharge-store"]')
    expect(rechargeLinks).toHaveLength(2)
    expect(rechargeLinks.every(link => link.text().includes('activities.goRecharge'))).toBe(true)
  })

  it('keeps the invite link action inside the invite card', async () => {
    const wrapper = mount(DailyActivitiesView, { global })
    await flushPromises()

    const inviteCard = wrapper.findAll('section.card').find(card => card.text().includes('activities.invite.title'))
    expect(inviteCard?.text()).toContain('activities.copyLink')
  })
})


describe('DailyActivitiesView rate discount', () => {
  it('shows the independent rate-discount snapshot even when daily activities are disabled', async () => {
    getActivitySummary.mockResolvedValueOnce({
      enabled: false, activity_date: '2026-09-02', timezone: 'Asia/Shanghai', next_reset_at: '',
      rate_discount: { user_id: 7, spend_usd: 480, tier_threshold_usd: 200, next_tier_threshold_usd: 500, rate_percent: 99, config_version: 2, qualification_date: '2026-09-02', window_start: '2026-08-03T16:00:00Z', window_end: '2026-09-02T16:00:00Z', next_refresh_at: '2026-09-03T16:00:00Z', coverage_complete: true, captured_at: '2026-09-02T16:00:00Z' },
    })
    const wrapper = mount(DailyActivitiesView, { global: { stubs: {
      AppLayout: { template: '<main><slot /></main>' },
      Icon: true,
      RouterLink: { props: ['to'], template: '<a :href="to"><slot /></a>' },
    } } })
    await flushPromises()
    expect(wrapper.find('[data-test="activity-rate-discount"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('activities.rateDiscount.next')
    expect(wrapper.text()).toContain('activities.disabled')
  })

  it('keeps the last verified tier visible without showing incomplete spend or a gap', async () => {
    getActivitySummary.mockResolvedValueOnce({
      enabled: true, activity_date: '2026-12-15', timezone: 'Asia/Shanghai', next_reset_at: '',
      daily_gift: { eligible: false, claimed: false, amount: 0, threshold: 10, reward_min: 0, reward_max: 0.5 },
      recharge: { amount: 0, threshold: 50, available_draws: 0, reward_min: 0.5, reward_max: 1 },
      consumption: { amount: 0, threshold: 50, available_draws: 0, reward_min: 0.5, reward_max: 1 },
      invite: { qualified_count: 0, required_count: 5, available_draws: 0, qualification_amount: 10, reward_min: 5, reward_max: 10 },
      rate_discount: { user_id: 7, spend_usd: null, tier_threshold_usd: 200, next_tier_threshold_usd: null, rate_percent: 99, config_version: 2, qualification_date: '2026-12-15', window_start: '2026-11-14T16:00:00Z', window_end: '2026-12-14T16:00:00Z', next_refresh_at: '2026-12-15T16:00:00Z', coverage_complete: false, coverage_reason: 'incomplete_daily_coverage', captured_at: '2026-12-14T16:00:00Z' },
    })
    const wrapper = mount(DailyActivitiesView, { global: { stubs: {
      AppLayout: { template: '<main><slot /></main>' }, Icon: true,
      RouterLink: { props: ['to'], template: '<a :href="to"><slot /></a>' },
    } } })
    await flushPromises()
    const card = wrapper.get('[data-test="activity-rate-discount"]')
    expect(card.text()).toContain('activities.rateDiscount.tier')
    expect(card.text()).toContain('activities.rateDiscount.unavailable')
    expect(card.text()).not.toContain('activities.rateDiscount.spend')
    expect(card.text()).not.toContain('activities.rateDiscount.next:')
  })
})
