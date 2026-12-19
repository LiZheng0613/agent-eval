import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, shallowMount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { defineComponent, h, nextTick } from 'vue'
import { createMemoryHistory, createRouter, RouterView } from 'vue-router'

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason?: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

const mocks = vi.hoisted(() => {
  const clientState = { token: 'jwt-token-a' as string | null }
  const createApi = () => ({
    login: vi.fn(),
    me: vi.fn(),
    logout: vi.fn(async () => ({ ok: true })),
    approvals: {
      detail: vi.fn(),
      approve: vi.fn(async () => ({})),
      reject: vi.fn(async () => ({})),
      requestChanges: vi.fn(async () => ({})),
      withdraw: vi.fn(async () => ({})),
      resubmit: vi.fn(async () => ({})),
      evidenceTrace: vi.fn(),
      pendingMap: vi.fn(async () => ({ items: {} })),
    },
    tasks: {
      runs: vi.fn(),
      get: vi.fn(),
      metrics: vi.fn(),
      executions: vi.fn(),
      retryCandidates: vi.fn(),
      start: vi.fn(async () => ({ ok: true })),
      abort: vi.fn(async () => ({ ok: true })),
      stopPlan: vi.fn(),
      updateSchedule: vi.fn(),
      retryFailed: vi.fn(),
      continueRounds: vi.fn(),
      resume: vi.fn(),
      retryCase: vi.fn(),
      retryCases: vi.fn(),
      runNow: vi.fn(),
      refreshTelemetry: vi.fn(),
      exportResults: vi.fn(),
      create: vi.fn(),
      triageSummary: vi.fn(),
      triageItems: vi.fn(),
      triageAssignees: vi.fn(),
      triageClusters: vi.fn(),
      triageEvents: vi.fn(),
      triageUpdate: vi.fn(),
      triageBulk: vi.fn(),
    },
    cases: {
      list: vi.fn(),
      trash: vi.fn(),
      get: vi.fn(),
      update: vi.fn(),
      create: vi.fn(),
      remove: vi.fn(),
      restore: vi.fn(),
      restoreBatch: vi.fn(),
      batchDelete: vi.fn(),
      importFile: vi.fn(),
      export: vi.fn(),
    },
    caseFlow: {
      upstreamUpdates: vi.fn(),
      upstreamDiff: vi.fn(),
      ignoreUpstream: vi.fn(),
      submitPromotions: vi.fn(),
      submitTransfer: vi.fn(),
    },
    executions: {
      get: vi.fn(),
      refreshTelemetry: vi.fn(),
    },
    environments: { list: vi.fn(async () => ({ items: [] })) },
    prompts: { list: vi.fn(async () => ({ items: [] })) },
    models: { list: vi.fn(async () => ({ items: [] })) },
  })
  const api = createApi()
  return {
    clientState,
    openWebSocket: vi.fn(),
    api,
    onboardingApi: {
      register: vi.fn(),
      directory: vi.fn(),
      roles: vi.fn(),
      joinRequests: {
        mine: vi.fn(),
        create: vi.fn(),
        cancel: vi.fn(),
      },
      domainRegistrations: {
        list: vi.fn(),
        create: vi.fn(),
        cancel: vi.fn(),
      },
      invites: { redeem: vi.fn() },
      assets: { impact: vi.fn(), syncUpstream: vi.fn() },
      prompts: { domainCandidates: vi.fn(async () => ({ items: [] })), adoptCandidate: vi.fn() },
      tokens: { scopes: vi.fn(), create: vi.fn() },
    },
    caseWorkbenchApi: {
      fields: vi.fn(),
      views: vi.fn(),
      defaultView: vi.fn(),
      facets: vi.fn(),
      batchFields: vi.fn(),
    },
  }
})

vi.mock('../../src/api/client', () => {
  class ApiError extends Error {
    status: number
    code: string
    detail: unknown
    constructor(status = 0, code = '', message = '', detail: unknown = null) {
      super(message)
      this.status = status
      this.code = code
      this.detail = detail
    }
  }
  const noop = vi.fn(async () => ({}))
  return {
    AUTH_EXPIRED_MESSAGE: '登录已过期，请重新登录',
    ApiError,
    getToken: () => mocks.clientState.token,
    setToken: (token: string | null) => {
      mocks.clientState.token = token
    },
    openWebSocket: mocks.openWebSocket,
    notifyAuthExpired: vi.fn(),
    notifyTokenRotated: vi.fn(),
    setActiveProjectId: vi.fn(),
    currentProjectId: () => null,
    request: noop,
    http: {
      get: noop,
      post: noop,
      put: noop,
      patch: noop,
      delete: noop,
      upload: noop,
    },
    platformHttp: {
      get: noop,
      post: noop,
      put: noop,
      patch: noop,
      delete: noop,
    },
  }
})

