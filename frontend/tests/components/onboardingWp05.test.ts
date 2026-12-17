import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

const clientMocks = vi.hoisted(() => ({
  platformGet: vi.fn(),
  platformPost: vi.fn(async () => ({})),
  httpGet: vi.fn(),
}))

vi.mock('../../src/api/client', () => ({
  AUTH_EXPIRED_MESSAGE: '登录已过期，请重新登录',
  ApiError: class ApiError extends Error {
    status = 0
    code = ''
    detail: unknown = null
    constructor(status?: number, code?: string, message?: string, detail?: unknown) {
      super(message ?? '')
      if (status !== undefined) this.status = status
      if (code !== undefined) this.code = code
      this.detail = detail ?? null
    }
  },
  http: {
    get: clientMocks.httpGet,
    post: vi.fn(),
    put: vi.fn(),
    patch: vi.fn(),
    delete: vi.fn(),
  },
  platformHttp: {
    get: clientMocks.platformGet,
    post: clientMocks.platformPost,
    put: vi.fn(),
    patch: vi.fn(),
    delete: vi.fn(),
  },
  getToken: () => 'test-token',
  setToken: vi.fn(),
  openWebSocket: vi.fn(),
  notifyAuthExpired: vi.fn(),
  notifyTokenRotated: vi.fn(),
}))

import { onboardingApi } from '../../src/api/onboarding'
import OnboardingView from '../../src/views/OnboardingView.vue'
import { useWorkspaceStore } from '../../src/stores/workspace'

function approvalRow(overrides: Record<string, unknown>) {
  return {
    id: 1,
    kind: 'JOIN_PROJECT',
    category: 'ACCESS',
    status: 'PENDING',
    title: '申请加入',
    summary: '申请加入团队',
    target_scope: 'PROJECT',
    target_project_id: 101,
    target_domain_id: null,
    requested_by_id: 7,
    requested_by_name: 'newcomer_demo',
    reviewer_id: null,
    review_comment: null,
    reviewed_at: null,
    submit_note: '申请理由',
    detail_summary: { requested_role_id: 3, requested_role_code: 'PROJECT_RUNNER' },
    created_at: '2026-12-10T00:00:00',
    updated_at: '2026-12-10T00:00:00',
    ...overrides,
  }
}

function registrationRow(overrides: Record<string, unknown>) {
  return approvalRow({
    id: 10,
    kind: 'DOMAIN_REGISTRATION',
    target_scope: 'PLATFORM',
    target_project_id: null,
    detail_summary: { domain_code: 'ask-data', domain_name: '问数', stages: ['DEV', 'QA'] },
    ...overrides,
  })
}

