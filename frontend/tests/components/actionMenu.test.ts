import { afterEach, describe, expect, it } from 'vitest'
import { mount, type VueWrapper } from '@vue/test-utils'

import ActionMenu from '../../src/components/ActionMenu.vue'
import type { ActionMenuItem } from '../../src/components/ActionMenu.vue'

const items: ActionMenuItem[] = [{ key: 'view', label: '查看详情', onSelect: () => {} }]

const mounted: VueWrapper[] = []

function mountMenu(): VueWrapper {
  const wrapper = mount(ActionMenu, {
    props: { items },
    attachTo: document.body,
  })
  mounted.push(wrapper)
  return wrapper
}

function openMenus(): number {
  return document.body.querySelectorAll('[role="menu"]').length
}

afterEach(() => {
  mounted.splice(0).forEach((wrapper) => wrapper.unmount())
  document.body.innerHTML = ''
})

describe('ActionMenu 互斥展开', () => {
  it('点击另一个「更多」按钮时收起已展开的菜单', async () => {
    const first = mountMenu()
    const second = mountMenu()

    await first.get('button').trigger('click')
    expect(openMenus()).toBe(1)
    expect(first.get('button').attributes('aria-expanded')).toBe('true')

    // 触发按钮带有 @click.stop，冒泡阶段收不到事件，必须由捕获阶段兜底
    await second.get('button').trigger('click')
    expect(openMenus()).toBe(1)
    expect(first.get('button').attributes('aria-expanded')).toBe('false')
    expect(second.get('button').attributes('aria-expanded')).toBe('true')
  })

  it('再次点击同一个按钮可以收起菜单', async () => {
    const menu = mountMenu()

    await menu.get('button').trigger('click')
    expect(openMenus()).toBe(1)

    await menu.get('button').trigger('click')
    expect(openMenus()).toBe(0)
    expect(menu.get('button').attributes('aria-expanded')).toBe('false')
  })

  it('点击行数据等外部区域（即使调用了 stopPropagation）也会收起菜单', async () => {
    const menu = mountMenu()
    const row = document.createElement('div')
    row.addEventListener('click', (event) => event.stopPropagation())
    document.body.appendChild(row)

    await menu.get('button').trigger('click')
    expect(openMenus()).toBe(1)

    row.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))
    await Promise.resolve()

    expect(openMenus()).toBe(0)
    expect(menu.get('button').attributes('aria-expanded')).toBe('false')
  })

  it('点击菜单项后收起并执行回调', async () => {
    let selected = 0
    const menu = mount(ActionMenu, {
      props: {
        items: [{ key: 'run', label: '立即执行', onSelect: () => (selected += 1) }],
      },
      attachTo: document.body,
    })
    mounted.push(menu)

    await menu.get('button').trigger('click')
    const panel = document.body.querySelector('[role="menu"]')
    expect(panel).not.toBeNull()
    ;(panel!.querySelector('[role="menuitem"]') as HTMLButtonElement).click()
    await Promise.resolve()

    expect(selected).toBe(1)
    expect(openMenus()).toBe(0)
  })
})
