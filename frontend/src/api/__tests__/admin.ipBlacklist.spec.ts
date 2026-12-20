import { expect, it, vi } from 'vitest'

const apiClient = vi.hoisted(() => ({
  get: vi.fn().mockResolvedValue({ data: {} }),
  post: vi.fn().mockResolvedValue({ data: {} })
}))
vi.mock('@/api/client', () => ({ apiClient }))

import { getRegistrationIPBlacklist, importRegistrationIPs, removeRegistrationIP } from '@/api/admin/settings'

it('uses dedicated admin endpoints and never replaces the whole list', async () => {
  const path = '/admin/settings/registration-ip-blacklist'
  await getRegistrationIPBlacklist()
  await importRegistrationIPs('192.0.2.1\n2001:db8::1')
  await removeRegistrationIP('192.0.2.1')
  expect(apiClient.get).toHaveBeenCalledWith(path)
  expect(apiClient.post).toHaveBeenNthCalledWith(1, path + '/import', { text: '192.0.2.1\n2001:db8::1' })
  expect(apiClient.post).toHaveBeenNthCalledWith(2, path + '/remove', { entry: '192.0.2.1' })
})
