import { beforeEach, describe, expect, it, vi } from 'vitest'
import { drawDailyActivity, resumeDailyActivityDraw } from '../user'

const { post } = vi.hoisted(() => ({ post: vi.fn() }))
vi.mock('../client', () => ({ apiClient: { post } }))
vi.mock('../auth', () => ({
  resolveWeChatOAuthStartStrict: vi.fn(),
  prepareOAuthBindAccessTokenCookie: vi.fn(),
}))

describe('daily activity draw API', () => {
  beforeEach(() => {
    post.mockReset()
    post.mockResolvedValue({ data: { rewards: [], remaining_count: 0 } })
  })

  it.each([1, 50, 51, 101])('sends %i consumption draws in one request', async count => {
    await drawDailyActivity('consumption', count, 'key')
    expect(post).toHaveBeenCalledOnce()
    expect(post).toHaveBeenCalledWith('/user/activities/draw',
      { activity_type: 'spend_draw', count, idempotency_key: 'key' },
      { timeout: 0, headers: { 'Idempotency-Key': 'key' } })
  })

  it('rejects invalid counts before sending', async () => {
    for (const count of [0, -1, 1.5, NaN, 2147483648]) {
      await expect(drawDailyActivity('consumption', count, 'key')).rejects.toMatchObject({ status: 400 })
    }
    expect(post).not.toHaveBeenCalled()
  })

  it('resumes by request ID', async () => {
    await resumeDailyActivityDraw('53')
    expect(post).toHaveBeenCalledWith('/user/activities/draw', { resume_request_id: '53' }, { timeout: 0 })
  })
})