vi.mock('../../src/api', () => ({ api: mocks.api }))
vi.mock('../../src/api/onboarding', () => ({ onboardingApi: mocks.onboardingApi }))
vi.mock('../../src/api/caseWorkbench', () => ({ caseWorkbenchApi: mocks.caseWorkbenchApi }))

import ApprovalDetailDrawer from '../../src/views/components/ApprovalDetailDrawer.vue'
import TaskDetailView from '../../src/views/TaskDetailView.vue'
import CaseWorkbenchView from '../../src/views/cases/CaseWorkbenchView.vue'
import TaskProcessingView from '../../src/views/components/TaskProcessingView.vue'
import TraceView from '../../src/views/TraceView.vue'
import OnboardingView from '../../src/views/OnboardingView.vue'
import { useAuthStore } from '../../src/stores/auth'
import { useWorkspaceStore } from '../../src/stores/workspace'
import { useBreadcrumbStore } from '../../src/stores/breadcrumb'
import {
  disconnect,
  lastDelivery,
  resetLastDelivery,
  useNotificationStream,
} from '../../src/composables/useNotificationStream'

const mounted: Array<{ unmount: () => void }> = []

function track<T extends { unmount: () => void }>(wrapper: T): T {
  mounted.push(wrapper)
  return wrapper
}

function ensureMatchMedia(): void {
  if (typeof window.matchMedia !== 'function') {
    Object.defineProperty(window, 'matchMedia', {
      writable: true,
      value: (query: string) => ({
        matches: false,
        media: query,
        onchange: null,
        addListener: () => {},
        removeListener: () => {},
        addEventListener: () => {},
        removeEventListener: () => {},
        dispatchEvent: () => false,
      }),
    })
  }
}

function fakeSocket() {
  const listeners: Record<string, (event: any) => void> = {}
  return {
    readyState: 1,
    listeners,
    addEventListener: vi.fn((type: string, callback: (event: any) => void) => {
      listeners[type] = callback
    }),
    close: vi.fn(),
    send: vi.fn(),
    onopen: null as ((event?: any) => void) | null,
    onmessage: null as ((event?: any) => void) | null,
    onclose: null as ((event?: any) => void) | null,
    onerror: null as ((event?: any) => void) | null,
  }
}

function approvalDetail(id: number, title: string) {
  return {
    id,
    kind: 'CASE_PROMOTION',
    category: 'CASE',
    status: 'PENDING',
    title,
    target_scope: 'PROJECT',
    project_id: 1,
    target_project_id: 2,
    target_domain_id: null,
    resource_type: 'test_case',
    resource_id: id * 10,
    result_resource_id: id * 10,
    requested_by_id: 1,
    requested_by_name: 'alice',
    reviewer_name: null,
    request_note: null,
    summary: null,
    submit_note: null,
    review_comment: null,
    last_error: null,
    reviewed_at: null,
    expires_at: null,
    created_at: '2026-12-18T10:00:00',
    updated_at: '2026-12-18T10:00:00',
    actions: ['approve', 'reject'],
    detail_json: { direction: 'DEV_TO_QA', action_type: 'UPDATE' },
    gate_report: { passed: true, summary: '', direction: 'DEV_TO_QA', gates: [] },
    diff: [],
    semantic_diff: null,
    has_diff: false,
    target_case_tier: 'QA_BASELINE',
    target_snapshot_redacted: false,
    can_preserve_golden: true,
    source_snapshot: {},
    timeline: [],
  }
}

function triageItem(id = 11, overrides: Record<string, unknown> = {}) {
  return {
    execution: {
      id,
      task_id: 1,
      case_id: 101,
      case_code: `CASE-${id}`,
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
      started_at: '2026-12-18T09:00:00',
      finished_at: '2026-12-18T09:01:00',
      self_check_status: null,
      manual_issue_type: null,
      manual_root_cause: null,
      marked_at: null,
    },
    triage: {
      id,
      stage: 'UNASSIGNED',
      assignee: null,
      case_owner: 'admin',
      assign_source: 'NONE',
      auto_assigned: false,
      priority: 'P1',
      issue_type: null,
      root_cause: null,
      note: null,
      due_at: '2026-12-18T09:00:00',
      closed_at: null,
      version: 1,
      updated_at: '2026-12-18T09:00:00',
    },
    ...overrides,
  }
}

const summaryFixture = {
  task_id: 1,
  total: 1,
  counts: {
    unassigned: 1,
    in_progress: 0,
    pending_verify: 0,
    done: 0,
    ignored: 0,
  },
  closed: 0,
  closure_rate: 0,
  overdue: 0,
  auto_assigned: 0,
  unassigned: 1,
}

