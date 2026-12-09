import { afterEach, describe, expect, it, vi } from 'vitest'
import { mount, type VueWrapper } from '@vue/test-utils'

import RowActions from '../../src/components/RowActions.vue'
import type { RowActionItem } from '../../src/components/RowActions.vue'

const mounted: VueWrapper[] = []

function mountActions(items: RowActionItem[], props: Record<string, unknown> = {}): VueWrapper {
  const wrapper = mount(RowActions, {
    props: { items, ...props },
    attachTo: document.body,
  })
  mounted.push(wrapper)
  return wrapper
}

afterEach(() => {
  mounted.splice(0).forEach((wrapper) => wrapper.unmount())
  document.body.innerHTML = ''
})

describe('RowActions 列表行内操作栏', () => {
  it('空操作列表时不渲染按钮或菜单，支持 emptyText 占位', () => {
    const empty = mountActions([])
    expect(empty.findAll('button')).toHaveLength(0)

    const placeholder = mountActions([], { emptyText: '—' })
    expect(placeholder.findAll('button')).toHaveLength(0)
    expect(placeholder.text()).toBe('—')
  })

  it('总数 <= 3 时全部直接平铺，不渲染「更多」下拉菜单', () => {
    const items: RowActionItem[] = [
      { key: 'edit', label: '编辑', tone: 'primary', onSelect: vi.fn() },
      { key: 'test', label: '测试发送', onSelect: vi.fn() },
      { key: 'remove', label: '删除', danger: true, onSelect: vi.fn() },
    ]
    const wrapper = mountActions(items)
    const buttons = wrapper.findAll('button')

    expect(buttons).toHaveLength(3)
    expect(buttons.map((b) => b.text())).toEqual(['编辑', '测试发送', '删除'])
    expect(wrapper.find('[aria-haspopup="menu"]').exists()).toBe(false)
    expect(buttons[0].classes()).toContain('btn-soft')
    expect(buttons[1].classes()).toContain('btn-ghost')
    expect(buttons[2].classes()).toContain('btn-danger')
  })

  it('总数 > 3 时外放前 2 项 + 「更多」菜单，按钮槽位严格 <= 3', async () => {
    const callbacks = [vi.fn(), vi.fn(), vi.fn(), vi.fn()]
    const items: RowActionItem[] = [
      { key: 'debug', label: '调试', tone: 'primary', onSelect: callbacks[0] },
      { key: 'copy', label: '复制', onSelect: callbacks[1] },
      { key: 'diff', label: '上游 Diff', dividerBefore: true, onSelect: callbacks[2] },
      { key: 'promote', label: '申请晋级', onSelect: callbacks[3] },
    ]
    const wrapper = mountActions(items)
    const triggers = wrapper.findAll('button')

    expect(triggers).toHaveLength(3)
    expect(triggers[0].text()).toBe('调试')
    expect(triggers[1].text()).toBe('复制')
    expect(triggers[2].attributes('aria-haspopup')).toBe('menu')
    expect(triggers[2].text()).toContain('更多')

    await triggers[0].trigger('click')
    expect(callbacks[0]).toHaveBeenCalledTimes(1)

    await triggers[2].trigger('click')
    const menu = document.body.querySelector('[role="menu"]')
    expect(menu).not.toBeNull()
    const menuItems = menu!.querySelectorAll('[role="menuitem"]')
    expect(menuItems).toHaveLength(2)
    expect(menuItems[0].textContent?.trim()).toBe('上游 Diff')
    expect(menuItems[1].textContent?.trim()).toBe('申请晋级')
    // 首项若带 dividerBefore，晋升为菜单首项时不应渲染顶部多余分割线
    expect(menu!.querySelectorAll('.border-t')).toHaveLength(0)

    ;(menuItems[1] as HTMLButtonElement).click()
    expect(callbacks[3]).toHaveBeenCalledTimes(1)
  })

  it('inlineKeys 指定时只保留该动作行内展示，其余全部收纳进「更多」', async () => {
    const callbacks = [vi.fn(), vi.fn(), vi.fn()]
    const items: RowActionItem[] = [
      { key: 'run_now', label: '立即执行', tone: 'primary', onSelect: callbacks[0] },
      { key: 'copy', label: '复制', onSelect: callbacks[1] },
      { key: 'delete', label: '删除', danger: true, onSelect: callbacks[2] },
    ]
    // 3 项时默认会全部平铺；显式 inlineKeys 后应强制「复制」行内 + 其余进「更多」。
    const wrapper = mountActions(items, { inlineKeys: ['copy'] })
    const buttons = wrapper.findAll('button')

    expect(buttons).toHaveLength(2)
    expect(buttons[0].text()).toBe('复制')
    expect(buttons[1].attributes('aria-haspopup')).toBe('menu')
    expect(buttons[1].text()).toContain('更多')

    await buttons[1].trigger('click')
    const menu = document.body.querySelector('[role="menu"]')
    expect(menu).not.toBeNull()
    const menuItems = menu!.querySelectorAll('[role="menuitem"]')
    expect(Array.from(menuItems).map((item) => item.textContent?.trim())).toEqual([
      '立即执行',
      '删除',
    ])
  })

  it('禁用按钮不会触发回调且点击不向外冒泡', async () => {
    const onParentClick = vi.fn()
    const onDisabledClick = vi.fn()
    const onEnabledClick = vi.fn()

    const Host = {
      components: { RowActions },
      setup() {
        const items: RowActionItem[] = [
          { key: 'a', label: '禁用项', disabled: true, onSelect: onDisabledClick },
          { key: 'b', label: '可用项', onSelect: onEnabledClick },
        ]
        return { items, onParentClick }
      },
      template: `<div @click="onParentClick"><RowActions :items="items" /></div>`,
    }

    const wrapper = mount(Host, { attachTo: document.body })
    mounted.push(wrapper)

    const buttons = wrapper.findAll('button')
    await buttons[0].trigger('click')
    await buttons[1].trigger('click')

    expect(onDisabledClick).not.toHaveBeenCalled()
    expect(onEnabledClick).toHaveBeenCalledTimes(1)
    expect(onParentClick).not.toHaveBeenCalled()
  })
})
