import { mount } from '@vue/test-utils'
import { createI18n } from 'vue-i18n'
import { afterEach, describe, expect, it, vi } from 'vitest'
import upstream from '@/i18n/locales/zh/admin/upstreamManagement'
import AdaptiveSchedulingStatus from '../AdaptiveSchedulingStatus.vue'
import { adaptiveDeadline } from '@/utils/adaptiveScheduling'

const i18n = createI18n({ legacy: false, locale: 'zh', messages: { zh: { admin: upstream } } })
const global = { plugins: [i18n] }

describe('AdaptiveSchedulingStatus', () => {
  afterEach(() => { vi.useRealTimers() })

  it('counts down from arrival, retains its deadline after remount and never infers recovery', async () => {
    vi.useFakeTimers()
    const snapshot = {
      source: 'runtime_event', route_state: 'healthy', account_state: 'open', reason: 'account_open',
      failures: 3, samples: 7, probe: false, recent_overload: false, retry_after_seconds: 4,
      configured_concurrency: 8, effective_concurrency: 2
    }
    adaptiveDeadline(snapshot)
    await vi.advanceTimersByTimeAsync(1000)
    const wrapper = mount(AdaptiveSchedulingStatus, { props: { snapshot }, global })
    expect(wrapper.get('summary').text()).toContain('真实事件')
    expect(wrapper.text()).toContain('并发 2 / 8')
    expect(wrapper.text()).toContain('3 秒后可重试')
    expect(wrapper.text()).toContain('3 / 7')
    await vi.advanceTimersByTimeAsync(1000)
    expect(wrapper.text()).toContain('2 秒后可重试')
    wrapper.unmount()
    const dialog = mount(AdaptiveSchedulingStatus, { props: { snapshot, expanded: true }, global })
    expect(dialog.text()).toContain('2 秒后可重试')
    await vi.advanceTimersByTimeAsync(2000)
    expect(dialog.text()).toContain('已到期，待刷新')
    expect(dialog.text()).toContain('账号熔断')
    await dialog.setProps({ snapshot: { ...snapshot, source: 'other', reason: 'new_reason', retry_after_seconds: 0 } })
    expect(dialog.text()).toContain('new_reason')
    expect(dialog.text()).not.toContain('已到期')
    expect(dialog.text()).not.toContain('真实事件')
    dialog.unmount()
  })
})
