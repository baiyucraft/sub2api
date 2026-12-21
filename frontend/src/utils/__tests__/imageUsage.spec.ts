import { describe, expect, it } from 'vitest'
import { formatImageBillingSize, formatImageSizeBreakdown } from '../imageUsage'

describe('8K usage', () => {
  it('keeps the tier and mixed image breakdown', () => {
    const row = { image_size: '8K', image_size_breakdown: { '8K': 2, '2K': 1 } }
    expect(formatImageBillingSize(row, key => key)).toBe('8K')
    expect(formatImageSizeBreakdown(row)).toBe('2K x 1, 8K x 2')
  })
})
