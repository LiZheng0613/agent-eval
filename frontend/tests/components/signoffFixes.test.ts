import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { createMemoryHistory, createRouter } from 'vue-router'
import { defineComponent, h } from 'vue'

const mocks = vi.hoisted(() => {
  const clientState = { token: 'jwt-token-a' as string | null }
  return {
    clientState,
    openWebSocket: vi.fn(),
    api: {
      tasks: {
        triageSummary: vi.fn(),
        triageItems: vi.fn(),
        triageAssignees: vi.fn(),
        triageClusters: vi.fn(),
        triageEvents: vi.fn(),
        triageUpdate: vi.fn(),
        triageBulk: vi.fn(),
      },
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

import TaskProcessingView from '../../src/views/components/TaskProcessingView.vue'
import {
  connect,
  disconnect,
  resetLastDelivery,
  useNotificationStream,
} from '../../src/composables/useNotificationStream'

const summary = {
  task_id: 1,
  total: 100,
  counts: {
    unassigned: 100,
    in_progress: 0,
    pending_verify: 0,
    done: 0,
    ignored: 0,
  },
  closed: 0,
  closure_rate: 0,
  overdue: 0,
  auto_assigned: 0,
  unassigned: 100,
}

const pageTwoItem = {
  execution: {
    id: 21,
    task_id: 1,
    case_id: 201,
    case_code: 'CASE-201',
    case_name: '第二页用例',
    case_tags: [],
    owner: 'admin',
    source: 'BATCH',
    status: 'FAIL',
    attempt_no: 1,
    attempt_count: 1,
    error_kind: null,
    pass_flag: false,
    total_score: 40,
    case_version: 1,
    turns_used: 1,
    latency_ms: 100,
    ttft_ms: 50,
    started_at: '2026-12-12T09:00:00',
    finished_at: '2026-12-12T09:01:00',
    self_check_status: null,
    manual_issue_type: null,
    manual_root_cause: null,
    marked_at: null,
  },
  triage: {
    id: 21,
    stage: 'UNASSIGNED',
    assignee: null,
    case_owner: 'admin',
    assign_source: 'NONE',
    auto_assigned: false,
    priority: 'P2',
    issue_type: null,
    root_cause: null,
    note: null,
    due_at: '2026-12-12T09:00:00',
    closed_at: null,
    version: 1,
    updated_at: '2026-12-12T09:00:00',
  },
}

describe('committer signoff frontend fixes', () => {
  beforeEach(() => {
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
    setActivePinia(createPinia())
    mocks.openWebSocket.mockReset()
    mocks.api.tasks.triageSummary.mockReset()
    mocks.api.tasks.triageItems.mockReset()
    mocks.api.tasks.triageAssignees.mockReset()
    mocks.api.tasks.triageClusters.mockReset()
    mocks.api.tasks.triageEvents.mockReset()
    mocks.api.tasks.triageUpdate.mockReset()
    mocks.api.tasks.triageBulk.mockReset()
    mocks.clientState.token = 'jwt-token-a'
  })

  afterEach(() => {
    disconnect()
    resetLastDelivery()
    vi.useRealTimers()
  })

  it('P2-04：越界页码回退会同步 URL、重置选择并等待内层加载完成', async () => {
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/:pathMatch(.*)*', component: { template: '<div />' } }],
    })
    await router.push(
      '/p/demo/tasks/1?tab=processing&triage_view=table&triage_page=99&triage_size=50',
    )
    await router.isReady()
    mocks.api.tasks.triageSummary.mockResolvedValue(summary)
    mocks.api.tasks.triageAssignees.mockResolvedValue([])
    mocks.api.tasks.triageClusters.mockResolvedValue([])
    mocks.api.tasks.triageItems.mockImplementation(
      async (_taskId: number, params: { page?: number; page_size?: number }) => {
        if (params.page === 99) {
          return { items: [], total: 100, page: 99, page_size: 50 }
        }
        if (params.page === 2) {
          return { items: [pageTwoItem], total: 100, page: 2, page_size: 50 }
        }
        return { items: [], total: 0, page: params.page ?? 1, page_size: 50 }
      },
    )
    const wrapper = mount(TaskProcessingView, {
      props: {
        task: {
          id: 1,
          code: 'TASK-1',
          name: '演示任务',
          status: 'COMPLETED',
        } as never,
      },
      global: {
        plugins: [createPinia(), router],
        stubs: { teleport: true },
      },
    })
    await flushPromises()
    await flushPromises()
    expect(router.currentRoute.value.query.triage_page).toBe('2')
    expect(
      mocks.api.tasks.triageItems.mock.calls.some((call) => call[1]?.page === 2),
    ).toBe(true)
    expect(wrapper.text()).toContain('CASE-201')
    wrapper.unmount()
  })

  it('P3-02：disconnect / resetLastDelivery 重置重连退避，换会话首次重连为 1000ms', async () => {
    vi.useFakeTimers()
    mocks.openWebSocket.mockRejectedValue(new Error('ws connect failed'))
    const Consumer = defineComponent({
      setup() {
        useNotificationStream(() => {})
        return () => h('div')
      },
    })
    const wrapper = mount(Consumer)
    await flushPromises()
    expect(mocks.openWebSocket).toHaveBeenCalledTimes(1)

    // 首次失败后排程 1000ms -> 第二次失败后应排程 2000ms（退避已增长）。
    await vi.advanceTimersByTimeAsync(1000)
    await flushPromises()
    expect(mocks.openWebSocket).toHaveBeenCalledTimes(2)

    disconnect()
    resetLastDelivery()
    await connect()
    await flushPromises()
    expect(mocks.openWebSocket).toHaveBeenCalledTimes(3)

    await vi.advanceTimersByTimeAsync(999)
    await flushPromises()
    expect(mocks.openWebSocket).toHaveBeenCalledTimes(3)
    await vi.advanceTimersByTimeAsync(1)
    await flushPromises()
    expect(mocks.openWebSocket).toHaveBeenCalledTimes(4)
    wrapper.unmount()
  })
})
