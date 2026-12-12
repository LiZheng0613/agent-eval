import { afterEach, beforeAll, describe, expect, it } from 'vitest'
import { mount, type VueWrapper } from '@vue/test-utils'

import ExecutionQueueDrawer from '../../src/components/ExecutionQueueDrawer.vue'
import {
  DEFAULT_TRIAGE_QUEUE_QUERY,
  toExecutionQueueRow,
  triageItemToExecutionQueueRow,
} from '../../src/utils/executionQueue'

beforeAll(() => {
  Object.defineProperty(window, 'matchMedia', {
    writable: true,
    value: (query: string) => ({
      matches: false,
      media: query,
      onchange: null,
      addListener: () => undefined,
      removeListener: () => undefined,
      addEventListener: () => undefined,
      removeEventListener: () => undefined,
      dispatchEvent: () => false,
    }),
  })
})

const mounted: VueWrapper[] = []

function row(id: number, status: string, name: string) {
  return toExecutionQueueRow({
    id,
    task_id: 7,
    case_id: 1000 + id,
    case_code: `CASE-${id}`,
    case_name: name,
    status,
    attempt_no: 1,
    pass_flag: status === 'PASS',
    total_score: status === 'PASS' ? 96 : 42,
    latency_ms: 2000,
  })
}

function mountDrawer(props: Record<string, unknown> = {}): VueWrapper {
  const wrapper = mount(ExecutionQueueDrawer, {
    props: {
      open: true,
      rows: [row(3, 'FAIL', '合同金额'), row(2, 'ERROR', '上游超时'), row(1, 'PASS', '主体一致')],
      scope: 'all',
      currentId: 3,
      allTotal: 48,
      failedTotal: 18,
      loadedPages: 1,
      pageCount: 1,
      ...props,
    },
    global: { stubs: { teleport: true } },
    attachTo: document.body,
  })
  mounted.push(wrapper)
  return wrapper
}

afterEach(() => {
  mounted.splice(0).forEach((wrapper) => wrapper.unmount())
  document.body.innerHTML = ''
})

describe('ExecutionQueueDrawer 结果队列抽屉', () => {
  it('展示全部 / 未通过数量与当前行，点击行发出跳转事件', async () => {
    const wrapper = mountDrawer()
    expect(wrapper.text()).toContain('本批次结果')
    expect(wrapper.text()).toContain('48')
    expect(wrapper.text()).toContain('18')
    expect(wrapper.find('[data-current="true"]').attributes('data-execution-id')).toBe('3')

    await wrapper.find('[data-execution-id="2"]').trigger('click')
    expect(wrapper.emitted('select')?.[0]).toEqual([2])
  })

  it('范围切换与关闭均发出事件', async () => {
    const wrapper = mountDrawer()
    const failedButton = wrapper
      .findAll('button')
      .find((button) => button.text().includes('未通过'))
    await failedButton!.trigger('click')
    expect(wrapper.emitted('scope')?.[0]).toEqual(['failed'])

    const close = wrapper.find('[aria-label="关闭结果队列"]')
    await close.trigger('click')
    expect(wrapper.emitted('close')).toHaveLength(1)
  })

  it('搜索只过滤抽屉列表，不改写总数量', async () => {
    const wrapper = mountDrawer()
    await wrapper.find('input[type="search"]').setValue('超时')
    expect(wrapper.text()).toContain('CASE-2')
    expect(wrapper.text()).not.toContain('CASE-3')
    expect(wrapper.text()).toContain('48')
  })

  it('任务视图来源切换到任务队列语义，展示阶段与筛选摘要', () => {
    const triageRow = toExecutionQueueRow(
      triageItemToExecutionQueueRow({
        execution: row(2, 'FAIL', '合同金额'),
        triage: { stage: 'IN_PROGRESS', priority: 'P0', assignee: 'alice' },
      }),
    )
    const wrapper = mountDrawer({
      source: 'triage',
      rows: [triageRow],
      scope: 'all',
      currentId: 2,
      allTotal: 12,
      failedTotal: null,
      triageQuery: {
        ...DEFAULT_TRIAGE_QUEUE_QUERY,
        stage: 'IN_PROGRESS',
        priority: 'P0',
        assignee: 'alice',
      },
    })
    expect(wrapper.text()).toContain('任务队列')
    expect(wrapper.text()).toContain('当前任务队列')
    expect(wrapper.text()).toContain('处理中')
    expect(wrapper.text()).toContain('P0')
    expect(wrapper.text()).toContain('处理人 alice')
    expect(wrapper.text()).toContain('跳转后返回任务视图并保留筛选')
    expect(wrapper.text()).not.toContain('失败 · 异常 · 轮次超限')
  })
})