const assigneesFixture = [
  {
    username: 'admin',
    display_name: '管理员',
    role_code: 'PROJECT_OWNER',
    role_name: '团队负责人',
    available: true,
    open: 1,
    in_progress: 0,
    pending_verify: 0,
    done: 0,
    ignored: 0,
    overdue: 0,
    total: 1,
  },
]

const taskFixture = {
  id: 1,
  code: 'TASK-1',
  name: '演示任务',
  status: 'COMPLETED',
  total_cases: 1,
  finished_cases: 1,
  fail_count: 1,
  error_count: 0,
  max_turns_count: 0,
  concurrency: 1,
  schedule_type: 'IMMEDIATE',
  schedule_source_id: null,
  repeat_rounds: 1,
  round_index: 1,
}

function mountProcessingAt(url: string) {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/:pathMatch(.*)*', component: { template: '<div />' } },
      { path: '/p/:projectCode/tasks/:id', name: 'task-detail', component: { template: '<div />' } },
      { path: '/p/:projectCode/traces/:id', name: 'trace', component: { template: '<div />' } },
    ],
  })
  return router.push(url).then(async () => {
    await router.isReady()
    const pinia = createPinia()
    setActivePinia(pinia)
    const workspace = useWorkspaceStore()
    workspace.currentProject = {
      id: 7,
      code: 'demo',
      name: 'Demo',
      stage: 'QA',
      permissions: ['task:triage', 'execution:read'],
    } as never
    const auth = useAuthStore()
    auth.username = 'admin'
    auth.user = {
      id: 1,
      username: 'admin',
      display_name: '管理员',
      roles: ['PLATFORM_MEMBER'],
      permissions: [],
      must_change_password: false,
    } as never
    auth.loaded = true
    const wrapper = track(
      mount(TaskProcessingView, {
        props: { task: taskFixture as never },
        global: { plugins: [pinia, router], stubs: { teleport: true } },
      }),
    )
    await flushPromises()
    await flushPromises()
    return { router, pinia, wrapper }
  })
}

beforeEach(() => {
  ensureMatchMedia()
  localStorage.clear()
  sessionStorage.clear()
  document.body.innerHTML = ''
  document.body.style.overflow = ''
  mocks.clientState.token = 'jwt-token-a'
  mocks.openWebSocket.mockReset()
  mocks.openWebSocket.mockImplementation(async () => fakeSocket() as never)
  for (const group of Object.values(mocks.api)) {
    if (group && typeof group === 'object') {
      for (const fn of Object.values(group)) {
        if (typeof fn === 'function' && 'mockReset' in fn) {
          ;(fn as ReturnType<typeof vi.fn>).mockReset()
        }
      }
    }
  }
  for (const fn of Object.values(mocks.onboardingApi)) {
    if (typeof fn === 'function' && 'mockReset' in fn) {
      ;(fn as ReturnType<typeof vi.fn>).mockReset()
    } else if (fn && typeof fn === 'object') {
      for (const child of Object.values(fn)) {
        if (typeof child === 'function' && 'mockReset' in child) {
          ;(child as ReturnType<typeof vi.fn>).mockReset()
        }
      }
    }
  }
  for (const fn of Object.values(mocks.caseWorkbenchApi)) {
    ;(fn as ReturnType<typeof vi.fn>).mockReset()
  }
  mocks.api.approvals.pendingMap.mockResolvedValue({ items: {} })
  mocks.api.logout.mockResolvedValue({ ok: true })
  mocks.api.environments.list.mockResolvedValue({ items: [] })
  mocks.api.prompts.list.mockResolvedValue({ items: [] })
  mocks.api.models.list.mockResolvedValue({ items: [] })
  mocks.api.caseFlow.upstreamUpdates.mockResolvedValue({ items: [] })
  mocks.api.executions.get.mockReset()
  mocks.api.executions.refreshTelemetry.mockReset()
  disconnect()
  resetLastDelivery()
})

afterEach(() => {
  mounted.splice(0).reverse().forEach((wrapper) => wrapper.unmount())
  document.body.innerHTML = ''
  document.body.style.overflow = ''
  disconnect()
  resetLastDelivery()
})

