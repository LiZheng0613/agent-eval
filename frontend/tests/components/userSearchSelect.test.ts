import { afterEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { createPinia } from 'pinia'

import UserSearchSelect from '../../src/components/UserSearchSelect.vue'
import { onboardingApi } from '../../src/api/onboarding'

vi.mock('../../src/api/onboarding', () => ({
  onboardingApi: { userOptions: vi.fn() },
}))

const userOptions = vi.mocked(onboardingApi.userOptions)
const mounted: VueWrapper[] = []

function mountSelect(props: Record<string, unknown> = {}): VueWrapper {
  const wrapper = mount(UserSearchSelect, {
    props: { modelValue: '', projectId: 7, ...props },
    global: { plugins: [createPinia()] },
    attachTo: document.body,
  })
  mounted.push(wrapper)
  return wrapper
}

afterEach(() => {
  mounted.splice(0).forEach((wrapper) => wrapper.unmount())
  document.body.innerHTML = ''
})

describe('UserSearchSelect 责任人模糊搜索下拉框', () => {
  it('聚焦即加载候选，选择后回写展示名并抛出 select 事件', async () => {
    userOptions.mockResolvedValue([
      { id: 1, username: 'qa_owner', display_name: '项目执行者（演示）' },
    ])
    const wrapper = mountSelect()
    const input = wrapper.get('input')

    await input.trigger('focus')
    await flushPromises()

    expect(userOptions).toHaveBeenCalledWith(7, '')
    const options = wrapper.findAll('[role="option"]')
    expect(options).toHaveLength(1)
    expect(options[0].text()).toContain('项目执行者（演示）')
    expect(options[0].text()).toContain('@qa_owner')

    await options[0].trigger('mousedown')
    await options[0].trigger('click')

    expect(wrapper.emitted('update:modelValue')?.at(-1)).toEqual(['项目执行者（演示）'])
    expect(wrapper.emitted('select')?.at(-1)?.[0]).toMatchObject({
      username: 'qa_owner',
      display_name: '项目执行者（演示）',
    })
  })

  it('支持保留历史自定义责任人并在清除时抛出 clear 事件', async () => {
    userOptions.mockResolvedValue([])
    const wrapper = mountSelect({ modelValue: '核心业务组' })
    const input = wrapper.get('input')
    expect((input.element as HTMLInputElement).value).toBe('核心业务组')

    await wrapper.get('button[aria-label="清除责任人"]').trigger('click')

    expect(wrapper.emitted('update:modelValue')?.at(-1)).toEqual([''])
    expect(wrapper.emitted('clear')).toHaveLength(1)
  })
})