describe('R1-A42 / R1-D11 Onboarding 申请分离与待审批计数', () => {
  beforeEach(() => {
    clientMocks.platformGet.mockReset()
    clientMocks.platformPost.mockReset()
    clientMocks.platformPost.mockResolvedValue({})
    clientMocks.httpGet.mockReset()
  })

  it('joinRequests.mine 仅保留入组/升权申请，过滤新项目注册、重复与缺失目标 id 的脏行', async () => {
    clientMocks.platformGet.mockResolvedValueOnce({
      items: [
        approvalRow({ id: 1, kind: 'JOIN_PROJECT', target_project_id: 101 }),
        approvalRow({ id: 1, kind: 'JOIN_PROJECT', target_project_id: 101 }),
        registrationRow({ id: 2, status: 'REJECTED' }),
        approvalRow({ id: 4, kind: 'JOIN_PROJECT', target_project_id: null }),
        approvalRow({
          id: 5,
          kind: 'JOIN_DOMAIN',
          target_scope: 'DOMAIN',
          target_project_id: null,
          target_domain_id: 9,
          status: 'WITHDRAWN',
          detail_summary: { requested_role_id: 5, requested_role_code: 'DOMAIN_VIEWER' },
        }),
      ],
    })
    const rows = await onboardingApi.joinRequests.mine()
    expect(rows.map((item) => item.id)).toEqual([1, 5])
    expect(rows[0]).toMatchObject({
      target_type: 'PROJECT',
      project_id: 101,
      status: 'PENDING',
    })
    expect(rows[1]).toMatchObject({
      target_type: 'DOMAIN',
      domain_id: 9,
      status: 'WITHDRAWN',
    })
    expect(clientMocks.platformGet).toHaveBeenCalledWith(
      '/approvals',
      expect.objectContaining({ box: 'outgoing', category: 'ACCESS' }),
    )
    expect(clientMocks.httpGet).not.toHaveBeenCalled()
  })

  it('OnboardingView 分离展示、杜绝 #null、统计两类 PENDING 并同步刷新', async () => {
    let withdrawnRegistration = false
    let withdrawnJoin = false
    clientMocks.platformGet.mockImplementation(async (path: string, query?: Record<string, unknown>) => {
      if (path === '/workspaces/directory') return { projects: [], domains: [] }
      if (path === '/workspaces/roles') return []
      if (path === '/approvals' && query?.kind === 'DOMAIN_REGISTRATION') {
        return {
          items: [
            registrationRow({
              id: 10,
              status: withdrawnRegistration ? 'WITHDRAWN' : 'PENDING',
            }),
            registrationRow({ id: 11, status: 'WITHDRAWN', detail_summary: { domain_code: 'ask-ops', domain_name: '问维' } }),
          ],
        }
      }
      if (path === '/approvals') {
        return {
          items: [
            approvalRow({
              id: 1,
              kind: 'JOIN_PROJECT',
              target_project_id: 101,
              status: withdrawnJoin ? 'WITHDRAWN' : 'PENDING',
            }),
            approvalRow({ id: 2, kind: 'JOIN_PROJECT', target_project_id: 102, status: 'WITHDRAWN' }),
            registrationRow({ id: 99, status: 'REJECTED' }),
            approvalRow({ id: 4, kind: 'JOIN_PROJECT', target_project_id: null, status: 'REJECTED' }),
          ],
        }
      }
      return {}
    })
    clientMocks.platformPost.mockImplementation(async (path: string) => {
      if (path === '/approvals/10/withdraw') withdrawnRegistration = true
      if (path === '/approvals/1/withdraw') withdrawnJoin = true
      return {}
    })
    const pinia = createPinia()
    setActivePinia(pinia)
    useWorkspaceStore().projects = []
    const wrapper = mount(OnboardingView, {
      global: { plugins: [pinia] },
    })
    await flushPromises()
    const text = wrapper.text()
    expect(text).toContain('我的申请记录')
    // 1 条入组 PENDING + 1 条新项目注册 PENDING。
    expect(text).toContain('2 待审批')
    expect(text).toContain('新项目 ask-data')
    expect(text).toContain('新项目 ask-ops')
    expect(text).toContain('已撤销')
    expect(text).not.toContain('WITHDRAWN')
    expect(text).not.toContain('#null')
    expect(text).not.toContain('团队 #99')

    const beforeGetCalls = clientMocks.platformGet.mock.calls.length
    const cancelButtons = wrapper.findAll('button').filter((button) => button.text() === '撤销')
    expect(cancelButtons.length).toBe(2)
    // 第二个撤销按钮属于 PENDING 的新项目注册记录。
    await cancelButtons[1].trigger('click')
    await flushPromises()
    expect(clientMocks.platformPost).toHaveBeenCalledWith('/approvals/10/withdraw', {})
    expect(wrapper.text()).toContain('1 待审批')
    // 撤销后同时刷新入组申请与新项目注册两份列表（+ directory）。
    const afterCalls = clientMocks.platformGet.mock.calls.slice(beforeGetCalls)
    expect(afterCalls.some(([path, query]) => path === '/approvals' && query && !('kind' in query))).toBe(true)
    expect(
      afterCalls.some(
        ([path, query]) => path === '/approvals' && query && (query as Record<string, unknown>).kind === 'DOMAIN_REGISTRATION',
      ),
    ).toBe(true)
    wrapper.unmount()
  })
})
