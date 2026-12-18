import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { defineComponent, h, nextTick } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'

const mocks = vi.hoisted(() => {
  const clientState = { token: 'jwt-token-a' as string | null }
  const openWebSocket = vi.fn()
  return {
    clientState,
    openWebSocket,
    api: {
      login: vi.fn(),
      me: vi.fn(),
      logout: vi.fn(async () => ({ ok: true })),
      tasks: {
        triageSummary: vi.fn(),
        triageItems: vi.fn(),
        triageAssignees: vi.fn(),
        triageClusters: vi.fn(),
        triageEvents: vi.fn(),
        triageUpdate: vi.fn(),
        triageBulk: vi.fn(),
        get: vi.fn(),
      },
      executions: {
        get: vi.fn(),
        refreshTelemetry: vi.fn(),
      },
      prompts: {
        list: vi.fn(),
        get: vi.fn(),
        create: vi.fn(),
        fork: vi.fn(),
        usage: vi.fn(),
        update: vi.fn(),
        remove: vi.fn(),
        createVersion: vi.fn(),
        rollback: vi.fn(),
        publishToDomain: vi.fn(),
        domainCandidates: vi.fn(),
        requestPublish: vi.fn(),
        sandbox: vi.fn(),
      },
      models: {
        list: vi.fn(),
      },
      approvals: {
        pendingMap: vi.fn(),
      },
      cases: {
        list: vi.fn(),
        get: vi.fn(),
        update: vi.fn(),
        create: vi.fn(),
        remove: vi.fn(),
        export: vi.fn(),
        batchDelete: vi.fn(),
        importFile: vi.fn(),
        restore: vi.fn(),
        restoreBatch: vi.fn(),
        trash: vi.fn(),
      },
      environments: {
        list: vi.fn(),
      },
      caseFlow: {
        upstreamUpdates: vi.fn(),
        upstreamDiff: vi.fn(),
        ignoreUpstream: vi.fn(),
        submitPromotions: vi.fn(),
        submitTransfer: vi.fn(),
      },
    },
    onboarding: {
      assets: {
        impact: vi.fn(),
        syncUpstream: vi.fn(),
        deprecate: vi.fn(),
        promotePlatform: vi.fn(),
      },
      prompts: {
        domainCandidates: vi.fn(),
        adoptCandidate: vi.fn(),
      },
      tokens: {
        scopes: vi.fn(),
        create: vi.fn(),
        list: vi.fn(),
        revoke: vi.fn(),
      },
      users: {
        approve: vi.fn(),
        reject: vi.fn(),
        setDomainRoles: vi.fn(),
      },
      directory: vi.fn(),
    },
    workbench: {
      fields: vi.fn(),
      views: vi.fn(),
      defaultView: vi.fn(),
      facets: vi.fn(),
      createField: vi.fn(),
      updateField: vi.fn(),
      deleteField: vi.fn(),
      createView: vi.fn(),
      updateView: vi.fn(),
      deleteView: vi.fn(),
      copyView: vi.fn(),
      exportView: vi.fn(),
      importView: vi.fn(),
      setDefaultView: vi.fn(),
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

vi.mock('../../src/api/onboarding', () => ({ onboardingApi: mocks.onboarding }))

vi.mock('../../src/api/caseWorkbench', () => ({ caseWorkbenchApi: mocks.workbench }))

import CaseExplorerSidebar from '../../src/views/cases/CaseExplorerSidebar.vue'
import CaseWorkbenchView from '../../src/views/cases/CaseWorkbenchView.vue'
import PromptAssetCenter from '../../src/views/components/PromptAssetCenter.vue'
import PromptsView from '../../src/views/PromptsView.vue'
import TaskProcessingView from '../../src/views/components/TaskProcessingView.vue'
import TraceView from '../../src/views/TraceView.vue'
import {
  connect,
  disconnect,
  lastDelivery,
  resetLastDelivery,
  useNotificationStream,
  type NotificationStreamFrame,
} from '../../src/composables/useNotificationStream'
import { confirmState, settleConfirm } from '../../src/composables/useConfirm'
import { useAuthStore } from '../../src/stores/auth'
import { useBreadcrumbStore } from '../../src/stores/breadcrumb'
import { useToastStore } from '../../src/stores/toast'
import { useWorkspaceStore } from '../../src/stores/workspace'
import type {
  CaseFacets,
  CaseFieldDefinition,
  PromptTemplate,
} from '../../src/types'

interface FakeSocket {
  readyState: number
  addEventListener: ReturnType<typeof vi.fn>
  send: ReturnType<typeof vi.fn>
  close: ReturnType<typeof vi.fn>
  listeners: Record<string, (event: { data?: string; code?: number }) => void>
}

function fakeSocket(): FakeSocket {
  const listeners: Record<string, (event: { data?: string; code?: number }) => void> = {}
  return {
    readyState: 0,
    addEventListener: vi.fn(
      (type: string, handler: (event: { data?: string; code?: number }) => void) => {
        listeners[type] = handler
      },
    ),
    send: vi.fn(),
    close: vi.fn(),
    listeners,
  }
}

const mounted: VueWrapper[] = []

function track<T extends VueWrapper>(wrapper: T): T {
  mounted.push(wrapper)
  return wrapper
}

function untrack(wrapper: VueWrapper): void {
  const index = mounted.indexOf(wrapper)
  if (index >= 0) mounted.splice(index, 1)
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

const standardClusters = [
  {
    key: 'SYSTEM|支付',
    issue_type: 'SYSTEM',
    tag: '支付',
    total: 12,
    open: 8,
    closed: 4,
    unassigned: 2,
    overdue: 1,
    owners: ['admin'],
  },
]

function taskFixture() {
  return {
    id: 1,
    code: 'TASK-1',
    name: '演示任务',
    status: 'COMPLETED',
    total_cases: 2,
    fail_count: 2,
    error_count: 0,
    max_turns_count: 0,
  } as never
}

function taskRouter() {
  return createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/:pathMatch(.*)*', component: { template: '<div />' } },
      {
        path: '/p/:projectCode/tasks/:id',
        name: 'task-detail',
        component: { template: '<div />' },
      },
      {
        path: '/p/:projectCode/traces/:id',
        name: 'trace',
        component: { template: '<div />' },
      },
      {
        path: '/p/:projectCode/dashboard',
        name: 'dashboard',
        component: { template: '<div />' },
      },
    ],
  })
}

function makePromptTemplate(
  scope: 'DOMAIN' | 'PLATFORM' | 'STAGE',
  overrides: Record<string, unknown> = {},
): PromptTemplate {
  return {
    id: 9,
    code: 'shared-prompt',
    name: '共享模板',
    description: '',
    template_type: 'USER_SIMULATOR',
    scope_type: scope,
    is_builtin: false,
    is_active: true,
    deprecated_at: null,
    forked_from_id: null,
    forked_from_version: null,
    current_version: 2,
    ref_count: 0,
    project_id: null,
    domain_id: scope === 'DOMAIN' ? 1 : null,
    created_at: '2026-12-10T00:00:00',
    updated_at: '2026-12-10T00:00:00',
    versions: [
      {
        id: 1,
        version: 1,
        content: 'v1 content',
        changelog: '',
        variables: [],
        created_by: 'admin',
        created_at: '2026-12-10T00:00:00',
      },
      {
        id: 2,
        version: 2,
        content: 'v2 content',
        changelog: '',
        variables: [],
        created_by: 'admin',
        created_at: '2026-12-11T00:00:00',
      },
    ],
    ...overrides,
  } as unknown as PromptTemplate
}

function makePromptListItem(template: PromptTemplate) {
  return {
    id: template.id,
    code: template.code,
    name: template.name,
    template_type: template.template_type,
    description: template.description,
    scope_type: template.scope_type,
    is_builtin: template.is_builtin,
    is_active: template.is_active,
    deprecated_at: template.deprecated_at ?? null,
    forked_from_id: template.forked_from_id ?? null,
    forked_from_version: template.forked_from_version ?? null,
    upstream_updated: template.upstream_updated ?? false,
    upstream_version: template.upstream_version ?? null,
    current_version: template.current_version,
    ref_count: template.ref_count,
    project_id: template.project_id,
    domain_id: template.domain_id,
    created_at: template.created_at,
    updated_at: template.updated_at,
  }
}

function buttonLabels(wrapper: VueWrapper): string[] {
  return wrapper.findAll('button').map((button) => button.text().trim())
}

function findButton(wrapper: VueWrapper, label: string) {
  return wrapper.findAll('button').find((button) => button.text().trim() === label)
}

function setupPromptRole(options: {
  isAdmin?: boolean
  projectPermissions?: string[]
  domainPermissions?: string[]
  canManageDomain?: boolean
  stage?: string
}) {
  const pinia = createPinia()
  setActivePinia(pinia)
  const auth = useAuthStore()
  auth.user = {
    id: options.isAdmin ? 1 : 2,
    username: options.isAdmin ? 'platform_admin' : 'domain_user',
    display_name: options.isAdmin ? '平台管理员' : '域用户',
    roles: options.isAdmin ? ['SYSTEM_ADMIN'] : ['PLATFORM_MEMBER'],
    permissions: options.isAdmin ? ['prompt:write', 'prompt:rollback'] : [],
    must_change_password: false,
  } as never
  auth.loaded = true
  const workspace = useWorkspaceStore()
  const project = {
    id: 1,
    code: 'ask-bill-dev',
    name: 'DEV',
    stage: options.stage ?? 'DEV',
    domain_id: 1,
    permissions: options.projectPermissions ?? [],
    can_manage_domain: options.canManageDomain ?? false,
  }
  workspace.domains = [
    {
      domain: { id: 1, code: 'ask-bill', name: '问账' },
      domain_role: options.canManageDomain ? 'DOMAIN_QA_LEAD' : null,
      domain_permissions: options.domainPermissions ?? [],
      projects: [project],
    },
  ] as never
  workspace.currentProject = project as never
  workspace.loaded = true
  return { pinia, auth, workspace }
}

async function mountPromptsView(pinia: ReturnType<typeof createPinia>, template: PromptTemplate) {
  mocks.api.prompts.list.mockResolvedValue({
    items: [makePromptListItem(template)],
    total: 1,
  })
  mocks.api.prompts.get.mockResolvedValue(template)
  mocks.api.approvals.pendingMap.mockResolvedValue({ items: {} })
  const wrapper = track(
    mount(PromptsView, {
      attachTo: document.body,
      global: { plugins: [pinia], stubs: { teleport: true } },
    }),
  )
  await flushPromises()
  return wrapper
}

function sidebarRow(wrapper: VueWrapper, label: string) {
  return wrapper
    .findAll('.case-explorer-row')
    .find((row) => row.find('.case-explorer-row__name').text().trim() === label)
}

function makeSavedView(explorer: { visible: boolean; facetField: string; showTags: boolean }) {
  return {
    id: 11,
    owner_user_id: 2,
    scope: 'PERSONAL',
    name: '自定义分类视图',
    description: null,
    config: {
      schema_version: 2,
      layout: 'TABLE',
      density: 'COMFORTABLE',
      groupBy: '',
      sortBy: 'code',
      sortDir: 'asc',
      explorer,
      searchFields: ['keyword'],
      presetRules: [],
      columns: [],
    },
    created_by: 'viewer',
    updated_by: 'viewer',
    is_default: false,
  }
}

async function mountCaseWorkbench(options: {
  facetField: string
  fields?: CaseFieldDefinition[]
  facets: CaseFacets
}) {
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
    permissions: [],
    can_manage_domain: false,
  } as never
  workspace.loaded = true

  mocks.workbench.fields.mockResolvedValue(options.fields ?? [])
  mocks.workbench.views.mockResolvedValue([
    makeSavedView({ visible: true, facetField: options.facetField, showTags: false }),
  ])
  mocks.workbench.defaultView.mockResolvedValue({ view_id: 11 })
  mocks.workbench.facets.mockResolvedValue(options.facets)
  mocks.api.cases.list.mockResolvedValue({ items: [], total: 0 })
  mocks.api.approvals.pendingMap.mockResolvedValue({ items: {} })

  const wrapper = track(
    mount(CaseWorkbenchView, {
      attachTo: document.body,
      global: { plugins: [pinia, router], stubs: { teleport: true } },
    }),
  )
  await flushPromises()
  await flushPromises()
  return { wrapper, router, pinia }
}

async function mountProcessing(
  url: string,
  options: { permissions?: string[]; syncSession?: boolean } = {},
) {
  const router = taskRouter()
  await router.push(url)
  await router.isReady()
  const pinia = createPinia()
  setActivePinia(pinia)
  const workspace = useWorkspaceStore()
  workspace.currentProject = {
    id: 7,
    code: 'demo',
    name: 'Demo',
    stage: 'QA',
    domain_id: 1,
    permissions: options.permissions ?? ['task:triage', 'execution:read'],
    can_manage_domain: false,
  } as never
  const wrapper = track(
    mount(TaskProcessingView, {
      props: { task: taskFixture() },
      global: { plugins: [pinia, router], stubs: { teleport: true } },
    }),
  )
  await flushPromises()
  return { wrapper, router, pinia }
}

const executionDetailFixture = {
  id: 11,
  task_id: 1,
  case_id: 101,
  case_code: 'CASE-101',
  case_name: '待分派用例',
  status: 'COMPLETED',
  source: 'BATCH',
  started_at: '2026-12-12T09:00:00',
  finished_at: '2026-12-12T09:01:00',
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

beforeEach(() => {
  ensureMatchMedia()
  localStorage.clear()
  sessionStorage.clear()
  document.body.innerHTML = ''
  settleConfirm(false)
  vi.clearAllMocks()
  mocks.clientState.token = 'jwt-token-a'
  mocks.openWebSocket.mockReset()
  mocks.api.login.mockResolvedValue({
    access_token: 'jwt-b',
    token_type: 'bearer',
    expires_in: 3600,
    username: 'bob',
    user: {
      id: 2,
      username: 'bob',
      display_name: 'Bob',
      roles: ['PLATFORM_MEMBER'],
      permissions: [],
      must_change_password: false,
    },
  })
  mocks.api.me.mockResolvedValue({
    id: 1,
    username: 'alice',
    display_name: 'Alice',
    roles: ['PLATFORM_MEMBER'],
    permissions: [],
    must_change_password: false,
  })
  mocks.api.logout.mockResolvedValue({ ok: true })
  mocks.api.tasks.triageSummary.mockResolvedValue(summary)
  mocks.api.tasks.triageItems.mockResolvedValue({
    items,
    total: items.length,
    page: 1,
    page_size: 50,
  })
  mocks.api.tasks.triageAssignees.mockResolvedValue(assignees)
  mocks.api.tasks.triageClusters.mockResolvedValue(standardClusters)
  mocks.api.tasks.triageEvents.mockResolvedValue([])
  mocks.api.tasks.triageUpdate.mockResolvedValue(items[0])
  mocks.api.tasks.triageBulk.mockResolvedValue({ updated: 1, skipped: 0, message: 'ok' })
  mocks.api.tasks.get.mockResolvedValue({
    id: 1,
    code: 'TASK-1',
    name: '演示任务',
    status: 'COMPLETED',
  })
  mocks.api.executions.get.mockResolvedValue(executionDetailFixture)
  mocks.api.executions.refreshTelemetry.mockResolvedValue({ message: 'ok' })
  mocks.api.prompts.list.mockResolvedValue({ items: [], total: 0 })
  mocks.api.prompts.get.mockResolvedValue(makePromptTemplate('STAGE'))
  mocks.api.prompts.create.mockResolvedValue(makePromptTemplate('STAGE', { id: 99 }))
  mocks.api.prompts.usage.mockResolvedValue({
    template_id: 9,
    ref_count: 1,
    cases: [],
    can_delete: true,
    delete_blockers: [],
  })
  mocks.api.prompts.rollback.mockResolvedValue(
    makePromptTemplate('DOMAIN', {
      current_version: 3,
      versions: [
        ...makePromptTemplate('DOMAIN').versions,
        {
          id: 3,
          version: 3,
          content: 'v1 content',
          changelog: '回滚至 v1',
          variables: [],
          created_by: 'admin',
          created_at: '2026-12-12T00:00:00',
        },
      ],
    }),
  )
  mocks.api.prompts.publishToDomain.mockResolvedValue(makePromptTemplate('DOMAIN'))
  mocks.api.prompts.domainCandidates.mockResolvedValue([])
  mocks.api.approvals.pendingMap.mockResolvedValue({ items: {} })
  mocks.api.models.list.mockResolvedValue({ items: [], total: 0 })
  mocks.api.cases.list.mockResolvedValue({ items: [], total: 0 })
  mocks.workbench.fields.mockResolvedValue([])
  mocks.workbench.views.mockResolvedValue([])
  mocks.workbench.defaultView.mockResolvedValue({ view_id: null })
  mocks.workbench.facets.mockResolvedValue({
    facet_field: 'owner',
    items: [],
    tags: [],
    total: 0,
  })
  mocks.onboarding.assets.impact.mockResolvedValue({
    total: 0,
    dev_cases: 0,
    qa_cases: 0,
    qa_golden_cases: 0,
  })
  mocks.onboarding.assets.promotePlatform.mockResolvedValue({ ok: true })
  mocks.onboarding.assets.deprecate.mockResolvedValue({ ok: true })
  mocks.onboarding.assets.syncUpstream.mockResolvedValue({ changed_fields: [] })
  disconnect()
  resetLastDelivery()
})

afterEach(() => {
  mounted.splice(0).reverse().forEach((wrapper) => wrapper.unmount())
  document.body.innerHTML = ''
  settleConfirm(false)
  disconnect()
  resetLastDelivery()
  vi.useRealTimers()
})

// ---------------------------------------------------------------------------
// 1. useNotificationStream 完整生命周期
// ---------------------------------------------------------------------------
describe('useNotificationStream 完整生命周期', () => {
  function mountConsumer(
    onEvent: (frame: NotificationStreamFrame) => void,
    options: {
      onUnread?: (count: number) => void
      onOpen?: () => void
    } = {},
  ): VueWrapper {
    const Consumer = defineComponent({
      setup() {
        useNotificationStream(onEvent, options)
        return () => h('div', 'consumer')
      },
    })
    return track(mount(Consumer))
  }

  it('ready(replay_truncated=true) 与紧随其后的 replay_truncated 帧只触发一次 REST 刷新，重复帧不重复分发事件', async () => {
    const socket = fakeSocket()
    mocks.openWebSocket.mockResolvedValueOnce(socket as never)
    const frames: NotificationStreamFrame[] = []
    const unreadValues: number[] = []
    const refreshEvents: Event[] = []
    const listener = (event: Event) => refreshEvents.push(event)
    window.addEventListener('notifications:replay-truncated', listener)
    try {
      mountConsumer((frame) => frames.push(frame), {
        onUnread: (count) => unreadValues.push(count),
      })
      await flushPromises()
      expect(mocks.openWebSocket).toHaveBeenCalledWith('/ws/notifications', { since_id: '' })

      socket.listeners.message?.({
        data: JSON.stringify({
          type: 'ready',
          data: { replay_truncated: true, missed_count: 4 },
        }),
      })
      expect(refreshEvents).toHaveLength(1)
      expect((refreshEvents[0] as CustomEvent).detail).toEqual({ missed_count: 4 })
      expect(frames).toHaveLength(1)
      expect(frames[0].type).toBe('ready')

      // 后续 replay_truncated 帧（不同帧类型但带同语义标记）不得再次派发 REST 刷新事件，也不得重复回调业务 handler。
      socket.listeners.message?.({
        data: JSON.stringify({
          type: 'notification.replay_truncated',
          data: { replay_truncated: true, missed_count: 4, unread_count: 9 },
        }),
      })
      expect(refreshEvents).toHaveLength(1)
      expect(frames).toHaveLength(1)
      // 未读数仍必须实时同步（不能被去重逻辑吞掉）。
      expect(unreadValues).toEqual([9])

      // 普通业务帧仍正常分发，证明去重只作用于同一连接周期的截断补齐。
      socket.listeners.message?.({
        data: JSON.stringify({
          type: 'notification.created',
          data: { inbox_delivery_id: 31, unread_count: 10 },
        }),
      })
      expect(frames).toHaveLength(2)
      expect(frames[1].type).toBe('notification.created')
      expect(unreadValues).toEqual([9, 10])
      expect(lastDelivery()).toBe(31)
    } finally {
      window.removeEventListener('notifications:replay-truncated', listener)
    }
  })

  it('工作区切换触发新 generation 重连后再次刷新；旧 socket 迟到帧既不刷新也不推进游标', async () => {
    const sockets: FakeSocket[] = []
    mocks.openWebSocket.mockImplementation(async () => {
      const socket = fakeSocket()
      sockets.push(socket)
      return socket as never
    })
    const frames: NotificationStreamFrame[] = []
    const refreshEvents: Event[] = []
    const listener = (event: Event) => refreshEvents.push(event)
    window.addEventListener('notifications:replay-truncated', listener)
    try {
      mountConsumer((frame) => frames.push(frame))
      await flushPromises()
      expect(sockets).toHaveLength(1)
      sockets[0].listeners.message?.({
        data: JSON.stringify({
          type: 'notification.created',
          data: { inbox_delivery_id: 77 },
        }),
      })
      sockets[0].listeners.message?.({
        data: JSON.stringify({
          type: 'notification.replay_truncated',
          data: { replay_truncated: true, missed_count: 2 },
        }),
      })
      expect(refreshEvents).toHaveLength(1)
      expect(lastDelivery()).toBe(77)

      window.dispatchEvent(new CustomEvent('workspace:changed', { detail: 7 }))
      await flushPromises()
      expect(sockets).toHaveLength(2)
      expect(sockets[0].close).toHaveBeenCalled()
      expect(mocks.openWebSocket).toHaveBeenLastCalledWith('/ws/notifications', {
        since_id: 77,
      })

      // 新连接周期仍能刷新一次。
      sockets[1].listeners.message?.({
        data: JSON.stringify({
          type: 'notification.replay_truncated',
          data: { replay_truncated: true, missed_count: 1 },
        }),
      })
      expect(refreshEvents).toHaveLength(2)
      expect((refreshEvents[1] as CustomEvent).detail).toEqual({ missed_count: 1 })

      // 新周期内的重复帧仍被抑制。
      sockets[1].listeners.message?.({
        data: JSON.stringify({
          type: 'notification.replay_truncated',
          data: { replay_truncated: true, missed_count: 1 },
        }),
      })
      expect(refreshEvents).toHaveLength(2)

      // 旧 socket 的迟到消息不得分发或污染新连接的游标。
      const frameCountBeforeStale = frames.length
      sockets[0].listeners.message?.({
        data: JSON.stringify({
          type: 'notification.created',
          data: { inbox_delivery_id: 999, unread_count: 999 },
        }),
      })
      expect(frames).toHaveLength(frameCountBeforeStale)
      expect(lastDelivery()).toBe(77)
    } finally {
      window.removeEventListener('notifications:replay-truncated', listener)
    }
  })

  it('登出彻底重置 lastDeliveryId 与重放状态，换账号登录连接 since_id 为空且不串用户通知', async () => {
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

    const sockets: FakeSocket[] = []
    mocks.openWebSocket.mockImplementation(async () => {
      const socket = fakeSocket()
      sockets.push(socket)
      return socket as never
    })
    const framesA: NotificationStreamFrame[] = []
    const unreadA: number[] = []
    const refreshEvents: Event[] = []
    const listener = (event: Event) => refreshEvents.push(event)
    window.addEventListener('notifications:replay-truncated', listener)
    try {
      const consumerA = mountConsumer((frame) => framesA.push(frame), {
        onUnread: (count) => unreadA.push(count),
      })
      await flushPromises()
      expect(sockets).toHaveLength(1)
      expect(mocks.openWebSocket).toHaveBeenLastCalledWith('/ws/notifications', {
        since_id: '',
      })
      sockets[0].listeners.message?.({
        data: JSON.stringify({
          type: 'notification.created',
          data: { inbox_delivery_id: 99, unread_count: 1 },
        }),
      })
      sockets[0].listeners.message?.({
        data: JSON.stringify({
          type: 'notification.replay_truncated',
          data: { replay_truncated: true, missed_count: 3 },
        }),
      })
      expect(lastDelivery()).toBe(99)
      expect(refreshEvents).toHaveLength(1)
      expect(framesA).toHaveLength(2)
      expect(unreadA).toEqual([1])

      // 登出：游标归零、旧连接关闭、未登录不再申请新连接。
      auth.logout()
      await flushPromises()
      expect(lastDelivery()).toBeNull()
      expect(mocks.clientState.token).toBeNull()
      expect(sockets[0].close).toHaveBeenCalled()
      expect(mocks.openWebSocket).toHaveBeenCalledTimes(1)

      // 旧 socket 迟到消息不能把 old cursor 写回，也不能回调旧用户 handler。
      sockets[0].listeners.message?.({
        data: JSON.stringify({
          type: 'notification.created',
          data: { inbox_delivery_id: 100, unread_count: 2 },
        }),
      })
      expect(lastDelivery()).toBeNull()
      expect(framesA).toHaveLength(2)
      expect(unreadA).toEqual([1])

      // 旧消费者卸载，模拟登出后 AppShell 卸载。
      consumerA.unmount()
      untrack(consumerA)

      // 换账号登录：新连接不能携带上一个账号的游标，也不能收到旧账号帧。
      await auth.login('bob', 'secret')
      expect(auth.user?.username).toBe('bob')
      const framesB: NotificationStreamFrame[] = []
      const unreadB: number[] = []
      mountConsumer((frame) => framesB.push(frame), {
        onUnread: (count) => unreadB.push(count),
      })
      await flushPromises()
      expect(sockets).toHaveLength(2)
      expect(mocks.openWebSocket).toHaveBeenLastCalledWith('/ws/notifications', {
        since_id: '',
      })
      expect(framesB).toHaveLength(0)
      expect(unreadB).toHaveLength(0)

      sockets[0].listeners.message?.({
        data: JSON.stringify({
          type: 'notification.created',
          data: { inbox_delivery_id: 1000, unread_count: 88 },
        }),
      })
      expect(framesB).toHaveLength(0)
      expect(unreadB).toHaveLength(0)

      sockets[1].listeners.message?.({
        data: JSON.stringify({
          type: 'notification.created',
          data: { inbox_delivery_id: 1, unread_count: 3 },
        }),
      })
      sockets[1].listeners.message?.({
        data: JSON.stringify({
          type: 'notification.replay_truncated',
          data: { replay_truncated: true, missed_count: 1 },
        }),
      })
      expect(framesB.map((frame) => frame.type)).toEqual([
        'notification.created',
        'notification.replay_truncated',
      ])
      expect(framesA).toHaveLength(2)
      expect(unreadA).toEqual([1])
      expect(unreadB).toEqual([3])
      expect(lastDelivery()).toBe(1)
      // 新登录账号同样具备独立的截断补齐刷新（登出重置了内部通知代次）。
      expect(refreshEvents).toHaveLength(2)
    } finally {
      window.removeEventListener('notifications:replay-truncated', listener)
    }
  })

  it('未登录时 connect 不申请 WebSocket，显式 connect 会清除 reset 后的断线状态', async () => {
    mocks.clientState.token = null
    await connect()
    expect(mocks.openWebSocket).not.toHaveBeenCalled()

    mocks.clientState.token = 'jwt-token-b'
    const socket = fakeSocket()
    mocks.openWebSocket.mockResolvedValueOnce(socket as never)
    await connect()
    expect(mocks.openWebSocket).toHaveBeenCalledTimes(1)
    expect(mocks.openWebSocket).toHaveBeenLastCalledWith('/ws/notifications', {
      since_id: '',
    })
  })
})

// ---------------------------------------------------------------------------
// 2. PromptAssetCenter + PromptsView 全角色权限矩阵
// ---------------------------------------------------------------------------
describe('PromptAssetCenter + PromptsView 全角色权限矩阵', () => {
  it('PLATFORM admin：PLATFORM/DOMAIN/STAGE 写按钮全开，可按作用域共享到平台或项目', async () => {
    const { pinia } = setupPromptRole({ isAdmin: true })

    const platform = track(
      mount(PromptAssetCenter, {
        props: { template: makePromptTemplate('PLATFORM'), loading: false },
        global: { plugins: [pinia] },
      }),
    )
    const platformButtons = buttonLabels(platform)
    expect(platformButtons).toEqual(
      expect.arrayContaining([
        '沙盒试用',
        '发布新版本',
        '复制到本团队',
        '跨团队引用',
        '引用明细',
        '编辑',
        '删除',
        '下线停用',
        '用此版本试用',
        '回滚到此版本',
      ]),
    )
    expect(platformButtons).not.toContain('共享到平台')
    expect(platformButtons).not.toContain('共享到项目')

    await findButton(platform, '发布新版本')!.trigger('click')
    await findButton(platform, '编辑')!.trigger('click')
    await findButton(platform, '删除')!.trigger('click')
    await findButton(platform, '回滚到此版本')!.trigger('click')
    expect(platform.emitted('create-version')).toHaveLength(1)
    expect(platform.emitted('edit-meta')).toHaveLength(1)
    expect(platform.emitted('delete')).toHaveLength(1)
    expect(platform.emitted('rollback')).toEqual([[1]])

    const domain = track(
      mount(PromptAssetCenter, {
        props: { template: makePromptTemplate('DOMAIN'), loading: false },
        global: { plugins: [pinia] },
      }),
    )
    const domainButtons = buttonLabels(domain)
    expect(domainButtons).toEqual(
      expect.arrayContaining(['共享到平台', '发布新版本', '编辑', '删除', '下线停用']),
    )
    await findButton(domain, '共享到平台')!.trigger('click')
    expect(domain.emitted('promote-platform')).toHaveLength(1)

    const stage = track(
      mount(PromptAssetCenter, {
        props: { template: makePromptTemplate('STAGE'), loading: false },
        global: { plugins: [pinia] },
      }),
    )
    const stageButtons = buttonLabels(stage)
    expect(stageButtons).toContain('共享到项目')
    expect(stageButtons).not.toContain('申请项目共享')
    expect(stageButtons).not.toContain('共享到平台')
    expect(stageButtons).not.toContain('复制到本团队')
    await findButton(stage, '共享到项目')!.trigger('click')
    expect(stage.emitted('publish-domain')).toHaveLength(1)
    await findButton(stage, '沙盒试用')!.trigger('click')
    expect(stage.emitted('sandbox')).toHaveLength(1)

    // PromptsView 顶层操作同样对平台管理员开放。
    mocks.api.prompts.domainCandidates.mockResolvedValue([
      {
        id: 77,
        code: 'CAND-77',
        name: '候选模板',
        description: '',
        template_type: 'USER_SIMULATOR',
        project_stage: 'QA',
        project_code: 'ask-bill-qa',
        project_name: 'QA',
        current_version: 1,
        ref_count: 0,
        is_builtin: false,
        is_active: true,
        scope_type: 'STAGE',
        project_id: 2,
        domain_id: 1,
        created_at: '2026-12-12T00:00:00',
        updated_at: '2026-12-12T00:00:00',
      },
    ])
    const promptsView = await mountPromptsView(pinia, makePromptTemplate('DOMAIN'))
    expect(findButton(promptsView, '新建模板')).toBeTruthy()
    expect(findButton(promptsView, '待共享候选')).toBeTruthy()
  })

  it('DOMAIN 维护者无 prompt:write：DOMAIN/STAGE 写操作与顶层新建/候选入口全部隐藏', async () => {
    const { pinia } = setupPromptRole({
      projectPermissions: ['prompt:read'],
      domainPermissions: ['domain:asset_write'],
      canManageDomain: true,
    })

    const domain = track(
      mount(PromptAssetCenter, {
        props: { template: makePromptTemplate('DOMAIN'), loading: false },
        global: { plugins: [pinia] },
      }),
    )
    const domainButtons = buttonLabels(domain)
    expect(domainButtons).toEqual(expect.arrayContaining(['跨团队引用', '引用明细']))
    expect(domainButtons).not.toContain('沙盒试用')
    expect(domainButtons).not.toContain('发布新版本')
    expect(domainButtons).not.toContain('复制到本团队')
    expect(domainButtons).not.toContain('编辑')
    expect(domainButtons).not.toContain('删除')
    expect(domainButtons).not.toContain('下线停用')
    expect(domainButtons.some((label) => label.includes('回滚到此版本'))).toBe(false)
    expect(domain.emitted('create-version')).toBeUndefined()
    expect(domain.emitted('edit-meta')).toBeUndefined()
    expect(domain.emitted('delete')).toBeUndefined()
    await findButton(domain, '跨团队引用')!.trigger('click')
    expect(domain.emitted('impact')).toHaveLength(1)

    const stage = track(
      mount(PromptAssetCenter, {
        props: {
          template: makePromptTemplate('STAGE', {
            forked_from_id: 5,
            upstream_updated: true,
            upstream_version: 3,
          }),
          loading: false,
        },
        global: { plugins: [pinia] },
      }),
    )
    const stageButtons = buttonLabels(stage)
    expect(stageButtons).not.toContain('沙盒试用')
    expect(stageButtons).not.toContain('共享到项目')
    expect(stageButtons).not.toContain('申请项目共享')
    expect(stageButtons).not.toContain('发布新版本')
    expect(stageButtons).not.toContain('同步更新（有新版）')
    expect(stageButtons).not.toContain('编辑')
    expect(stageButtons).not.toContain('删除')
    expect(stageButtons.some((label) => label.includes('回滚到此版本'))).toBe(false)

    const promptsView = await mountPromptsView(pinia, makePromptTemplate('DOMAIN'))
    expect(findButton(promptsView, '新建模板')).toBeUndefined()
    expect(findButton(promptsView, '待共享候选')).toBeUndefined()
    expect(findButton(promptsView, '编辑')).toBeUndefined()
    expect(findButton(promptsView, '删除')).toBeUndefined()
    expect(findButton(promptsView, '发布新版本')).toBeUndefined()
    expect(mocks.api.prompts.create).not.toHaveBeenCalled()
  })

  it('DOMAIN 维护者有 prompt:write 无 prompt:rollback：写按钮开放但回滚隐藏；候选采纳需二次确认', async () => {
    const { pinia } = setupPromptRole({
      projectPermissions: ['prompt:write', 'prompt:read'],
      domainPermissions: ['domain:asset_write'],
      canManageDomain: false,
    })

    const domain = track(
      mount(PromptAssetCenter, {
        props: { template: makePromptTemplate('DOMAIN'), loading: false },
        global: { plugins: [pinia] },
      }),
    )
    const domainButtons = buttonLabels(domain)
    expect(domainButtons).toEqual(
      expect.arrayContaining([
        '沙盒试用',
        '发布新版本',
        '复制到本团队',
        '编辑',
        '删除',
        '下线停用',
        '用此版本试用',
      ]),
    )
    expect(domainButtons.some((label) => label.includes('回滚到此版本'))).toBe(false)
    await findButton(domain, '编辑')!.trigger('click')
    expect(domain.emitted('edit-meta')).toHaveLength(1)
    expect(domain.emitted('rollback')).toBeUndefined()

    const candidate = {
      id: 77,
      code: 'CAND-77',
      name: '候选模板',
      description: '',
      template_type: 'USER_SIMULATOR',
      project_stage: 'QA',
      project_code: 'ask-bill-qa',
      project_name: 'QA',
      current_version: 1,
      ref_count: 0,
      is_builtin: false,
      is_active: true,
      scope_type: 'STAGE',
      project_id: 2,
      domain_id: 1,
      created_at: '2026-12-12T00:00:00',
      updated_at: '2026-12-12T00:00:00',
    }
    mocks.api.prompts.domainCandidates.mockResolvedValue([candidate])
    const promptsView = await mountPromptsView(pinia, makePromptTemplate('DOMAIN'))
    expect(findButton(promptsView, '新建模板')).toBeTruthy()
    const candidateEntry = findButton(promptsView, '待共享候选')
    expect(candidateEntry).toBeTruthy()
    await candidateEntry!.trigger('click')
    await flushPromises()
    const adoptButton = findButton(promptsView, '共享到项目')
    expect(adoptButton).toBeTruthy()

    // 取消确认时不得发布，确认后才调用后端。
    await adoptButton!.trigger('click')
    expect(confirmState().open).toBe(true)
    expect(confirmState().title).toBe('共享到项目')
    expect(mocks.api.prompts.publishToDomain).not.toHaveBeenCalled()
    settleConfirm(false)
    await flushPromises()
    expect(mocks.api.prompts.publishToDomain).not.toHaveBeenCalled()

    await findButton(promptsView, '共享到项目')!.trigger('click')
    expect(confirmState().open).toBe(true)
    settleConfirm(true)
    await flushPromises()
    expect(mocks.api.prompts.publishToDomain).toHaveBeenCalledWith(77, {
      overwrite_existing: true,
    })
  })

  it('仅持 prompt:rollback 的 DOMAIN 维护者可见并可执行回滚（无需 prompt:write），取消不调用 API', async () => {
    const { pinia } = setupPromptRole({
      projectPermissions: ['prompt:rollback', 'prompt:read'],
      domainPermissions: ['domain:asset_write'],
      canManageDomain: true,
    })

    const domain = track(
      mount(PromptAssetCenter, {
        props: { template: makePromptTemplate('DOMAIN'), loading: false },
        global: { plugins: [pinia] },
      }),
    )
    const domainButtons = buttonLabels(domain)
    expect(domainButtons).toContain('回滚到此版本')
    expect(domainButtons).not.toContain('发布新版本')
    expect(domainButtons).not.toContain('编辑')
    expect(domainButtons).not.toContain('删除')
    expect(domainButtons).not.toContain('沙盒试用')
    expect(domainButtons).not.toContain('复制到本团队')
    await findButton(domain, '回滚到此版本')!.trigger('click')
    expect(domain.emitted('rollback')).toEqual([[1]])

    const promptsView = await mountPromptsView(pinia, makePromptTemplate('DOMAIN'))
    expect(findButton(promptsView, '新建模板')).toBeUndefined()
    expect(findButton(promptsView, '待共享候选')).toBeUndefined()
    expect(findButton(promptsView, '编辑')).toBeUndefined()
    expect(findButton(promptsView, '沙盒试用')).toBeUndefined()
    const rollbackButton = findButton(promptsView, '回滚到此版本')
    expect(rollbackButton).toBeTruthy()

    await rollbackButton!.trigger('click')
    await nextTick()
    expect(confirmState().open).toBe(true)
    expect(confirmState().title).toBe('回滚模板版本')
    expect(confirmState().message).toContain('v1')
    expect(mocks.api.prompts.rollback).not.toHaveBeenCalled()
    settleConfirm(false)
    await flushPromises()
    expect(mocks.api.prompts.rollback).not.toHaveBeenCalled()

    await findButton(promptsView, '回滚到此版本')!.trigger('click')
    await nextTick()
    expect(confirmState().open).toBe(true)
    settleConfirm(true)
    await flushPromises()
    expect(mocks.api.prompts.rollback).toHaveBeenCalledWith(
      9,
      expect.objectContaining({
        target_version: 1,
        changelog: expect.stringContaining('回滚至 v1'),
      }),
    )
    expect(promptsView.text()).toContain('v3')
  })

  it('STAGE 只读 VIEWER：仅展示只读入口，引用分析可用，所有写/共享/回滚按钮与动作均被隐藏', async () => {
    const { pinia } = setupPromptRole({
      projectPermissions: ['prompt:read'],
      domainPermissions: [],
      canManageDomain: false,
    })

    const stage = track(
      mount(PromptAssetCenter, {
        props: {
          template: makePromptTemplate('STAGE', {
            forked_from_id: 5,
            upstream_updated: true,
            upstream_version: 3,
          }),
          loading: false,
        },
        global: { plugins: [pinia] },
      }),
    )
    const buttons = buttonLabels(stage)
    expect(buttons).toEqual(expect.arrayContaining(['跨团队引用', '引用明细']))
    expect(buttons).not.toContain('沙盒试用')
    expect(buttons).not.toContain('用此版本试用')
    expect(buttons).not.toContain('发布新版本')
    expect(buttons).not.toContain('同步更新（有新版）')
    expect(buttons).not.toContain('共享到项目')
    expect(buttons).not.toContain('申请项目共享')
    expect(buttons).not.toContain('复制到本团队')
    expect(buttons).not.toContain('编辑')
    expect(buttons).not.toContain('删除')
    expect(buttons).not.toContain('下线停用')
    expect(buttons.some((label) => label.includes('回滚到此版本'))).toBe(false)
    expect(buttons).not.toContain('共享到平台')
    expect(stage.emitted('create-version')).toBeUndefined()

    await findButton(stage, '跨团队引用')!.trigger('click')
    expect(stage.emitted('impact')).toHaveLength(1)

    const promptsView = await mountPromptsView(
      pinia,
      makePromptTemplate('STAGE', {
        forked_from_id: 5,
        upstream_updated: true,
        upstream_version: 3,
      }),
    )
    expect(findButton(promptsView, '新建模板')).toBeUndefined()
    expect(findButton(promptsView, '待共享候选')).toBeUndefined()
    expect(findButton(promptsView, '共享到项目')).toBeUndefined()
    expect(findButton(promptsView, '申请项目共享')).toBeUndefined()
    expect(findButton(promptsView, '编辑')).toBeUndefined()
    expect(findButton(promptsView, '删除')).toBeUndefined()
    const viewUsage = findButton(promptsView, '引用明细')
    expect(viewUsage).toBeTruthy()
    await viewUsage!.trigger('click')
    await flushPromises()
    expect(mocks.api.prompts.usage).toHaveBeenCalledWith(9)
    expect(mocks.api.prompts.update).not.toHaveBeenCalled()
    expect(mocks.api.prompts.remove).not.toHaveBeenCalled()
    expect(mocks.api.prompts.createVersion).not.toHaveBeenCalled()
    expect(mocks.api.prompts.rollback).not.toHaveBeenCalled()
  })
})

// ---------------------------------------------------------------------------
// 3. CaseExplorerSidebar / CaseWorkbenchView 空值桶 + MULTI_SELECT 分面
// ---------------------------------------------------------------------------
describe('空值桶与 MULTI_SELECT 分面切换/清空', () => {
  it('CaseExplorerSidebar 将未设置/MULTI_SELECT JSON 数组归一为同一选中态并支持再次点击取消', async () => {
    const wrapper = track(
      mount(CaseExplorerSidebar, {
        props: {
          visible: true,
          facetField: 'custom:audience',
          facetFieldType: 'MULTI_SELECT',
          facetLabel: '适用人群',
          facetOptions: [
            { value: '企业', label: '企业' },
            { value: '个人', label: '个人' },
          ],
          items: [
            { value: '["企业"]', count: 2 },
            { value: '["企业", "个人"]', count: 1 },
            { value: '未设置', count: 3 },
          ],
          tags: [],
          activeFacetValue: '__EMPTY__',
          activeTag: '',
          total: 6,
          showTags: false,
        },
      }),
    )

    const emptyRow = sidebarRow(wrapper, '未设置')!
    expect(emptyRow).toBeTruthy()
    expect(emptyRow.classes()).toContain('is-active')
    expect(sidebarRow(wrapper, '企业')!.classes()).not.toContain('is-active')
    expect(sidebarRow(wrapper, '企业、个人')!.classes()).not.toContain('is-active')

    await emptyRow.trigger('click')
    expect(wrapper.emitted('select-facet')?.at(-1)).toEqual([''])

    await sidebarRow(wrapper, '企业、个人')!.trigger('click')
    expect(wrapper.emitted('select-facet')?.at(-1)).toEqual(['["企业", "个人"]'])

    await wrapper.setProps({ activeFacetValue: '["企业","个人"]' })
    const multiRow = sidebarRow(wrapper, '企业、个人')!
    expect(multiRow.classes()).toContain('is-active')
    expect(sidebarRow(wrapper, '未设置')!.classes()).not.toContain('is-active')
    await multiRow.trigger('click')
    expect(wrapper.emitted('select-facet')?.at(-1)).toEqual([''])

    // 运行态单值 '企业' 与聚合桶 JSON 数组 '["企业"]' 必须视为同一选中态。
    await wrapper.setProps({ activeFacetValue: '企业' })
    const singleRow = sidebarRow(wrapper, '企业')!
    expect(singleRow.classes()).toContain('is-active')
    expect(multiRow.classes()).not.toContain('is-active')
    await singleRow.trigger('click')
    expect(wrapper.emitted('select-facet')?.at(-1)).toEqual([''])
  })

  it('CaseWorkbenchView MULTI_SELECT 空值桶/数组桶点击写入正确请求参数、active 匹配并可取消', async () => {
    const field: CaseFieldDefinition = {
      id: 21,
      key: 'audience',
      label: '适用人群',
      field_type: 'MULTI_SELECT',
      options: [
        { value: '企业', label: '企业' },
        { value: '个人', label: '个人' },
      ],
      required: false,
      default_value: null,
      applies_to: 'ALL',
      show_in_list: true,
      sort_order: 1,
      is_system: false,
    }
    const { wrapper } = await mountCaseWorkbench({
      facetField: 'custom:audience',
      fields: [field],
      facets: {
        facet_field: 'custom:audience',
        items: [
          { value: '["企业"]', count: 2 },
          { value: '["企业","个人"]', count: 1 },
          { value: '未设置', count: 3 },
        ],
        tags: [],
        total: 6,
      },
    })
    expect(mocks.api.cases.list).toHaveBeenCalled()
    expect(mocks.api.cases.list.mock.calls[0][0].custom_filters).toBeUndefined()

    mocks.api.cases.list.mockClear()
    const emptyRow = sidebarRow(wrapper, '未设置')!
    expect(emptyRow).toBeTruthy()
    await emptyRow.trigger('click')
    await flushPromises()
    expect(mocks.api.cases.list).toHaveBeenCalledTimes(1)
    expect(mocks.api.cases.list.mock.calls.at(-1)![0].custom_filters).toBe(
      '{"audience":"__EMPTY__"}',
    )
    expect(sidebarRow(wrapper, '未设置')!.classes()).toContain('is-active')

    // 再次点击空值桶：清除 custom_filters，且不得残留字面量“未设置”。
    await sidebarRow(wrapper, '未设置')!.trigger('click')
    await flushPromises()
    expect(mocks.api.cases.list).toHaveBeenCalledTimes(2)
    const clearedQuery = mocks.api.cases.list.mock.calls.at(-1)![0]
    expect(clearedQuery.custom_filters).toBeUndefined()
    expect(clearedQuery.custom_filters).not.toBe('{"audience":"未设置"}')
    expect(sidebarRow(wrapper, '未设置')!.classes()).not.toContain('is-active')

    // 多值数组桶：提交 JSON 数组，再次点击清空。
    mocks.api.cases.list.mockClear()
    await sidebarRow(wrapper, '企业、个人')!.trigger('click')
    await flushPromises()
    expect(mocks.api.cases.list).toHaveBeenCalledTimes(1)
    expect(mocks.api.cases.list.mock.calls.at(-1)![0].custom_filters).toBe(
      '{"audience":["企业","个人"]}',
    )
    expect(sidebarRow(wrapper, '企业、个人')!.classes()).toContain('is-active')
    await sidebarRow(wrapper, '企业、个人')!.trigger('click')
    await flushPromises()
    expect(mocks.api.cases.list).toHaveBeenCalledTimes(2)
    expect(mocks.api.cases.list.mock.calls.at(-1)![0].custom_filters).toBeUndefined()
    expect(sidebarRow(wrapper, '企业、个人')!.classes()).not.toContain('is-active')

    // 单值桶仍以数组语义提交（MULTI_SELECT）。
    mocks.api.cases.list.mockClear()
    await sidebarRow(wrapper, '企业')!.trigger('click')
    await flushPromises()
    expect(mocks.api.cases.list.mock.calls.at(-1)![0].custom_filters).toBe(
      '{"audience":["企业"]}',
    )
    expect(sidebarRow(wrapper, '企业')!.classes()).toContain('is-active')
    await sidebarRow(wrapper, '企业')!.trigger('click')
    await flushPromises()
    expect(mocks.api.cases.list.mock.calls.at(-1)![0].custom_filters).toBeUndefined()
  })

  it('CaseWorkbenchView owner 未分配桶使用 __EMPTY__ 哨兵查询、选中态匹配且可取消', async () => {
    const { wrapper } = await mountCaseWorkbench({
      facetField: 'owner',
      facets: {
        facet_field: 'owner',
        items: [
          { value: '未分配', count: 2 },
          { value: 'alice', count: 4 },
        ],
        tags: [],
        total: 6,
      },
    })
    mocks.api.cases.list.mockClear()
    const emptyRow = sidebarRow(wrapper, '未分配')!
    expect(emptyRow).toBeTruthy()
    await emptyRow.trigger('click')
    await flushPromises()
    const ownerQuery = mocks.api.cases.list.mock.calls.at(-1)![0]
    expect(ownerQuery.owner).toBe('__EMPTY__')
    expect(ownerQuery.owner).not.toBe('未分配')
    expect(sidebarRow(wrapper, '未分配')!.classes()).toContain('is-active')

    await sidebarRow(wrapper, '未分配')!.trigger('click')
    await flushPromises()
    const cleared = mocks.api.cases.list.mock.calls.at(-1)![0]
    expect(cleared.owner).toBeUndefined()
    expect(sidebarRow(wrapper, '未分配')!.classes()).not.toContain('is-active')
  })
})

// ---------------------------------------------------------------------------
// 4. TaskProcessingView 交互及 TraceView 聚类上下文往返
// ---------------------------------------------------------------------------
describe('TaskProcessingView 交互补充与 TraceView 聚类往返', () => {
  it('clearTagFilter 同时清除 tag/tag_unset 与 cluster_*，新请求不含 tag 且保留其余筛选', async () => {
    const { wrapper, router } = await mountProcessing(
      '/p/demo/tasks/1?tab=processing&triage_view=table&triage_scope=actionable&triage_tag=支付&triage_tag_unset=1&triage_issue_type=SYSTEM&triage_issue_type_unset=1&triage_error_code=ENV&triage_range=7d&triage_env_id=0&cluster_tasks=5&cluster_failures=30&cluster_task_ids=1,2',
    )
    expect(wrapper.text()).toContain('跨 5 个任务')
    expect(mocks.api.tasks.triageItems.mock.calls[0][1]).toMatchObject({
      tag: '支付',
      tag_unset: true,
      issue_type: 'SYSTEM',
      issue_type_unset: true,
      error_code: 'ENV',
      range: '7d',
      environment_id: 0,
    })

    mocks.api.tasks.triageItems.mockClear()
    const clearTag = wrapper.find('button[aria-label*="清除标签筛选"]')
    expect(clearTag.exists()).toBe(true)
    await clearTag.trigger('click')
    await flushPromises()

    expect(mocks.api.tasks.triageItems).toHaveBeenCalled()
    const nextQuery = mocks.api.tasks.triageItems.mock.calls.at(-1)![1]
    expect(nextQuery.tag).toBeUndefined()
    expect(nextQuery.tag_unset).toBeUndefined()
    // 其他筛选维度必须保留，且 clusters 上下文清空。
    expect(nextQuery.issue_type).toBe('SYSTEM')
    expect(nextQuery.issue_type_unset).toBe(true)
    expect(nextQuery.error_code).toBe('ENV')
    expect(nextQuery.range).toBe('7d')
    expect(nextQuery.environment_id).toBe(0)

    const query = router.currentRoute.value.query
    expect(query.triage_tag).toBeUndefined()
    expect(query.triage_tag_unset).toBeUndefined()
    expect(query.cluster_tasks).toBeUndefined()
    expect(query.cluster_failures).toBeUndefined()
    expect(query.cluster_task_ids).toBeUndefined()
    expect(query.triage_issue_type).toBe('SYSTEM')
    expect(query.triage_issue_type_unset).toBe('1')
    expect(query.triage_error_code).toBe('ENV')
    expect(query.triage_range).toBe('7d')
    expect(query.triage_env_id).toBe('0')
    expect(wrapper.text()).not.toContain('跨 5 个任务')
    expect(wrapper.find('button[aria-label*="清除标签筛选"]').exists()).toBe(false)
    expect(wrapper.find('button[aria-label*="清除错误码筛选"]').exists()).toBe(true)
  })

  it('openCluster 下钻空值聚类时写入 issue_type_unset/tag_unset 并重置旧筛选与聚类上下文', async () => {
    const emptyCluster = {
      key: 'NONE|',
      issue_type: '',
      tag: '',
      total: 2,
      open: 1,
      closed: 1,
      unassigned: 0,
      overdue: 0,
      owners: [],
    }
    mocks.api.tasks.triageClusters.mockResolvedValue([emptyCluster])
    const { wrapper, router } = await mountProcessing(
      '/p/demo/tasks/1?tab=processing&triage_view=clusters&triage_scope=queue&triage_issue_type=SYSTEM&triage_tag=支付&triage_error_code=ENV&triage_keyword=foo&triage_assignee=admin&triage_priority=P1&triage_mine=1&triage_stage=DONE&triage_range=7d&triage_env_id=0&cluster_tasks=5&cluster_failures=30&cluster_task_ids=1,2',
      { permissions: ['task:triage', 'execution:read'] },
    )
    expect(wrapper.text()).toContain('跨 5 个任务')
    const clusterCard = wrapper
      .findAll('button')
      .find((button) => button.text().includes('待定位') && button.text().includes('2'))
    expect(clusterCard).toBeTruthy()

    mocks.api.tasks.triageItems.mockClear()
    await clusterCard!.trigger('click')
    await flushPromises()

    expect(mocks.api.tasks.triageItems).toHaveBeenCalled()
    const params = mocks.api.tasks.triageItems.mock.calls.at(-1)![1]
    expect(params.scope).toBe('actionable')
    expect(params.issue_type).toBeUndefined()
    expect(params.issue_type_unset).toBe(true)
    expect(params.tag).toBeUndefined()
    expect(params.tag_unset).toBe(true)
    expect(params.error_code).toBeUndefined()
    expect(params.keyword).toBeUndefined()
    expect(params.assignee).toBeUndefined()
    expect(params.priority).toBeUndefined()
    expect(params.mine).toBe(false)
    expect(params.stage).toBeUndefined()
    expect(params.range).toBe('7d')
    expect(params.environment_id).toBe(0)

    const query = router.currentRoute.value.query
    expect(query.triage_view).toBe('table')
    expect(query.triage_scope).toBe('actionable')
    expect(query.triage_issue_type_unset).toBe('1')
    expect(query.triage_tag_unset).toBe('1')
    expect(query.triage_range).toBe('7d')
    expect(query.triage_env_id).toBe('0')
    expect(query.triage_issue_type).toBeUndefined()
    expect(query.triage_tag).toBeUndefined()
    expect(query.triage_error_code).toBeUndefined()
    expect(query.triage_keyword).toBeUndefined()
    expect(query.triage_assignee).toBeUndefined()
    expect(query.triage_priority).toBeUndefined()
    expect(query.triage_mine).toBeUndefined()
    expect(query.triage_stage).toBeUndefined()
    expect(query.cluster_tasks).toBeUndefined()
    expect(query.cluster_failures).toBeUndefined()
    expect(query.cluster_task_ids).toBeUndefined()
    expect(wrapper.text()).toContain('未打标签')
    expect(wrapper.text()).not.toContain('跨 5 个任务')
  })

  it('filterByAssignee 切换处理人时重置 mine、切到 actionable/table 并清除旧聚类，不重复加载摘要', async () => {
    const { wrapper, router } = await mountProcessing(
      '/p/demo/tasks/1?tab=processing&triage_view=people&triage_scope=queue&triage_assignee=bob&triage_mine=1&triage_stage=IN_PROGRESS&triage_tag=支付&cluster_tasks=5&cluster_failures=30&cluster_task_ids=1,2',
    )
    expect(wrapper.text()).toContain('跨 5 个任务')
    mocks.api.tasks.triageItems.mockClear()
    mocks.api.tasks.triageSummary.mockClear()
    mocks.api.tasks.triageAssignees.mockClear()

    const assigneeCard = wrapper.findAll('button').find((button) => button.text().includes('管理员'))
    expect(assigneeCard).toBeTruthy()
    await assigneeCard!.trigger('click')
    await flushPromises()

    expect(mocks.api.tasks.triageItems).toHaveBeenCalledTimes(1)
    const params = mocks.api.tasks.triageItems.mock.calls.at(-1)![1]
    expect(params.assignee).toBe('admin')
    expect(params.mine).toBe(false)
    expect(params.scope).toBe('actionable')
    // 其他维度沿用当前筛选（人员下钻只改变处理人与视图）。
    expect(params.tag).toBe('支付')
    expect(params.stage).toBe('IN_PROGRESS')
    // 仅重载列表，不重复拉摘要/处理人统计。
    expect(mocks.api.tasks.triageSummary).not.toHaveBeenCalled()
    expect(mocks.api.tasks.triageAssignees).not.toHaveBeenCalled()

    const query = router.currentRoute.value.query
    expect(query.triage_view).toBe('table')
    expect(query.triage_scope).toBe('actionable')
    expect(query.triage_assignee).toBe('admin')
    expect(query.triage_mine).toBeUndefined()
    expect(query.cluster_tasks).toBeUndefined()
    expect(query.cluster_failures).toBeUndefined()
    expect(query.cluster_task_ids).toBeUndefined()
    expect(wrapper.text()).not.toContain('跨 5 个任务')
  })

  it('openAssignUnassigned 透传 range + environment_id=0 并以 BALANCE 打开分派弹窗，确认后提交批量分配', async () => {
    const { wrapper } = await mountProcessing(
      '/p/demo/tasks/1?tab=processing&triage_view=people&triage_range=7d&triage_env_id=0',
    )
    mocks.api.tasks.triageItems.mockClear()
    mocks.api.tasks.triageItems.mockResolvedValueOnce({
      items: [items[0]],
      total: 1,
      page: 1,
      page_size: 200,
    })
    const unassignedCard = wrapper
      .findAll('button')
      .find((button) => button.text().includes('未分派') && button.text().includes('负责人缺失'))
    expect(unassignedCard).toBeTruthy()
    await unassignedCard!.trigger('click')
    await flushPromises()

    expect(mocks.api.tasks.triageItems).toHaveBeenCalledWith(
      1,
      expect.objectContaining({
        scope: 'actionable',
        stage: 'UNASSIGNED',
        assignee: 'unassigned',
        range: '7d',
        environment_id: 0,
        page: 1,
        page_size: 200,
      }),
    )
    expect(wrapper.text()).toContain('分配处理人')
    expect(wrapper.text()).toContain('共 1 条用例')
    expect(wrapper.text()).toContain('将在 1 位可用成员间均衡分配')
    const confirmButton = findButton(wrapper, '确认分配 1 条')
    expect(confirmButton).toBeTruthy()
    await confirmButton!.trigger('click')
    await flushPromises()
    expect(mocks.api.tasks.triageBulk).toHaveBeenCalledWith(1, {
      execution_ids: [11],
      action: 'assign',
      strategy: 'BALANCE',
      assignee: null,
      range: '7d',
      environment_id: 0,
    })
  })

  it('openAssignUnassigned 超过 5000 条时仅取前 25 页并提示具体总数，未知环境筛选不传 0', async () => {
    mocks.api.tasks.triageItems.mockImplementation(async (_taskId: number, params: any) => {
      const page = Number(params?.page || 1)
      return {
        items: Array.from({ length: 200 }, (_, index) => ({
          ...items[0],
          execution: {
            ...items[0].execution,
            id: (page - 1) * 200 + index + 1,
          },
        })),
        total: 5001,
        page,
        page_size: 200,
      }
    })
    const { wrapper } = await mountProcessing(
      '/p/demo/tasks/1?tab=processing&triage_view=table',
    )
    mocks.api.tasks.triageItems.mockClear()
    const assignButton = wrapper.findAll('button').find((item) => item.text().includes('分配未处理'))
    expect(assignButton).toBeTruthy()
    await assignButton!.trigger('click')
    await flushPromises()
    expect(mocks.api.tasks.triageItems).toHaveBeenCalledTimes(25)
    const firstParams = mocks.api.tasks.triageItems.mock.calls[0][1]
    expect(firstParams.range).toBeUndefined()
    expect(firstParams.environment_id).toBeUndefined()
    const toast = useToastStore()
    expect(
      toast.items.some(
        (item) => item.message.includes('共 5001 条') && item.message.includes('仅选中前 5000 条'),
      ),
    ).toBe(true)
  })

  it('无 task:triage 权限时不可见分配入口，点击未分派卡片不请求列表也不打开分派弹窗', async () => {
    const { wrapper } = await mountProcessing(
      '/p/demo/tasks/1?tab=processing&triage_view=people&triage_range=7d&triage_env_id=0',
      { permissions: ['execution:read'] },
    )
    expect(
      wrapper.findAll('button').some((item) => item.text().includes('分配未处理')),
    ).toBe(false)
    mocks.api.tasks.triageItems.mockClear()
    const unassignedCard = wrapper
      .findAll('button')
      .find((button) => button.text().includes('未分派') && button.text().includes('负责人缺失'))
    expect(unassignedCard).toBeTruthy()
    await unassignedCard!.trigger('click')
    await flushPromises()
    expect(mocks.api.tasks.triageItems).not.toHaveBeenCalled()
    expect(wrapper.text()).not.toContain('分配处理人')
  })

  it('openTrace → TraceView 往返保留 cluster 与 unset 上下文；无 cluster 重进清除旧缓存快照', async () => {
    sessionStorage.clear()
    const baseProcessing =
      '/p/demo/tasks/1?tab=processing&triage_view=table&triage_scope=actionable&triage_issue_type_unset=1&triage_tag_unset=1'
    const { wrapper: firstProcessing, router } = await mountProcessing(
      `${baseProcessing}&cluster_tasks=2&cluster_failures=4&cluster_task_ids=1,2`,
      { permissions: ['execution:read'] },
    )
    mocks.api.tasks.triageItems.mockClear()
    const traceButton = findButton(firstProcessing, 'Trace')
    expect(traceButton).toBeTruthy()
    await traceButton!.trigger('click')
    await flushPromises()
    await flushPromises()

    expect(router.currentRoute.value.name).toBe('trace')
    expect(router.currentRoute.value.query).toMatchObject({
      from: 'processing',
      eq_source: 'triage',
      cluster_tasks: '2',
      cluster_failures: '4',
      cluster_task_ids: '1,2',
      triage_issue_type_unset: '1',
      triage_tag_unset: '1',
      focus: '11',
    })
    firstProcessing.unmount()
    untrack(firstProcessing)

    const mountTrace = async () => {
      const pinia = createPinia()
      setActivePinia(pinia)
      const workspace = useWorkspaceStore()
      workspace.currentProject = {
        id: 7,
        code: 'demo',
        name: 'Demo',
        stage: 'QA',
        permissions: ['execution:read'],
      } as never
      const wrapper = track(
        mount(TraceView, {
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
      return wrapper
    }
    const readSnapshots = () =>
      Array.from({ length: sessionStorage.length }, (_, index) => sessionStorage.key(index))
        .map((key) => (key ? sessionStorage.getItem(key) : null))
        .filter((value): value is string =>
          Boolean(value && value.includes('"source":"triage"')),
        )
        .map((value) => JSON.parse(value) as { cluster?: Record<string, string> })

    const firstTrace = await mountTrace()
    const breadcrumb = useBreadcrumbStore()
    const firstTrail = breadcrumb.trail.find((item) => item.label === '任务视图')
    expect(firstTrail?.to).toBeTruthy()
    const firstBack = new URL(firstTrail!.to!, 'http://localhost').searchParams
    expect(firstBack.get('tab')).toBe('processing')
    expect(firstBack.get('cluster_tasks')).toBe('2')
    expect(firstBack.get('cluster_failures')).toBe('4')
    expect(firstBack.get('cluster_task_ids')).toBe('1,2')
    expect(firstBack.get('triage_issue_type_unset')).toBe('1')
    expect(firstBack.get('triage_tag_unset')).toBe('1')
    expect(readSnapshots().some((snap) => snap.cluster?.cluster_tasks === '2')).toBe(true)
    firstTrace.unmount()
    untrack(firstTrace)
    document.body.innerHTML = ''

    // 从无聚类上下文的任务视图重新进入同一执行：旧快照中的 cluster 必须被清除。
    await router.push(baseProcessing)
    await flushPromises()
    const pinia2 = createPinia()
    setActivePinia(pinia2)
    const workspace2 = useWorkspaceStore()
    workspace2.currentProject = {
      id: 7,
      code: 'demo',
      name: 'Demo',
      stage: 'QA',
      permissions: ['execution:read'],
    } as never
    const secondProcessing = track(
      mount(TaskProcessingView, {
        props: { task: taskFixture() },
        global: { plugins: [pinia2, router], stubs: { teleport: true } },
      }),
    )
    await flushPromises()
    const retraceButton = findButton(secondProcessing, 'Trace')
    expect(retraceButton).toBeTruthy()
    await retraceButton!.trigger('click')
    await flushPromises()
    await flushPromises()
    expect(router.currentRoute.value.name).toBe('trace')
    expect(router.currentRoute.value.query.cluster_tasks).toBeUndefined()
    expect(router.currentRoute.value.query.cluster_failures).toBeUndefined()
    expect(router.currentRoute.value.query.cluster_task_ids).toBeUndefined()
    expect(router.currentRoute.value.query.triage_issue_type_unset).toBe('1')
    expect(router.currentRoute.value.query.triage_tag_unset).toBe('1')
    secondProcessing.unmount()
    untrack(secondProcessing)

    await mountTrace()
    expect(readSnapshots().every((snap) => snap.cluster === undefined)).toBe(true)
    const secondBreadcrumb = useBreadcrumbStore()
    const secondTrail = secondBreadcrumb.trail.find((item) => item.label === '任务视图')
    expect(secondTrail?.to).toBeTruthy()
    const secondBack = new URL(secondTrail!.to!, 'http://localhost').searchParams
    expect(secondBack.get('cluster_tasks')).toBeNull()
    expect(secondBack.get('cluster_failures')).toBeNull()
    expect(secondBack.get('cluster_task_ids')).toBeNull()
    expect(secondBack.get('triage_issue_type_unset')).toBe('1')
    expect(secondBack.get('triage_tag_unset')).toBe('1')
  })
})
