import { afterEach, describe, expect, it } from 'vitest'
import { mount, type VueWrapper } from '@vue/test-utils'

import DateTimePicker from '../../src/components/DateTimePicker.vue'

const mounted: VueWrapper[] = []

function mountPicker(props: Record<string, unknown>): VueWrapper {
  const wrapper = mount(DateTimePicker, {
    props: { modelValue: '', ...props },
    attachTo: document.body,
  })
  mounted.push(wrapper)
  return wrapper
}

afterEach(() => {
  mounted.splice(0).forEach((wrapper) => wrapper.unmount())
  document.body.innerHTML = ''
})

describe('DateTimePicker 纯日期模式', () => {
  it('按 YYYY-MM-DD 展示，不出现时刻选择', async () => {
    const wrapper = mountPicker({ modelValue: '2026-12-09', mode: 'date', compact: true })
    expect(wrapper.text()).toContain('2026-12-09')

    await wrapper.find('button').trigger('click')
    const dialog = wrapper.find('[role="dialog"]')
    expect(dialog.exists()).toBe(true)
    expect(dialog.attributes('aria-label')).toBe('选择日期')
    expect(dialog.text()).not.toContain('时间')
  })

  it('选中日期后回填 YYYY-MM-DD 并收起面板', async () => {
    const wrapper = mountPicker({ modelValue: '2026-12-09', mode: 'date' })
    await wrapper.find('button').trigger('click')

    const dialog = wrapper.find('[role="dialog"]')
    const dayButton = dialog.findAll('button').find((button) => button.text() === '20')
    expect(dayButton).toBeTruthy()
    await dayButton!.trigger('click')

    expect(wrapper.emitted('update:modelValue')?.[0]).toEqual(['2026-12-20'])
    expect(wrapper.find('[role="dialog"]').exists()).toBe(false)
  })

  it('未选择时显示占位文案，且允许选择过去日期', async () => {
    const wrapper = mountPicker({ modelValue: '', mode: 'date', placeholder: '开始日期' })
    expect(wrapper.text()).toContain('开始日期')

    await wrapper.find('button').trigger('click')
    const dialog = wrapper.find('[role="dialog"]')
    // 审计筛选需要回看历史，过去日期不应被禁用（排期的 datetime 模式才禁用）。
    expect(dialog.findAll('button[disabled]').length).toBe(0)
  })
})
