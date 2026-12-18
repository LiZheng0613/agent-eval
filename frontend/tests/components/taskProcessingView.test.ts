import { beforeAll, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia } from 'pinia'
import { createMemoryHistory, createRouter } from 'vue-router'

const summary = {
  task_id: 1,
  total: 2,
  counts: {
    unassigned: 1,
    in_progress: 1,
    pending_verify: 0,
    done: 0,
    ignored: 0,
  },
  closed: 0,
  closure_rate: 0,
  overdue: 1,
  auto_assigned: 1,
  unassigned: 1,
}

const items = [
  {
    execution: {
      id: 11,
      task_id: 1,
      case_id: 101,
      case_code: 'CASE-101',
      case_name: '待分派用例',
      case_tags: ['demo'],
      owner: 'admin',
      source: 'BATCH',
      status: 'FAIL',
      attempt_no: 1,
      attempt_count: 1,
      error_kind: null,
      pass_flag: false,
      total_score: 42,
      case_version: 1,
      turns_used: 2,
      latency_ms: 1200,
      ttft_ms: 100,
      started_at: '2026-12-12T09:00:00',
      finished_at: '2026-12-12T09:01:00',
      self_check_status: null,
      manual_issue_type: null,
      manual_root_cause: null,
      marked_at: null,
    },
    triage: {
      id: 1,
      stage: 'UNASSIGNED',
      assignee: null,
      case_owner: 'admin',
      assign_source: 'NONE',
      auto_assigned: false,
      priority: 'P1',
      issue_type: null,
      root_cause: null,
      note: null,
      due_at: '2026-12-12T09:00:00',
      closed_at: null,
      version: 1,
      updated_at: '2026-12-12T09:00:00',
    },
  },
  {
    execution: {
      id: 12,
      task_id: 1,
      case_id: 102,
      case_code: 'CASE-102',
      case_name: '处理中用例',
      case_tags: ['demo'],
      owner: 'admin',
      source: 'BATCH',
      status: 'ERROR',
      attempt_no: 1,
      attempt_count: 1,
      error_kind: 'ENV',
      pass_flag: false,
      total_score: null,
      case_version: 1,
      turns_used: 1,
      latency_ms: 800,
      ttft_ms: 100,
      started_at: '2026-12-12T09:00:00',
      finished_at: '2026-12-12T09:01:00',
      self_check_status: null,
      manual_issue_type: 'ENVIRONMENT',
      manual_root_cause: null,
      marked_at: null,
    },
    triage: {
      id: 2,
      stage: 'IN_PROGRESS',
      assignee: 'admin',
      case_owner: 'admin',
      assign_source: 'OWNER',
      auto_assigned: true,
      priority: 'P0',
      issue_type: 'ENVIRONMENT',
      root_cause: null,
      note: null,
      due_at: '2026-12-12T17:00:00',
      closed_at: null,
      version: 1,
      updated_at: '2026-12-12T09:00:00',
    },
  },
]

const assignees = [
  {
    username: 'admin',
    display_name: '管理员',
    role_code: 'PROJECT_OWNER',
    role_name: '团队负责人',
    available: true,
    open: 1,
    in_progress: 1,
    pending_verify: 0,
    done: 0,
    ignored: 0,
    overdue: 0,
    total: 1,
  },
]

vi.mock('../../src/api', () => ({
  api: {
    tasks: {
      triageSummary: vi.fn(async () => summary),
      triageItems: vi.fn(async () => ({ items, total: 2, page: 1, page_size: 50 })),
      triageAssignees: vi.fn(async () => assignees),
      triageClusters: vi.fn(async () => []),
      triageEvents: vi.fn(async () => []),
      triageUpdate: vi.fn(async () => items[0]),
      triageBulk: vi.fn(async () => ({ updated: 1, skipped: 0, message: 'ok' })),
    },
  },
}))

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

