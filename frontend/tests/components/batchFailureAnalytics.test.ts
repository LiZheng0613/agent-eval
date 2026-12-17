import { describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { createMemoryHistory, createRouter } from 'vue-router'

const analytics = {
  generated_at: '2026-12-12T15:00:00',
  range: '30d',
  environment_id: null,
  issue_types: [],
  summary: {
    failures: 75,
    cases: 75,
    tasks: 5,
    failure_rate: 40.3,
    pending: 72,
    unassigned: 26,
    recurring: 0,
    mttr_hours: 41.5,
    deltas: {
      failures: 8.2,
      cases: 5.1,
      tasks: -2,
      failure_rate: 1.3,
      pending: 4.2,
      recurring: 0,
    },
  },
  new_vs_recurring: { new: 75, recurring: 0 },
  trend: [
    {
      label: '12-10',
      bucket: '2026-12-10T00:00:00',
      failures: 48,
      executions: 50,
      failure_rate: 96,
      by_issue: { SYSTEM: 6, UNKNOWN: 42 },
    },
  ],
  composition: [
    { issue_type: 'SYSTEM', count: 6, ratio: 0.08 },
    { issue_type: 'UNKNOWN', count: 69, ratio: 0.92 },
  ],
  clusters: [
    {
      id: 'SYSTEM|支付|HTTP504',
      issue_type: 'SYSTEM',
      tag: '支付',
      title: '系统问题 · 支付',
      signature: 'HTTP 504',
      error_code: 'HTTP 504',
      failures: 6,
      cases: 6,
      tasks: 1,
      open: 6,
      unassigned: 2,
      owners: ['王强'],
      trend: [1, 2, 3],
      trend_pct: 100,
      first_seen: '2026-12-10T09:00:00',
      last_seen: '2026-12-12T14:00:00',
      samples: [
        {
          execution_id: 1,
          case_id: 11,
          case_code: 'CASE-11',
          case_name: '支付用例',
          task_id: 101,
          task_code: 'TASK-101',
          task_name: '支付回归',
          owner: '王强',
          failures: 2,
          last_failed_at: '2026-12-12T14:00:00',
          stage: 'UNASSIGNED',
        },
      ],
    },
  ],
  tasks: [
    {
      id: 101,
      code: 'TASK-101',
      name: '支付回归',
      status: 'FAILED',
      environment_id: 1,
      environment_name: 'QA-Finance-02',
      failures: 6,
      executions: 50,
      failure_rate: 12,
      top_issue_type: 'SYSTEM',
      owner: '王强',
      last_failed_at: '2026-12-12T14:00:00',
    },
  ],
  owners: [
    {
      username: '王强',
      display_name: '王强',
      open: 6,
      pending_verify: 0,
      done: 2,
      overdue: 1,
      total: 8,
    },
  ],
  environments: [{ id: 1, name: 'QA-Finance-02' }],
}

vi.mock('../../src/api', () => ({
  api: {
    stats: {
      batchFailures: vi.fn(async () => analytics),
    },
  },
}))

describe('BatchFailureAnalytics', () => {
  it('渲染失败聚合指标、聚类与任务排行', async () => {
    const BatchFailureAnalytics = (
      await import('../../src/views/components/BatchFailureAnalytics.vue')
    ).default
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/:pathMatch(.*)*', component: { template: '<div />' } }],
    })
    await router.push('/p/demo/dashboard')
    await router.isReady()
    const wrapper = mount(BatchFailureAnalytics, {
      global: {
        plugins: [createPinia(), router],
        stubs: { teleport: true },
      },
    })
    await flushPromises()
    expect(wrapper.text()).toContain('失败趋势')
    expect(wrapper.text()).toContain('75')
    expect(wrapper.text()).toContain('系统问题 · 支付')
    expect(wrapper.text()).toContain('支付回归')
    expect(wrapper.text()).toContain('王强')

    await wrapper.find('tbody tr').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('受影响用例')
    expect(wrapper.text()).toContain('CASE-11')
  })

  it('R1-A32：去任务视图统一走 buildTriageProcessingQuery 并携带 triage_* 过滤条件', async () => {
    const BatchFailureAnalytics = (
      await import('../../src/views/components/BatchFailureAnalytics.vue')
    ).default
    const { useAuthStore } = await import('../../src/stores/auth')
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/p/:projectCode/dashboard', name: 'dashboard', component: { template: '<div />' } },
        { path: '/p/:projectCode/tasks/:id', name: 'task-detail', component: { template: '<div />' } },
      ],
    })
    await router.push('/p/demo/dashboard')
    await router.isReady()
    const pinia = createPinia()
    setActivePinia(pinia)
    useAuthStore().applyProfile({
      id: 1,
      username: 'admin',
      display_name: '管理员',
      roles: ['SYSTEM_ADMIN'],
      permissions: [],
      must_change_password: false,
    })
    const wrapper = mount(BatchFailureAnalytics, {
      global: {
        plugins: [pinia, router],
        stubs: { teleport: true },
      },
    })
    await flushPromises()
    await wrapper.find('tbody tr').trigger('click')
    await flushPromises()
    const button = wrapper.findAll('button').find((item) => item.text().includes('去任务视图'))
    expect(button).toBeTruthy()
    await button!.trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.name).toBe('task-detail')
    expect(router.currentRoute.value.params.id).toBe('101')
    expect(router.currentRoute.value.query).toMatchObject({
      tab: 'processing',
      triage_view: 'board',
      triage_issue_type: 'SYSTEM',
      triage_error_code: 'HTTP 504',
      triage_tag: '支付',
    })
    expect(router.currentRoute.value.query.triage_keyword).toBeUndefined()
    expect('issue_type' in router.currentRoute.value.query).toBe(false)
    expect('keyword' in router.currentRoute.value.query).toBe(false)
  })

  it('R2-A49 / R2-D15：聚类跨多任务显式提示、携带时间窗并支持切换样本任务', async () => {
    const BatchFailureAnalytics = (
      await import('../../src/views/components/BatchFailureAnalytics.vue')
    ).default
    const { api } = await import('../../src/api')
    vi.mocked(api.stats.batchFailures).mockResolvedValueOnce({
      ...analytics,
      clusters: [
        {
          ...analytics.clusters[0],
          tasks: 5,
          failures: 30,
          samples: [
            { ...analytics.clusters[0].samples[0], task_id: 101, task_name: '支付回归' },
            {
              ...analytics.clusters[0].samples[0],
              execution_id: 2,
              case_id: 12,
              case_code: 'CASE-12',
              task_id: 202,
              task_name: '账单回归',
            },
          ],
        },
      ],
    } as never)
    const { useAuthStore } = await import('../../src/stores/auth')
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/p/:projectCode/dashboard', name: 'dashboard', component: { template: '<div />' } },
        { path: '/p/:projectCode/tasks/:id', name: 'task-detail', component: { template: '<div />' } },
      ],
    })
    await router.push('/p/demo/dashboard')
    await router.isReady()
    const pinia = createPinia()
    setActivePinia(pinia)
    useAuthStore().applyProfile({
      id: 1,
      username: 'admin',
      display_name: '管理员',
      roles: ['SYSTEM_ADMIN'],
      permissions: [],
      must_change_password: false,
    })
    const wrapper = mount(BatchFailureAnalytics, {
      global: {
        plugins: [pinia, router],
        stubs: { teleport: true },
      },
    })
    await flushPromises()
    await wrapper.find('tbody tr').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('跨 5 个任务（共 30 条失败）')
    const task202 = wrapper.findAll('button').find((item) => item.text().includes('#202'))
    expect(task202).toBeTruthy()
    await task202!.trigger('click')
    const go = wrapper.findAll('button').find((item) => item.text().includes('去任务视图'))
    await go!.trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.params.id).toBe('202')
    expect(router.currentRoute.value.query).toMatchObject({
      triage_range: '24h',
      cluster_tasks: '5',
      cluster_failures: '30',
      cluster_task_ids: '101,202',
    })
  })

  it('R3-A16/A17：未打标签/待定位聚类下钻携带 tag_unset、issue_type_unset 与环境筛选', async () => {
    const BatchFailureAnalytics = (
      await import('../../src/views/components/BatchFailureAnalytics.vue')
    ).default
    const { api } = await import('../../src/api')
    vi.mocked(api.stats.batchFailures).mockResolvedValue({
      ...analytics,
      environments: [
        { id: 0, name: '未绑定环境' },
        { id: 1, name: 'QA-Finance-02' },
      ],
      clusters: [
        {
          ...analytics.clusters[0],
          id: 'UNKNOWN||ENV',
          issue_type: 'UNKNOWN',
          tag: null,
          title: '待定位 · 未打标签',
          error_code: 'ENV',
        },
      ],
    } as never)
    const { useAuthStore } = await import('../../src/stores/auth')
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/p/:projectCode/dashboard', name: 'dashboard', component: { template: '<div />' } },
        { path: '/p/:projectCode/tasks/:id', name: 'task-detail', component: { template: '<div />' } },
      ],
    })
    await router.push('/p/demo/dashboard')
    await router.isReady()
    const pinia = createPinia()
    setActivePinia(pinia)
    useAuthStore().applyProfile({
      id: 1,
      username: 'admin',
      display_name: '管理员',
      roles: ['SYSTEM_ADMIN'],
      permissions: [],
      must_change_password: false,
    })
    const wrapper = mount(BatchFailureAnalytics, {
      global: {
        plugins: [pinia, router],
        stubs: { teleport: true },
      },
    })
    await flushPromises()
    const envSelect = wrapper.find('select[aria-label="按执行环境筛选"]')
    await envSelect.setValue(0)
    await flushPromises()
    await wrapper.find('tbody tr').trigger('click')
    await flushPromises()
    const button = wrapper.findAll('button').find((item) => item.text().includes('去任务视图'))
    expect(button).toBeTruthy()
    await button!.trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.query).toMatchObject({
      tab: 'processing',
      triage_tag_unset: '1',
      triage_issue_type_unset: '1',
      triage_env_id: '0',
      triage_error_code: 'ENV',
    })
    expect(router.currentRoute.value.query.triage_tag).toBeUndefined()
  })
})
