import { afterEach, describe, expect, it } from 'vitest'
import { mount, type VueWrapper } from '@vue/test-utils'

import ExecutionNav from '../../src/components/ExecutionNav.vue'

const mounted: VueWrapper[] = []

function mountNav(props: Record<string, unknown> = {}): VueWrapper {
  const wrapper = mount(ExecutionNav, {
    props: { position: 3, total: 18, ...props },
    attachTo: document.body,
  })
  mounted.push(wrapper)
  return wrapper
}

afterEach(() => {
  mounted.splice(0).forEach((wrapper) => wrapper.unmount())
  document.body.innerHTML = ''
})

describe('ExecutionNav 执行级切换条', () => {
  it('展示位置计数并发出上一条 / 下一条事件', async () => {
    const wrapper = mountNav()
    expect(wrapper.text()).toContain('3')
    expect(wrapper.text()).toContain('18')

    const buttons = wrapper.findAll('button')
    expect(buttons).toHaveLength(2)
    await buttons[0].trigger('click')
    await buttons[1].trigger('click')

    expect(wrapper.emitted('prev')).toHaveLength(1)
    expect(wrapper.emitted('next')).toHaveLength(1)
  })

  it('第一条 / 最后一条时对应按钮禁用', () => {
    const first = mountNav({ position: 1, atStart: true })
    const firstButtons = first.findAll('button')
    expect(firstButtons[0].attributes('disabled')).toBeDefined()
    expect(firstButtons[1].attributes('disabled')).toBeUndefined()

    const last = mountNav({ position: 18, atEnd: true })
    const lastButtons = last.findAll('button')
    expect(lastButtons[0].attributes('disabled')).toBeUndefined()
    expect(lastButtons[1].attributes('disabled')).toBeDefined()
  })

  it('跨页加载时显示加载态并禁用两侧按钮', () => {
    const wrapper = mountNav({ loading: 'next' })
    expect(wrapper.text()).toContain('加载中')
    const buttons = wrapper.findAll('button')
    expect(buttons[0].attributes('disabled')).toBeDefined()
    expect(buttons[1].attributes('disabled')).toBeDefined()
  })

  it('定位中 / 未定位时保留返回与重试入口', async () => {
    const locating = mountNav({ locating: true })
    expect(locating.text()).toContain('正在定位')

    const unlocated = mountNav({ unlocated: true })
    expect(unlocated.text()).toContain('未定位到翻看队列')
    const retry = unlocated.findAll('button').find((button) => button.text().includes('重试'))
    expect(retry).toBeTruthy()
    await retry!.trigger('click')
    expect(unlocated.emitted('retry')).toHaveLength(1)
  })

  it('上一条绑定 J、下一条绑定 K', () => {
    const wrapper = mountNav()
    const buttons = wrapper.findAll('button')
    expect(buttons[0].attributes('aria-keyshortcuts')).toBe('J')
    expect(buttons[1].attributes('aria-keyshortcuts')).toBe('K')
  })

  it('快捷键提示不作为可点击按钮', () => {
    const wrapper = mountNav()
    expect(wrapper.findAll('kbd').map((item) => item.text())).toEqual(['J', 'K'])
  })
})
