import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createI18n } from 'vue-i18n'
import zhSettings from '@/i18n/locales/zh/admin/settings'
import zhCommon from '@/i18n/locales/zh/common'
import zhDashboard from '@/i18n/locales/zh/dashboard'
import RegistrationIPBlacklistEditor from '../RegistrationIPBlacklistEditor.vue'

const api = vi.hoisted(() => ({
  getRegistrationIPBlacklist: vi.fn(),
  importRegistrationIPs: vi.fn(),
  removeRegistrationIP: vi.fn()
}))
vi.mock('@/api', () => ({ adminAPI: { settings: api } }))

function editor() {
  return mount(RegistrationIPBlacklistEditor, {
    attachTo: document.body,
    global: {
      plugins: [createI18n({ legacy: false, locale: 'zh', messages: { zh: { ...zhCommon, pagination: zhDashboard.pagination, admin: zhSettings } } })],
      stubs: { teleport: true }
    }
  })
}

let wrapper: ReturnType<typeof editor>
beforeEach(() => {
  vi.resetAllMocks()
  api.getRegistrationIPBlacklist.mockResolvedValue({ entries: ['192.0.2.1'], max: 20000 })
})
afterEach(() => wrapper.unmount())

describe('RegistrationIPBlacklistEditor', () => {
  it('保留旧条目，展示逐行结果并仅在二次确认后移除单条', async () => {
    wrapper = editor()
    await flushPromises()
    expect(wrapper.text()).toContain('已保存 1 / 20000')
    await wrapper.get('[data-testid="ip-manage"]').trigger('click')
    const text = '2001:db8::1\n192.0.2.1\n192.0.2.2/24'
    api.importRegistrationIPs.mockResolvedValue({
      entries: ['192.0.2.1', '2001:db8::1'], max: 20000, added: 1, duplicates: 1, invalid: 1,
      issues: [{ line: 2, reason: 'duplicate' }, { line: 3, reason: 'host_bits' }]
    })
    await wrapper.get('textarea').setValue(text)
    await wrapper.get('[data-testid="ip-import"]').trigger('click')
    await flushPromises()
    expect(api.importRegistrationIPs).toHaveBeenCalledWith(text)
    expect(wrapper.text()).toContain('新增 1 条，重复 1 条，无效 1 条')
    expect(wrapper.text()).toContain('第 3 行 · 主机位非零')
    expect(wrapper.text()).toContain('第 2 行 · 与已保存')
    await wrapper.get('input[type="search"]').setValue('DB8')
    expect(wrapper.findAll('[data-testid="ip-remove"]')).toHaveLength(1)
    await wrapper.get('[data-testid="ip-remove"]').trigger('click')
    expect(api.removeRegistrationIP).not.toHaveBeenCalled()
    api.removeRegistrationIP.mockResolvedValue({ entries: ['192.0.2.1'], max: 20000 })
    await wrapper.get('[data-testid="ip-confirm"]').trigger('click')
    await flushPromises()
    expect(api.removeRegistrationIP).toHaveBeenCalledWith('2001:db8::1')
    await wrapper.get('input[type="search"]').setValue('')
    expect(wrapper.get('code').text()).toBe('192.0.2.1')
  })

  it('文件先追加到输入框，超过 1200 条时只渲染一页', async () => {
    wrapper = editor()
    await flushPromises()
    await wrapper.get('[data-testid="ip-manage"]').trigger('click')
    const entries = Array.from({ length: 1250 }, (_, i) => '2001:db8::' + (i + 1).toString(16))
    const text = entries.join('\n')
    await wrapper.get('textarea').setValue('203.0.113.1')
    const picker = wrapper.get('input[type="file"]')
    Object.defineProperty(picker.element, 'files', { value: [{ size: text.length, arrayBuffer: async () => new TextEncoder().encode(text).buffer }] })
    await picker.trigger('change')
    await flushPromises()
    expect(wrapper.get('textarea').element.value).toEqual('203.0.113.1\n' + text)
    expect(api.importRegistrationIPs).not.toHaveBeenCalled()
    api.importRegistrationIPs.mockResolvedValue({
      entries: ['192.0.2.1', '203.0.113.1', ...entries], max: 20000, added: 1251, duplicates: 0, invalid: 0, issues: []
    })
    await wrapper.get('[data-testid="ip-import"]').trigger('click')
    await flushPromises()
    expect(wrapper.findAll('[data-testid="ip-remove"]')).toHaveLength(50)
    expect(wrapper.get('textarea').element.value).toBe('')
    await wrapper.get('input[type="search"]').setValue(entries[1249])
    expect(wrapper.get('code').text()).toBe(entries[1249])
  })

  it('加载失败禁用写入，冲突后保留粘贴内容和原有条目', async () => {
    api.getRegistrationIPBlacklist.mockRejectedValueOnce(new Error('offline'))
    wrapper = editor()
    await flushPromises()
    expect(wrapper.get('[data-testid="ip-manage"]').attributes('disabled')).toBeDefined()
    await wrapper.get('[role="alert"] button').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="ip-manage"]').trigger('click')
    api.importRegistrationIPs.mockRejectedValueOnce({ reason: 'REGISTRATION_IP_CONFLICT' })
    await wrapper.get('textarea').setValue('203.0.113.1')
    await wrapper.get('[data-testid="ip-import"]').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('名单已变更')
    expect(wrapper.get('textarea').element.value).toBe('203.0.113.1')
    expect(wrapper.get('code').text()).toBe('192.0.2.1')
  })
})