describe('终极审查域 E（E-01..E-08）回归', () => {
  it('E-01 审批详情抽屉丢弃切换前的滞后响应，且只对当前审批单执行操作', async () => {
    const first = deferred<ReturnType<typeof approvalDetail>>()
    const second = deferred<ReturnType<typeof approvalDetail>>()
    mocks.api.approvals.detail
      .mockImplementationOnce(() => first.promise)
      .mockImplementationOnce(() => second.promise)
      .mockResolvedValue(approvalDetail(2, '审批B') as never)
    mocks.api.approvals.approve.mockResolvedValue(approvalDetail(2, '审批B') as never)

    const wrapper = mount(ApprovalDetailDrawer, {
      props: { approvalId: 1, open: true },
      global: { plugins: [createPinia()] },
    })
    await flushPromises()
    await wrapper.setProps({ approvalId: 2 })
    second.resolve(approvalDetail(2, '审批B') as never)
    await flushPromises()
    first.resolve(approvalDetail(1, '审批A') as never)
    await flushPromises()

    expect(wrapper.text()).toContain('审批B')
    expect(wrapper.text()).not.toContain('审批A')

    const approveButton = wrapper.findAll('button').find((button) => button.text() === '通过')
    expect(approveButton).toBeTruthy()
    await approveButton!.trigger('click')
    await nextTick()
    const confirmButton = wrapper
      .findAll('button')
      .find((button) => button.text().includes('二次确认：通过并执行'))
    expect(confirmButton).toBeTruthy()
    await confirmButton!.trigger('click')
    await flushPromises()

    expect(mocks.api.approvals.approve).toHaveBeenCalledTimes(1)
    expect(mocks.api.approvals.approve.mock.calls[0][0]).toBe(2)
  })

  it('E-02 切换任务 ID 后旧 runs 响应被作废，不会切到旧任务详情或建立错误 WS', async () => {
    const runsDeferred = deferred<{ items: unknown[]; total: number; summary: null }>()
    const planA = {
      ...taskFixture,
      id: 1,
      code: 'PLAN-A',
      status: 'RUNNING',
      schedule_type: 'DAILY',
      schedule_active: true,
    }
    const taskB = {
      ...taskFixture,
      id: 2,
      code: 'TASK-B',
      name: '任务B',
      status: 'COMPLETED',
    }
    const runA = {
      ...taskFixture,
      id: 801,
      code: 'PLAN-A-RUN-1',
      status: 'RUNNING',
    }
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/:pathMatch(.*)*', component: { template: '<div />' } },
        { path: '/p/:projectCode/tasks/:id', name: 'task-detail', component: { template: '<div />' } },
      ],
    })
    await router.push('/p/demo/tasks/1')
    await router.isReady()

    mocks.api.tasks.get.mockImplementation(async (id: number) => {
      if (id === 1) return planA as never
      if (id === 2) return taskB as never
      if (id === 801) return runA as never
      return taskB as never
    })
    mocks.api.tasks.runs.mockImplementation((id: number) =>
      id === 1
        ? runsDeferred.promise
        : Promise.resolve({ items: [], total: 0, summary: null }),
    )
    mocks.api.tasks.metrics.mockResolvedValue({
      total_cases: 1,
      finished_cases: 1,
      pass_count: 0,
      fail_count: 1,
      error_count: 0,
      pass_rate: 0,
    } as never)
    mocks.api.tasks.executions.mockResolvedValue({
      items: [],
      total: 0,
      page: 1,
      page_size: 30,
    } as never)
    mocks.api.tasks.retryCandidates.mockResolvedValue(null as never)

    const pinia = createPinia()
    setActivePinia(pinia)
    const wrapper = track(
      shallowMount(TaskDetailView, {
        global: { plugins: [pinia, router], stubs: { teleport: true } },
      }),
    )
    await flushPromises()
    expect(mocks.api.tasks.runs).toHaveBeenCalledWith(1, { page: 1, page_size: 10 })

    await router.push('/p/demo/tasks/2')
    await flushPromises()
    await flushPromises()
    expect(mocks.api.tasks.metrics).toHaveBeenCalledWith(2)

    runsDeferred.resolve({ items: [runA], total: 1, summary: null })
    await flushPromises()
    await flushPromises()

    expect(mocks.api.tasks.get).not.toHaveBeenCalledWith(801, expect.anything())
    expect(mocks.api.tasks.metrics).not.toHaveBeenCalledWith(801)
    expect(mocks.openWebSocket).not.toHaveBeenCalledWith('/ws/tasks/801')
    expect(wrapper.exists()).toBe(true)
  })

  it('E-03 用例列表与回收站页码越界时按 total 一次 clamp，不逐页递归请求', async () => {
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/:pathMatch(.*)*', component: { template: '<div />' } }],
    })
    await router.push('/cases')
    await router.isReady()
    const pinia = createPinia()
    setActivePinia(pinia)
    const auth = useAuthStore()
    auth.user = {
      id: 2,
      username: 'viewer',
      display_name: '只读用户',
      roles: ['PLATFORM_MEMBER'],
      permissions: [],
      must_change_password: false,
    } as never
    auth.loaded = true
    const workspace = useWorkspaceStore()
    workspace.currentProject = {
      id: 7,
      code: 'demo',
      name: 'Demo',
      stage: 'QA',
      domain_id: 1,
      permissions: ['case:delete'],
      can_manage_domain: false,
    } as never
    workspace.loaded = true

    mocks.caseWorkbenchApi.fields.mockResolvedValue([])
    mocks.caseWorkbenchApi.views.mockResolvedValue([])
    mocks.caseWorkbenchApi.defaultView.mockResolvedValue({ view_id: null })
    mocks.caseWorkbenchApi.facets.mockResolvedValue({
      facet_field: 'owner',
      items: [],
      tags: [],
      total: 0,
    })
    const listPages: number[] = []
    const trashPages: number[] = []
    mocks.api.cases.list.mockImplementation(async (query: { page?: number; page_size?: number }) => {
      const page = Number(query?.page || 1)
      listPages.push(page)
      if (page === 1 && listPages.length === 1) {
        return { items: [], total: 400, page: 1, page_size: query?.page_size ?? 20 }
      }
      if (page === 20) {
        return { items: [], total: 0, page: 20, page_size: query?.page_size ?? 20 }
      }
      return { items: [], total: 0, page, page_size: query?.page_size ?? 20 }
    })
    mocks.api.cases.trash.mockImplementation(async (query: { page?: number; page_size?: number }) => {
      const page = Number(query?.page || 1)
      trashPages.push(page)
      if (page === 1 && trashPages.length === 1) {
        return { items: [], total: 400, page: 1, page_size: query?.page_size ?? 20 }
      }
      if (page === 20) {
        return { items: [], total: 0, page: 20, page_size: query?.page_size ?? 20 }
      }
      return { items: [], total: 0, page, page_size: query?.page_size ?? 20 }
    })

    const wrapper = track(
      mount(CaseWorkbenchView, {
        attachTo: document.body,
        global: { plugins: [pinia, router], stubs: { teleport: true } },
      }),
    )
    await flushPromises()
    await flushPromises()
    expect(listPages).toEqual([1])

    const listJump = wrapper.find('input[aria-label="跳转页码"]')
    expect(listJump.exists()).toBe(true)
    await listJump.setValue('20')
    await listJump.trigger('blur')
    await flushPromises()
    await flushPromises()
    await flushPromises()
    expect(listPages).toEqual([1, 20, 1])

    const trashButton = wrapper.findAll('button').find((button) => button.text().includes('回收站'))
    expect(trashButton).toBeTruthy()
    await trashButton!.trigger('click')
    await flushPromises()
    await flushPromises()
    expect(trashPages).toEqual([1])

    const jumpInputs = wrapper.findAll('input[aria-label="跳转页码"]')
    expect(jumpInputs.length).toBeGreaterThanOrEqual(1)
    const trashJump = jumpInputs[jumpInputs.length - 1]
    await trashJump.setValue('20')
    await trashJump.trigger('blur')
    await flushPromises()
    await flushPromises()
    await flushPromises()
    expect(trashPages).toEqual([1, 20, 1])
  })

  it('E-04 分诊写操作冻结并回传摘要返回的显式时间窗', async () => {
    mocks.api.tasks.triageSummary.mockResolvedValue({
      ...summaryFixture,
      window_since: '2026-12-18T00:00:00',
      window_until: '2026-12-19T00:00:00',
    })
    mocks.api.tasks.triageItems.mockResolvedValue({
      items: [triageItem(11)],
      total: 1,
      page: 1,
      page_size: 50,
    })
    mocks.api.tasks.triageAssignees.mockResolvedValue(assigneesFixture)
    mocks.api.tasks.triageClusters.mockResolvedValue([])
    mocks.api.tasks.triageEvents.mockResolvedValue([])
    mocks.api.tasks.triageUpdate.mockImplementation(
      async (_taskId: number, _executionId: number, payload: Record<string, unknown>) => {
        const item = triageItem(11)
        return {
          ...item,
          triage: {
            ...item.triage,
            stage: (payload.stage as string) || item.triage.stage,
            version: 2,
          },
        }
      },
    )

    const { wrapper } = await mountProcessingAt(
      '/p/demo/tasks/1?tab=processing&triage_view=board&triage_range=24h&triage_env_id=0',
    )
    const article = wrapper.find('article')
    expect(article.exists()).toBe(true)
    await article.trigger('click')
    await flushPromises()
    const claimButton = wrapper.findAll('button').find((button) => button.text() === '认领并开始')
    expect(claimButton).toBeTruthy()
    await claimButton!.trigger('click')
    await flushPromises()

    expect(mocks.api.tasks.triageUpdate).toHaveBeenCalled()
    const [taskId, executionId, payload] = mocks.api.tasks.triageUpdate.mock.calls.at(-1)!
    expect(taskId).toBe(1)
    expect(executionId).toBe(11)
    expect(payload).toMatchObject({
      range: '24h',
      environment_id: 0,
      since: '2026-12-18T00:00:00',
      until: '2026-12-19T00:00:00',
      stage: 'IN_PROGRESS',
      version: 1,
    })
  })

  it('E-05 审批抽屉 body 滚动锁随 open 开关同步并恢复原值', async () => {
    document.body.style.overflow = 'auto'
    mocks.api.approvals.detail.mockResolvedValue(approvalDetail(1, '审批A') as never)
    const wrapper = track(
      mount(ApprovalDetailDrawer, {
        props: { approvalId: 1, open: false },
        global: { plugins: [createPinia()] },
      }),
    )
    await flushPromises()
    expect(document.body.style.overflow).toBe('auto')

    await wrapper.setProps({ open: true })
    await flushPromises()
    expect(document.body.style.overflow).toBe('hidden')

    await wrapper.setProps({ open: false })
    await flushPromises()
    expect(document.body.style.overflow).toBe('auto')

    await wrapper.setProps({ open: true })
    await flushPromises()
    expect(document.body.style.overflow).toBe('hidden')

    wrapper.unmount()
    expect(document.body.style.overflow).toBe('auto')
  })

  it('E-06 TraceView 原地移除 cluster_* query 时清除快照聚类并避免返回链接泄漏', async () => {
    sessionStorage.clear()
    const detail = {
      id: 11,
      task_id: 1,
      case_id: 101,
      case_code: 'CASE-101',
      case_name: '待分派用例',
      status: 'COMPLETED',
      source: 'BATCH',
      started_at: '2026-12-18T09:00:00',
      finished_at: '2026-12-18T09:01:00',
      latency_ms: 1200,
      environment_name: null,
      max_turns: null,
      simulator_template_version: null,
      judge_template_version: null,
      rule_result: null,
      judge_result: null,
      error_message: null,
      case_snapshot: {},
      trace_uid: 'trace-11',
      trace_expired: false,
      turns: [],
      judges: [],
      raw_request_response: [],
      telemetry_status: 'NONE',
      telemetry: null,
    }
    mocks.api.executions.get.mockResolvedValue(detail)
    mocks.api.tasks.get.mockResolvedValue(taskFixture as never)
    mocks.api.tasks.triageSummary.mockResolvedValue(summaryFixture)
    mocks.api.tasks.triageItems.mockResolvedValue({
      items: [triageItem(11)],
      total: 1,
      page: 1,
      page_size: 50,
    })
    mocks.api.tasks.triageAssignees.mockResolvedValue(assigneesFixture)
    mocks.api.tasks.triageClusters.mockResolvedValue([])
    mocks.api.tasks.triageEvents.mockResolvedValue([])

    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/:pathMatch(.*)*', component: { template: '<div />' } },
        { path: '/p/:projectCode/tasks/:id', name: 'task-detail', component: { template: '<div />' } },
        { path: '/p/:projectCode/traces/:id', name: 'trace', component: TraceView },
      ],
    })
    await router.push(
      '/p/demo/tasks/1?tab=processing&triage_view=table&cluster_tasks=2&cluster_failures=4&cluster_task_ids=1,2',
    )
    await router.isReady()
    const pinia = createPinia()
    setActivePinia(pinia)
    const workspace = useWorkspaceStore()
    workspace.currentProject = {
      id: 7,
      code: 'demo',
      name: 'Demo',
      stage: 'QA',
      permissions: ['task:triage', 'execution:read'],
    } as never
    const processing = track(
      mount(TaskProcessingView, {
        props: { task: taskFixture as never },
        global: { plugins: [pinia, router], stubs: { teleport: true } },
      }),
    )
    await flushPromises()
    await flushPromises()
    const traceButton = processing.findAll('button').find((button) => button.text().trim() === 'Trace')
    expect(traceButton).toBeTruthy()
    await traceButton!.trigger('click')
    await flushPromises()
    await flushPromises()
    expect(router.currentRoute.value.name).toBe('trace')
    expect(router.currentRoute.value.query.cluster_tasks).toBe('2')
    processing.unmount()

    const trace = track(
      mount(RouterView, {
        global: {
          plugins: [pinia, router],
          stubs: {
            CaseTraceInspector: true,
            ExecutionQueueDrawer: true,
            ExecutionNav: true,
            teleport: true,
          },
        },
      }),
    )
    await flushPromises()
    await flushPromises()
    const breadcrumb = useBreadcrumbStore()
    const initialTrail = breadcrumb.trail.find((item) => item.label === '任务视图')
    expect(new URL(initialTrail!.to!, 'http://localhost').searchParams.get('cluster_tasks')).toBe('2')

    const strippedQuery = { ...router.currentRoute.value.query }
    delete strippedQuery.cluster_tasks
    delete strippedQuery.cluster_failures
    delete strippedQuery.cluster_task_ids
    await router.replace({
      name: 'trace',
      params: { ...router.currentRoute.value.params, id: '11' },
      query: strippedQuery,
    })
    await flushPromises()
    await flushPromises()

    const snapshots = Array.from({ length: sessionStorage.length }, (_, index) =>
      sessionStorage.key(index),
    )
      .map((key) => (key ? sessionStorage.getItem(key) : null))
      .filter((value): value is string => Boolean(value && value.includes('"source":"triage"')))
      .map((value) => JSON.parse(value) as { cluster?: Record<string, string> })
    expect(snapshots.length).toBeGreaterThan(0)
    expect(snapshots.every((snapshot) => snapshot.cluster === undefined)).toBe(true)

    const backButton = trace
      .findAll('button')
      .find((button) => button.text().includes('返回任务视图'))
    expect(backButton).toBeTruthy()
    await backButton!.trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.name).toBe('task-detail')
    expect(router.currentRoute.value.query.cluster_tasks).toBeUndefined()
    expect(router.currentRoute.value.query.cluster_failures).toBeUndefined()
    expect(router.currentRoute.value.query.cluster_task_ids).toBeUndefined()
  })

  it('E-07 换号登录或 ACTIVE 注册时重置通知游标并关闭旧连接', async () => {
    mocks.clientState.token = 'jwt-token-a'
    const sockets: Array<ReturnType<typeof fakeSocket>> = []
    mocks.openWebSocket.mockImplementation(async () => {
      const socket = fakeSocket()
      sockets.push(socket)
      return socket as never
    })
    const pinia = createPinia()
    setActivePinia(pinia)
    const auth = useAuthStore()
    auth.user = {
      id: 1,
      username: 'alice',
      display_name: 'Alice',
      roles: ['PLATFORM_MEMBER'],
      permissions: [],
      must_change_password: false,
    } as never
    auth.loaded = true

    const Consumer = defineComponent({
      setup() {
        useNotificationStream(() => {})
        return () => h('div')
      },
    })
    const consumerA = track(mount(Consumer))
    await flushPromises()
    expect(sockets).toHaveLength(1)
    sockets[0].listeners.message?.({
      data: JSON.stringify({
        type: 'notification.created',
        data: { inbox_delivery_id: 77, unread_count: 1 },
      }),
    })
    expect(lastDelivery()).toBe(77)

    mocks.api.login.mockResolvedValue({
      access_token: 'jwt-token-b',
      user: {
        id: 2,
        username: 'bob',
        display_name: 'Bob',
        roles: ['PLATFORM_MEMBER'],
        permissions: [],
        must_change_password: false,
      },
    })
    await auth.login('bob', 'secret')
    expect(mocks.clientState.token).toBe('jwt-token-b')
    expect(lastDelivery()).toBeNull()
    expect(sockets[0].close).toHaveBeenCalled()
    consumerA.unmount()

    const consumerB = track(mount(Consumer))
    await flushPromises()
    expect(sockets).toHaveLength(2)
    expect(mocks.openWebSocket).toHaveBeenLastCalledWith('/ws/notifications', { since_id: '' })
    sockets[1].listeners.message?.({
      data: JSON.stringify({
        type: 'notification.created',
        data: { inbox_delivery_id: 88, unread_count: 1 },
      }),
    })
    expect(lastDelivery()).toBe(88)

    mocks.onboardingApi.register.mockResolvedValue({
      status: 'ACTIVE',
      access_token: 'jwt-token-c',
      user: {
        id: 3,
        username: 'carol',
        display_name: 'Carol',
        roles: ['PLATFORM_MEMBER'],
        permissions: [],
        must_change_password: false,
      },
    })
    mocks.api.me.mockResolvedValue({
      id: 3,
      username: 'carol',
      display_name: 'Carol',
      roles: ['PLATFORM_MEMBER'],
      permissions: [],
      must_change_password: false,
    })
    const status = await auth.register({
      username: 'carol',
      display_name: 'Carol',
      password: 'secret',
    })
    expect(status).toBe('ACTIVE')
    expect(mocks.clientState.token).toBe('jwt-token-c')
    expect(lastDelivery()).toBeNull()
    expect(sockets[1].close).toHaveBeenCalled()
    consumerB.unmount()
  })

  it('E-08 同时申请项目与业务域时两者都携带同一理由且全部完成后才清空', async () => {
    mocks.onboardingApi.directory.mockResolvedValue({
      projects: [
        {
          id: 101,
          code: 'proj-a',
          name: '项目A',
          stage: 'DEV',
          joined: false,
          pending: false,
        },
      ],
      domains: [
        {
          id: 201,
          code: 'dom-a',
          name: '业务域A',
          stage: 'DEV',
          member_count: 1,
        },
      ],
    })
    mocks.onboardingApi.roles.mockImplementation(async (scope: string) =>
      scope === 'PROJECT'
        ? [{ id: 1, code: 'PROJECT_RUNNER', name: '执行人', grantable: true }]
        : [{ id: 2, code: 'DOMAIN_VIEWER', name: '只读', grantable: true }],
    )
    mocks.onboardingApi.joinRequests.mine.mockResolvedValue([])
    mocks.onboardingApi.domainRegistrations.list.mockResolvedValue([])
    mocks.onboardingApi.joinRequests.create.mockImplementation(async (payload: Record<string, unknown>) => ({
      id: 1,
      count: 1,
      ...payload,
    }))

    const pinia = createPinia()
    setActivePinia(pinia)
    const wrapper = track(
      mount(OnboardingView, {
        global: { plugins: [pinia] },
      }),
    )
    await flushPromises()
    await flushPromises()

    const findCheckbox = (labelText: string) => {
      const label = wrapper.findAll('label').find((item) => item.text().includes(labelText))
      expect(label).toBeTruthy()
      return label!.find('input[type="checkbox"]')
    }
    await findCheckbox('项目A').setValue(true)
    await findCheckbox('业务域A').setValue(true)
    const reasonInput = wrapper.find('textarea[placeholder="申请理由（可选）"]')
    await reasonInput.setValue(' 需要访问权限 ')

    const submitButton = wrapper.findAll('button').find((button) => button.text() === '提交申请')
    expect(submitButton).toBeTruthy()
    await submitButton!.trigger('click')
    await flushPromises()
    await flushPromises()

    const payloads = mocks.onboardingApi.joinRequests.create.mock.calls.map(
      (call) => call[0] as Record<string, unknown>,
    )
    const projectPayload = payloads.find((payload) => payload.target_type === 'PROJECT')
    const domainPayload = payloads.find((payload) => payload.target_type === 'DOMAIN')
    expect(projectPayload).toMatchObject({ project_id: 101, reason: '需要访问权限' })
    expect(domainPayload).toMatchObject({ domain_ids: [201], reason: '需要访问权限' })
    expect((reasonInput.element as HTMLTextAreaElement).value).toBe('')
  })

  it('C-03 分诊时间线查询透传当前环境与时间窗作用域并过滤 null 环境', async () => {
    mocks.api.tasks.triageSummary.mockResolvedValue({
      ...summaryFixture,
      window_since: '2026-12-18T00:00:00',
      window_until: '2026-12-19T00:00:00',
    })
    mocks.api.tasks.triageItems.mockResolvedValue({
      items: [triageItem(11)],
      total: 1,
      page: 1,
      page_size: 50,
    })
    mocks.api.tasks.triageAssignees.mockResolvedValue(assigneesFixture)
    mocks.api.tasks.triageClusters.mockResolvedValue([])
    mocks.api.tasks.triageEvents.mockResolvedValue([])

    const { wrapper } = await mountProcessingAt(
      '/p/demo/tasks/1?tab=processing&triage_view=board&triage_range=24h&triage_env_id=0',
    )
    const article = wrapper.find('article')
    expect(article.exists()).toBe(true)
    await article.trigger('click')
    await flushPromises()
    const call = mocks.api.tasks.triageEvents.mock.calls.at(-1)!
    expect(call[0]).toBe(1)
    expect(call[1]).toBe(11)
    expect(call[2]).toEqual({
      environment_id: 0,
      range: '24h',
      since: '2026-12-18T00:00:00',
      until: '2026-12-19T00:00:00',
    })

    mocks.api.tasks.triageSummary.mockResolvedValue({
      ...summaryFixture,
      window_since: null,
      window_until: null,
    })
    mocks.api.tasks.triageEvents.mockClear()
    const second = await mountProcessingAt(
      '/p/demo/tasks/1?tab=processing&triage_view=board',
    )
    const secondArticle = second.wrapper.find('article')
    expect(secondArticle.exists()).toBe(true)
    await secondArticle.trigger('click')
    await flushPromises()
    const secondQuery = mocks.api.tasks.triageEvents.mock.calls.at(-1)![2]
    expect(secondQuery.environment_id).toBeUndefined()
    expect(secondQuery.range).toBeUndefined()
  })
})