describe('TaskProcessingView', () => {
  it('渲染处理进度、看板和处理抽屉入口', async () => {
    const TaskProcessingView = (await import('../../src/views/components/TaskProcessingView.vue')).default
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/:pathMatch(.*)*', component: { template: '<div />' } }],
    })
    await router.push('/p/demo/tasks/1')
    await router.isReady()
    const wrapper = mount(TaskProcessingView, {
      props: {
        task: {
          id: 1,
          code: 'TASK-1',
          name: '演示任务',
          status: 'COMPLETED',
          total_cases: 2,
          fail_count: 2,
          error_count: 0,
          max_turns_count: 0,
        } as never,
      },
      global: {
        plugins: [createPinia(), router],
        stubs: { teleport: true },
      },
    })
    await flushPromises()
    expect(wrapper.text()).toContain('任务视图')
    expect(wrapper.text()).toContain('CASE-101')
    expect(wrapper.text()).toContain('待分派')
    expect(wrapper.text()).toContain('管理员')

    await wrapper.find('article').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('处理记录')
  })

  it('R1-A32 / R1-A33：解析 triage_* 过滤条件并透传到 triage items 请求', async () => {
    const { api } = await import('../../src/api')
    const TaskProcessingView = (await import('../../src/views/components/TaskProcessingView.vue')).default
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/:pathMatch(.*)*', component: { template: '<div />' } }],
    })
    await router.push(
      '/p/demo/tasks/1?tab=processing&triage_view=board&triage_issue_type=UNKNOWN&triage_error_code=BUSINESS&triage_tag=支付&triage_keyword=超时',
    )
    await router.isReady()
    vi.mocked(api.tasks.triageItems).mockClear()
    const wrapper = mount(TaskProcessingView, {
      props: {
        task: {
          id: 1,
          code: 'TASK-1',
          name: '演示任务',
          status: 'COMPLETED',
          total_cases: 2,
          fail_count: 2,
          error_count: 0,
          max_turns_count: 0,
        } as never,
      },
      global: {
        plugins: [createPinia(), router],
        stubs: { teleport: true },
      },
    })
    await flushPromises()
    expect(api.tasks.triageItems).toHaveBeenCalled()
    const calls = vi.mocked(api.tasks.triageItems).mock.calls
    expect(calls[0][0]).toBe(1)
    expect(calls[0][1]).toMatchObject({
      issue_type: 'UNKNOWN',
      error_code: 'BUSINESS',
      tag: '支付',
      keyword: '超时',
    })
    wrapper.unmount()
  })

  it('R2-A49 / R2-D15：携带时间窗请求并显示跨多任务提示与样本任务切换', async () => {
    const { api } = await import('../../src/api')
    const TaskProcessingView = (await import('../../src/views/components/TaskProcessingView.vue')).default
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/p/:projectCode/tasks/:id', name: 'task-detail', component: { template: '<div />' } },
      ],
    })
    await router.push(
      '/p/demo/tasks/1?tab=processing&triage_view=board&triage_range=7d&cluster_tasks=5&cluster_failures=30&cluster_task_ids=1,2',
    )
    await router.isReady()
    vi.mocked(api.tasks.triageSummary).mockClear()
    vi.mocked(api.tasks.triageItems).mockClear()
    const wrapper = mount(TaskProcessingView, {
      props: {
        task: {
          id: 1,
          code: 'TASK-1',
          name: '演示任务',
          status: 'COMPLETED',
          total_cases: 2,
          fail_count: 2,
          error_count: 0,
          max_turns_count: 0,
        } as never,
      },
      global: {
        plugins: [createPinia(), router],
        stubs: { teleport: true },
      },
    })
    await flushPromises()
    expect(wrapper.text()).toContain('跨 5 个任务（共 30 条）')
    // R3-A21：横幅当前任务条数使用过滤后列表 total（看板 3 列 × mock 每列 total=2 = 6），
    // 不再使用未过滤的 summary.total（2）。
    expect(wrapper.text()).toContain('当前查看任务 #1（6 条）')
    expect(api.tasks.triageSummary).toHaveBeenCalledWith(1, { range: '7d' })
    expect(vi.mocked(api.tasks.triageItems).mock.calls[0][1]).toMatchObject({ range: '7d' })
    const switchButton = wrapper.findAll('button').find((item) => item.text().trim() === '任务 #2')
    expect(switchButton).toBeTruthy()
    await switchButton!.trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.params.id).toBe('2')
    wrapper.unmount()
  })

  it('R3-A16/A17/A21：恢复环境/未打标签筛选，横幅当前任务条数使用过滤后列表 total', async () => {
    const { api } = await import('../../src/api')
    const TaskProcessingView = (await import('../../src/views/components/TaskProcessingView.vue')).default
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/:pathMatch(.*)*', component: { template: '<div />' } }],
    })
    await router.push(
      '/p/demo/tasks/1?tab=processing&triage_view=table&triage_range=7d&triage_env_id=0&triage_tag_unset=1&triage_issue_type_unset=1&triage_issue_type=UNKNOWN&cluster_tasks=3&cluster_failures=9&cluster_task_ids=1,2,3',
    )
    await router.isReady()
    vi.mocked(api.tasks.triageSummary).mockClear()
    vi.mocked(api.tasks.triageSummary).mockResolvedValueOnce({ ...summary, total: 3 })
    vi.mocked(api.tasks.triageItems).mockClear()
    vi.mocked(api.tasks.triageItems).mockResolvedValueOnce({ items: [items[0]], total: 1, page: 1, page_size: 50 })
    const wrapper = mount(TaskProcessingView, {
      props: {
        task: {
          id: 1,
          code: 'TASK-1',
          name: '演示任务',
          status: 'COMPLETED',
          total_cases: 2,
          fail_count: 2,
          error_count: 0,
          max_turns_count: 0,
        } as never,
      },
      global: {
        plugins: [createPinia(), router],
        stubs: { teleport: true },
      },
    })
    await flushPromises()
    const call = vi.mocked(api.tasks.triageItems).mock.calls[0]
    expect(call[1]).toMatchObject({
      environment_id: 0,
      tag_unset: true,
      issue_type_unset: true,
      issue_type: 'UNKNOWN',
      range: '7d',
    })
    expect(vi.mocked(api.tasks.triageSummary).mock.calls[0][1]).toMatchObject({
      environment_id: 0,
      range: '7d',
    })
    expect(wrapper.text()).toContain('当前查看任务 #1（1 条）')
    expect(wrapper.text()).not.toContain('当前查看任务 #1（3 条）')

    // 清除标签筛选芯片后，跨任务聚类横幅必须一并清除，避免展示陈旧聚类上下文
    const clearTagBtn = wrapper.find('button[aria-label*="清除标签筛选"]')
    expect(clearTagBtn.exists()).toBe(true)
    await clearTagBtn.trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.query.cluster_tasks).toBeUndefined()
    expect(wrapper.text()).not.toContain('跨 3 个任务')
    wrapper.unmount()
  })
})
