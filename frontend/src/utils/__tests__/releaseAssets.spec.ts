import { afterEach, describe, expect, it, vi } from 'vitest'
import { reloadForMissingChunk } from '../releaseAssets'

describe('release asset recovery', () => {
  afterEach(() => {
    vi.restoreAllMocks()
    vi.useRealTimers()
    sessionStorage.removeItem('chunk_reload_attempted')
  })

  it('shares a reload limit across router and Vite failures', () => {
    vi.useFakeTimers()
    const reload = vi.fn()
    expect(reloadForMissingChunk(new Error('Failed to fetch dynamically imported module: /assets/view.js'), reload)).toBe(true)
    expect(reloadForMissingChunk(new Error('Unable to preload CSS for /assets/style.css'), reload)).toBe(false)
    expect(reload).toHaveBeenCalledTimes(1)
    vi.advanceTimersByTime(60_000)
    expect(reloadForMissingChunk(new Error('Importing a module script failed.'), reload)).toBe(true)
    expect(reload).toHaveBeenCalledTimes(2)
  })

  it('does not trigger a reload loop when storage is unavailable or the error is unrelated', () => {
    const reload = vi.fn()
    expect(reloadForMissingChunk(new Error('unrelated failure'), reload)).toBe(false)
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => { throw new Error('storage unavailable') })
    expect(reloadForMissingChunk(new Error('Loading chunk 5 failed'), reload)).toBe(false)
    expect(reload).not.toHaveBeenCalled()
  })
})
