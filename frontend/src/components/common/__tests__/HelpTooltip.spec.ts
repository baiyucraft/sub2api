import { afterEach, describe, expect, it, vi } from 'vitest'
import { enableAutoUnmount, mount } from '@vue/test-utils'
import { nextTick } from 'vue'
import HelpTooltip from '@/components/common/HelpTooltip.vue'

enableAutoUnmount(afterEach)

function getTooltipElement(): HTMLDivElement {
  const tooltip = document.body.querySelector('[role="tooltip"]')
  if (!(tooltip instanceof HTMLDivElement)) {
    throw new Error('tooltip element not found')
  }
  return tooltip
}

describe('HelpTooltip', () => {
  afterEach(() => {
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
    document.body.innerHTML = ''
  })

  it('clamps mobile edges, flips below the trigger and ignores document scroll offsets', async () => {
    vi.spyOn(window, 'innerWidth', 'get').mockReturnValue(390)
    vi.spyOn(window, 'innerHeight', 'get').mockReturnValue(844)
    vi.spyOn(window, 'scrollY', 'get').mockReturnValue(1000)
    vi.spyOn(window, 'scrollX', 'get').mockReturnValue(50)
    vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function () {
      return (this.getAttribute('role') === 'tooltip'
        ? { top: 0, bottom: 500, left: 0, right: 358, width: 358, height: 500 }
        : { top: 50, bottom: 74, left: 360, right: 385, width: 25, height: 24 }) as DOMRect
    })
    const wrapper = mount(HelpTooltip, { attachTo: document.body, props: { trigger: 'click', content: 'mobile distribution details' } })
    await wrapper.get('.group').trigger('click')
    await nextTick()
    expect(getTooltipElement().dataset.placement).toBe('bottom')
    expect(getTooltipElement().style.top).toBe('82px')
    expect(getTooltipElement().style.left).toBe('16px')
    expect(getTooltipElement().style.maxWidth).toBe('calc(100vw - 32px)')
    wrapper.unmount()
  })

  it('keeps a top placement when there is room and clamps the left edge', async () => {
    vi.spyOn(window, 'innerWidth', 'get').mockReturnValue(1440)
    vi.spyOn(window, 'innerHeight', 'get').mockReturnValue(900)
    vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function () {
      return (this.getAttribute('role') === 'tooltip'
        ? { top: 0, bottom: 240, left: 0, right: 384, width: 384, height: 240 }
        : { top: 500, bottom: 524, left: 10, right: 50, width: 40, height: 24 }) as DOMRect
    })
    const wrapper = mount(HelpTooltip, { attachTo: document.body, props: { content: 'desktop details' } })
    await wrapper.get('.group').trigger('mouseenter')
    await nextTick()
    expect(getTooltipElement().dataset.placement).toBe('top')
    expect(getTooltipElement().style.top).toBe('252px')
    expect(getTooltipElement().style.left).toBe('16px')
    wrapper.unmount()
  })

  it('keeps the existing hover interaction by default', async () => {
    const wrapper = mount(HelpTooltip, {
      attachTo: document.body,
      props: {
        content: 'hover details',
      },
    })

    const trigger = wrapper.get('.group')
    expect(document.body.querySelector('[role="tooltip"]')).toBeNull()

    await trigger.trigger('mouseenter')
    await nextTick()
    expect(getTooltipElement().textContent).toContain('hover details')

    await trigger.trigger('mouseleave')
    await nextTick()
    expect(document.body.querySelector('[role="tooltip"]')).toBeNull()

    wrapper.unmount()
  })

  it('keeps a hover tooltip open while the pointer moves between the trigger and the tooltip', async () => {
    const wrapper = mount(HelpTooltip, {
      attachTo: document.body,
      props: {
        content: 'copyable details',
      },
    })

    const trigger = wrapper.get('.group')
    expect(document.body.querySelector('[role="tooltip"]')).toBeNull()

    await trigger.trigger('mouseenter')
    await nextTick()
    const tooltip = getTooltipElement()
    expect(tooltip.textContent).toContain('copyable details')

    await trigger.trigger('mouseleave', { relatedTarget: tooltip })
    await nextTick()
    expect(getTooltipElement()).toBe(tooltip)

    tooltip.dispatchEvent(new MouseEvent('mouseleave', { relatedTarget: trigger.element }))
    await nextTick()
    expect(getTooltipElement()).toBe(tooltip)

    tooltip.dispatchEvent(new MouseEvent('mouseleave', { relatedTarget: null }))
    await nextTick()
    expect(document.body.querySelector('[role="tooltip"]')).toBeNull()

    wrapper.unmount()
  })

  it('supports click-to-toggle details and closes on outside click', async () => {
    const wrapper = mount(HelpTooltip, {
      attachTo: document.body,
      props: {
        content: 'click details',
        trigger: 'click',
      },
    })

    const trigger = wrapper.get('.group')
    expect(document.body.querySelector('[role="tooltip"]')).toBeNull()

    await trigger.trigger('click')
    await nextTick()
    const tooltip = getTooltipElement()
    expect(tooltip.textContent).toContain('click details')

    const closeButton = tooltip.querySelector('button[aria-label="Close"]')
    if (!(closeButton instanceof HTMLButtonElement)) {
      throw new Error('close button not found')
    }
    closeButton.click()
    await nextTick()
    expect(document.body.querySelector('[role="tooltip"]')).toBeNull()

    await trigger.trigger('click')
    await nextTick()
    expect(getTooltipElement().textContent).toContain('click details')

    document.body.dispatchEvent(new MouseEvent('click', { bubbles: true }))
    await nextTick()
    expect(document.body.querySelector('[role="tooltip"]')).toBeNull()

    wrapper.unmount()
  })

  it('opens adaptive details on keyboard focus and closes on blur or Escape', async () => {
    const wrapper = mount(HelpTooltip, {
      attachTo: document.body,
      props: { trigger: 'adaptive', content: 'account details' },
      slots: { trigger: '<button type="button">Account status</button>' },
    })
    const button = wrapper.get('button').element as HTMLButtonElement
    button.focus()
    await nextTick()
    expect(getTooltipElement().textContent).toContain('account details')
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }))
    await nextTick()
    expect(document.body.querySelector('[role="tooltip"]')).toBeNull()
    // Native button activation with Enter/Space emits a detail=0 click.
    for (const key of ['Enter', 'Space']) {
      button.dispatchEvent(new KeyboardEvent('keydown', { key, bubbles: true }))
      button.dispatchEvent(new MouseEvent('click', { bubbles: true, detail: 0 }))
      await nextTick()
      expect(getTooltipElement().textContent).toContain('account details')
      document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }))
      await nextTick()
      expect(document.body.querySelector('[role="tooltip"]')).toBeNull()
    }
    button.blur()
    button.focus()
    await nextTick()
    expect(getTooltipElement().textContent).toContain('account details')
    button.blur()
    await nextTick()
    expect(document.body.querySelector('[role="tooltip"]')).toBeNull()
    wrapper.unmount()
  })

  it('opens adaptive details on touch without requiring hover', async () => {
    vi.spyOn(window, 'matchMedia').mockReturnValue({ matches: true } as MediaQueryList)
    const wrapper = mount(HelpTooltip, {
      attachTo: document.body,
      props: { trigger: 'adaptive', content: 'touch details' },
    })
    const trigger = wrapper.get('.group')
    await trigger.trigger('click')
    await nextTick()
    expect(getTooltipElement().textContent).toContain('touch details')
    document.body.dispatchEvent(new MouseEvent('click', { bubbles: true }))
    await nextTick()
    expect(document.body.querySelector('[role="tooltip"]')).toBeNull()
    await trigger.trigger('click')
    await nextTick()
    expect(getTooltipElement().textContent).toContain('touch details')
    wrapper.unmount()
  })

  it('keeps adaptive details open on the first tap after compatibility mouse events', async () => {
    vi.spyOn(window, 'matchMedia').mockReturnValue({ matches: true } as MediaQueryList)
    const wrapper = mount(HelpTooltip, {
      attachTo: document.body,
      props: { trigger: 'adaptive', content: 'touch details' },
      slots: { trigger: '<button type="button">Report time</button>' },
    })
    const trigger = wrapper.get('.group')
    const button = wrapper.get('button')
    await trigger.trigger('mouseenter')
    expect(document.body.querySelector('[role="tooltip"]')).toBeNull()
    button.element.focus()
    button.element.dispatchEvent(new MouseEvent('click', { bubbles: true, detail: 1 }))
    await nextTick()
    expect(getTooltipElement().textContent).toContain('touch details')
    button.element.dispatchEvent(new MouseEvent('click', { bubbles: true, detail: 1 }))
    await nextTick()
    expect(document.body.querySelector('[role="tooltip"]')).toBeNull()
    wrapper.unmount()
  })

  it('only attaches viewport and document listeners while open', async () => {
    const documentAddSpy = vi.spyOn(document, 'addEventListener')
    const documentRemoveSpy = vi.spyOn(document, 'removeEventListener')
    const windowAddSpy = vi.spyOn(window, 'addEventListener')
    const windowRemoveSpy = vi.spyOn(window, 'removeEventListener')
    const wrapper = mount(HelpTooltip, { attachTo: document.body, props: { content: 'details' } })

    expect(documentAddSpy.mock.calls.some(([type]) => type === 'click' || type === 'keydown')).toBe(false)
    expect(windowAddSpy.mock.calls.some(([type]) => type === 'resize' || type === 'scroll')).toBe(false)

    await wrapper.get('.group').trigger('mouseenter')
    await nextTick()
    expect(documentAddSpy.mock.calls.some(([type]) => type === 'click')).toBe(true)
    expect(documentAddSpy.mock.calls.some(([type]) => type === 'keydown')).toBe(true)
    expect(windowAddSpy.mock.calls.some(([type]) => type === 'resize')).toBe(true)
    expect(windowAddSpy.mock.calls.some(([type]) => type === 'scroll')).toBe(true)

    await wrapper.get('.group').trigger('mouseleave')
    await nextTick()
    expect(documentRemoveSpy.mock.calls.some(([type]) => type === 'click')).toBe(true)
    expect(documentRemoveSpy.mock.calls.some(([type]) => type === 'keydown')).toBe(true)
    expect(windowRemoveSpy.mock.calls.some(([type]) => type === 'resize')).toBe(true)
    expect(windowRemoveSpy.mock.calls.some(([type]) => type === 'scroll')).toBe(true)

    wrapper.unmount()
  })

  it.each([
    { scrollX: 120, scrollY: 0 },
    { scrollX: 0, scrollY: 240 },
    { scrollX: 120, scrollY: 240 },
  ])('uses viewport coordinates when opening with scroll ($scrollX, $scrollY)', async ({ scrollX, scrollY }) => {
    vi.stubGlobal('scrollX', scrollX)
    vi.stubGlobal('scrollY', scrollY)
    const wrapper = mount(HelpTooltip, {
      attachTo: document.body,
      props: { content: 'positioned details' },
    })
    const trigger = wrapper.get('.group')
    vi.spyOn(trigger.element, 'getBoundingClientRect').mockReturnValue(new DOMRect(80, 160, 24, 24))

    await trigger.trigger('mouseenter')
    await nextTick()

    const tooltip = getTooltipElement()
    expect(tooltip.style.display).not.toBe('none')
    expect(tooltip.classList.contains('fixed')).toBe(true)
    expect(tooltip.style.left).toBe('92px')
    expect(tooltip.style.top).toBe('152px')
  })

  it('keeps the tooltip inside a narrow mobile viewport', async () => {
    vi.stubGlobal('innerWidth', 375)
    const wrapper = mount(HelpTooltip, {
      attachTo: document.body,
      props: { content: 'edge details' },
    })
    const trigger = wrapper.get('.group')
    // 图标贴在视口左侧、靠近顶部：居中会向左溢出，上方也放不下
    vi.spyOn(trigger.element, 'getBoundingClientRect').mockReturnValue(new DOMRect(20, 40, 16, 16))
    vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockReturnValue(new DOMRect(0, 0, 256, 80))

    await trigger.trigger('mouseenter')
    await nextTick()

    const tooltip = getTooltipElement()
    expect(tooltip.style.left).toBe('16px')
    expect(tooltip.style.top).toBe('64px')
  })

  it.each(['window scroll', 'nested scroll', 'resize'] as const)(
    'recalculates viewport coordinates for an open tooltip on %s',
    async (change) => {
      const container = document.createElement('div')
      document.body.appendChild(container)
      const wrapper = mount(HelpTooltip, {
        attachTo: container,
        props: { content: 'moving details', trigger: 'click' },
      })
      const trigger = wrapper.get('.group')
      const getBoundingClientRect = vi.spyOn(trigger.element, 'getBoundingClientRect')
        .mockReturnValue(new DOMRect(80, 160, 24, 24))

      await trigger.trigger('click')
      await nextTick()

      const tooltip = getTooltipElement()
      expect(tooltip.style.left).toBe('92px')
      expect(tooltip.style.top).toBe('152px')

      vi.stubGlobal('scrollX', 120)
      vi.stubGlobal('scrollY', 240)
      getBoundingClientRect.mockReturnValue(new DOMRect(40, 100, 32, 24))

      if (change === 'nested scroll') {
        container.dispatchEvent(new Event('scroll', { bubbles: false }))
      } else {
        window.dispatchEvent(new Event(change === 'resize' ? 'resize' : 'scroll'))
      }
      await nextTick()

      expect(tooltip.style.display).not.toBe('none')
      expect(getBoundingClientRect).toHaveBeenCalledTimes(2)
      expect(tooltip.style.left).toBe('56px')
      expect(tooltip.style.top).toBe('92px')
    },
  )
})
