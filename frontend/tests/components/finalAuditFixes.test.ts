import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { nextTick } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'

const mocks = vi.hoisted(() => {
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
  const clusters = [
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
  return {
    summary,
    items,
    assignees,
    clusters,
    tasks: {
      triageSummary: vi.fn(async () => summary),
      triageItems: vi.fn(async () => ({ items, total: items.length, page: 1, page_size: 50 })),
      triageAssignees: vi.fn(async () => assignees),
      triageClusters: vi.fn(async () => clusters),
      triageEvents: vi.fn(async () => []),
      triageUpdate: vi.fn(async () => items[0]),
      triageBulk: vi.fn(async () => ({ updated: 1, skipped: 0, message: 'ok' })),
      get: vi.fn(async () => ({
        id: 1,
        code: 'TASK-1',
        name: '演示任务',
        status: 'COMPLETED',
        total_cases: 2,
        fail_count: 2,
        error_count: 0,
        max_turns_count: 0,
      })),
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
    },
    models: {
      list: vi.fn(async () => ({ items: [], total: 0 })),
    },
    approvals: {
      pendingMap: vi.fn(async () => ({ items: {} })),
    },
  }
})

vi.mock('../../src/api', () => ({
  api: {
    tasks: mocks.tasks,
    executions: mocks.executions,
    prompts: mocks.prompts,
    models: mocks.models,
    approvals: mocks.approvals,
  },
}))

vi.mock('../../src/api/onboarding', () => ({
  onboardingApi: {
    assets: {
      impact: vi.fn(),
      syncUpstream: vi.fn(),
    },
    prompts: {
      domainCandidates: vi.fn(async () => ({ items: [] })),
      adoptCandidate: vi.fn(),
    },
    tokens: {
      scopes: vi.fn(async () => []),
      create: vi.fn(),
    },
  },
}))

import CaseExplorerSidebar from '../../src/views/cases/CaseExplorerSidebar.vue'
import CaseFieldDrawer from '../../src/views/cases/CaseFieldDrawer.vue'
import CaseViewSettingsDrawer from '../../src/views/cases/CaseViewSettingsDrawer.vue'
import PromptAssetCenter from '../../src/views/components/PromptAssetCenter.vue'
import TaskProcessingView from '../../src/views/components/TaskProcessingView.vue'
import TraceView from '../../src/views/TraceView.vue'
import PromptsView from '../../src/views/PromptsView.vue'
import { useAuthStore } from '../../src/stores/auth'
import { useWorkspaceStore } from '../../src/stores/workspace'
import { useBreadcrumbStore } from '../../src/stores/breadcrumb'
import { useToastStore } from '../../src/stores/toast'
import { router as appRouter } from '../../src/router'
import {
  applyFacetSelection,
  canonicalFacetToken,
  defaultWorkbenchConfig,
  emptyRuntimeFilters,
} from '../../src/utils/caseWorkbench'
import { DEFAULT_READONLY_SCOPES } from '../../src/utils/mcpToken'
import type {
  CaseFieldDefinition,
  CaseWorkbenchConfig,
  PromptTemplate,
} from '../../src/types'

const mounted: VueWrapper[] = []

function track<T extends VueWrapper>(wrapper: T): T {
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

function settingsProps(overrides: Record<string, unknown> = {}) {
  const config: CaseWorkbenchConfig = defaultWorkbenchConfig()
  return {
    modelValue: true,
    config,
    views: [],
    activeViewId: null,
    defaultViewId: null,
    dirty: false,
    canUpdate: true,
    columnCatalog: [
      {
        key: 'code',
        label: '用例编号',
        valueType: 'text' as const,
        filterControl: 'text' as const,
        supportsGrouping: false,
        supportsSorting: true,
        supportsFacet: false,
        supportsColumn: true,
        system: true,
        width: 132,
        defaultVisible: true,
        defaultPinned: true,
      },
    ],
    filterCatalog: [{ key: 'keyword', label: '关键词搜索', control: 'text' as const }],
    saving: false,
    ...overrides,
  }
}

function fieldDefinitions(): CaseFieldDefinition[] {
  return [
    {
      id: 7,
      key: 'business_line',
      label: '业务线',
      field_type: 'SELECT',
      options: [{ value: '账单中心', label: '账单中心' }],
      required: false,
      default_value: null,
      applies_to: 'ALL',
      show_in_list: true,
      sort_order: 1,
      is_system: false,
    },
  ]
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

beforeEach(() => {
  ensureMatchMedia()
  localStorage.clear()
  sessionStorage.clear()
  setActivePinia(createPinia())
  vi.clearAllMocks()
  mocks.tasks.triageSummary.mockResolvedValue(mocks.summary)
  mocks.tasks.triageItems.mockResolvedValue({
    items: mocks.items,
    total: mocks.items.length,
    page: 1,
    page_size: 50,
  })
  mocks.tasks.triageAssignees.mockResolvedValue(mocks.assignees)
  mocks.tasks.triageClusters.mockResolvedValue(mocks.clusters)
  mocks.tasks.triageEvents.mockResolvedValue([])
  mocks.tasks.triageUpdate.mockResolvedValue(mocks.items[0])
  mocks.tasks.triageBulk.mockResolvedValue({ updated: 1, skipped: 0, message: 'ok' })
  mocks.approvals.pendingMap.mockResolvedValue({ items: {} })
})

afterEach(() => {
  mounted.splice(0).reverse().forEach((wrapper) => wrapper.unmount())
  document.body.innerHTML = ''
  vi.useRealTimers()
})

describe('A5-02 空值分面桶 canonical token', () => {
  it('统一归一未设置/未分配/__EMPTY__ 并兼容 MULTI_SELECT JSON 数组', () => {
    expect(canonicalFacetToken('未设置')).toBe('__EMPTY__')
    expect(canonicalFacetToken('未分配')).toBe('__EMPTY__')
    expect(canonicalFacetToken('__EMPTY__')).toBe('__EMPTY__')
    expect(canonicalFacetToken('alice')).toBe('alice')
    expect(canonicalFacetToken('["A", "B"]', 'MULTI_SELECT')).toBe('["A","B"]')
    expect(canonicalFacetToken('["A"]', 'MULTI_SELECT')).toBe('A')
    expect(canonicalFacetToken('未设置', 'MULTI_SELECT')).toBe('__EMPTY__')

    expect(applyFacetSelection(emptyRuntimeFilters(), 'owner', '未分配').owner).toBe('__EMPTY__')
    expect(
      applyFacetSelection(emptyRuntimeFilters(), 'custom:business_line', '未设置').customFilters
        .business_line,
    ).toBe('__EMPTY__')
  })

  it('CaseExplorerSidebar owner 空值桶选中态匹配哨兵且再次点击清除', async () => {
    const wrapper = track(
      mount(CaseExplorerSidebar, {
        props: {
          visible: true,
          facetField: 'owner',
          facetLabel: '负责人',
          items: [
            { value: '未分配', count: 2 },
            { value: 'alice', count: 3 },
          ],
          tags: [],
          activeFacetValue: '__EMPTY__',
          activeTag: '',
          total: 5,
          showTags: false,
        },
      }),
    )
    const emptyRow = wrapper.findAll('.case-explorer-row').find((row) => row.text().includes('未分配'))
    expect(emptyRow).toBeTruthy()
    expect(emptyRow!.classes()).toContain('is-active')
    await emptyRow!.trigger('click')
    expect(wrapper.emitted('select-facet')?.at(-1)).toEqual([''])
  })

  it('CaseExplorerSidebar 自定义字段空值桶选中态匹配并再次点击清除', async () => {
    const wrapper = track(
      mount(CaseExplorerSidebar, {
        props: {
          visible: true,
          facetField: 'custom:business_line',
          facetFieldType: 'TEXT',
          facetLabel: '业务线',
          items: [
            { value: '未设置', count: 1 },
            { value: '账单中心', count: 4 },
          ],
          tags: [],
          activeFacetValue: '__EMPTY__',
          activeTag: '',
          total: 5,
          showTags: false,
        },
      }),
    )
    const emptyRow = wrapper.findAll('.case-explorer-row').find((row) => row.text().includes('未设置'))
    expect(emptyRow).toBeTruthy()
    expect(emptyRow!.classes()).toContain('is-active')
    await emptyRow!.trigger('click')
    expect(wrapper.emitted('select-facet')?.at(-1)).toEqual([''])
  })
})

describe('A5-01 双层抽屉焦点陷阱与 Esc 层级', () => {
  it('CaseFieldDrawer 具备 aria-modal、自身 Esc 关闭与焦点恢复', async () => {
    const trigger = document.createElement('button')
    trigger.textContent = '打开字段管理'
    document.body.appendChild(trigger)
    trigger.focus()
    expect(document.activeElement).toBe(trigger)

    const wrapper = mount(CaseFieldDrawer, {
      props: { fields: fieldDefinitions(), canUpdate: true },
      attachTo: document.body,
    })
    await nextTick()
    const dialog = wrapper.find('[role="dialog"]')
    expect(dialog.attributes('aria-modal')).toBe('true')
    expect(dialog.attributes('tabindex')).toBe('-1')
    expect(document.activeElement).toBe(dialog.element)

    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }))
    expect(wrapper.emitted('close')).toHaveLength(1)

    wrapper.unmount()
    mounted.splice(mounted.indexOf(wrapper), 1)
    expect(document.activeElement).toBe(trigger)
  })

  it('嵌套字段抽屉时 Esc 只关最上层，Tab 不拉回下层设置抽屉', async () => {
    const settings = track(
      mount(CaseViewSettingsDrawer, {
        props: settingsProps(),
        attachTo: document.body,
      }),
    )
    await nextTick()
    const field = track(
      mount(CaseFieldDrawer, {
        props: { fields: fieldDefinitions(), canUpdate: true },
        attachTo: document.body,
      }),
    )
    await nextTick()

    const fieldDialog = field.find('[role="dialog"]').element as HTMLElement
    const settingsDialog = settings.find('[role="dialog"]').element as HTMLElement
    const focusables = Array.from(
      fieldDialog.querySelectorAll<HTMLElement>(
        'button:not([disabled]), a[href], input:not([disabled]), select:not([disabled]), textarea:not([disabled])',
      ),
    )
    expect(focusables.length).toBeGreaterThan(1)
    const first = focusables[0]
    const last = focusables[focusables.length - 1]

    last.focus()
    expect(fieldDialog.contains(document.activeElement)).toBe(true)
    const tabEvent = new KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true })
    window.dispatchEvent(tabEvent)
    expect(tabEvent.defaultPrevented).toBe(true)
    expect(document.activeElement).toBe(first)
    expect(settingsDialog.contains(document.activeElement)).toBe(false)

    first.focus()
    const shiftTabEvent = new KeyboardEvent('keydown', {
      key: 'Tab',
      shiftKey: true,
      bubbles: true,
      cancelable: true,
    })
    window.dispatchEvent(shiftTabEvent)
    expect(shiftTabEvent.defaultPrevented).toBe(true)
    expect(document.activeElement).toBe(last)
    expect(settingsDialog.contains(document.activeElement)).toBe(false)

    const escEvent = new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true })
    window.dispatchEvent(escEvent)
    expect(escEvent.defaultPrevented).toBe(true)
    expect(field.emitted('close')).toHaveLength(1)
    expect(settings.emitted('minimize')).toBeUndefined()

    field.unmount()
    mounted.splice(mounted.indexOf(field), 1)
    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }))
    expect(settings.emitted('minimize')).toHaveLength(1)
  })
})

describe('A5-03 仅持 grader:run 的平台用户项目 ops 落地', () => {
  function setupRouterStores(permissions: string[], projectPermissions: string[] = []) {
    localStorage.setItem('agent_eval_token', 'jwt-token')
    const pinia = createPinia()
    setActivePinia(pinia)
    const auth = useAuthStore()
    auth.user = {
      id: 1,
      username: 'platform_grader',
      display_name: '平台判分员',
      roles: ['PLATFORM_MEMBER'],
      permissions,
      must_change_password: false,
    } as never
    auth.loaded = true
    const workspace = useWorkspaceStore()
    const project = {
      id: 7,
      code: 'demo',
      name: 'Demo',
      domain_id: 1,
      stage: 'DEV',
      permissions: projectPermissions,
      can_manage_domain: false,
    }
    workspace.domains = [
      {
        domain: { id: 1, code: 'demo-domain', name: 'Demo 域' },
        domain_role: null,
        domain_permissions: [],
        projects: [project],
      },
    ] as never
    workspace.currentProject = project as never
    workspace.loaded = true
    return pinia
  }

  it('从 / 落地到 /p/:code/ops 不再 403，/admin/ops 也可达', async () => {
    const pinia = setupRouterStores(['grader:run'])
    await appRouter.push('/login')
    await appRouter.push('/')
    await flushPromises()
    expect(appRouter.currentRoute.value.name).toBe('ops')
    expect(appRouter.currentRoute.value.path).toBe('/p/demo/ops')

    await appRouter.push('/login')
    await appRouter.push('/admin/ops')
    await flushPromises()
    expect(appRouter.currentRoute.value.name).toBe('admin-ops')
    expect(pinia).toBeTruthy()
  })

  it('既无项目权限也无平台权限的用户访问 /p/:code/ops 仍被 403', async () => {
    setupRouterStores([])
    await appRouter.push('/login')
    await appRouter.push('/p/demo/ops')
    await flushPromises()
    expect(appRouter.currentRoute.value.name).toBe('forbidden')
  })
})

describe('A5-06 DOMAIN/STAGE Prompt 双门控', () => {
  function setupDomainMaintainer(projectPermissions: string[]) {
    const pinia = createPinia()
    setActivePinia(pinia)
    const auth = useAuthStore()
    auth.user = {
      id: 2,
      username: 'domain_qa_lead',
      display_name: '域 QA 负责人',
      roles: ['PLATFORM_MEMBER'],
      permissions: ['prompt:write'],
      must_change_password: false,
    } as never
    const workspace = useWorkspaceStore()
    const project = {
      id: 1,
      code: 'ask-bill-dev',
      name: 'DEV',
      stage: 'DEV',
      domain_id: 1,
      permissions: projectPermissions,
      can_manage_domain: true,
    }
    workspace.domains = [
      {
        domain: { id: 1, code: 'ask-bill', name: '问账' },
        domain_role: 'DOMAIN_QA_LEAD',
        domain_permissions: ['domain:asset_write'],
        projects: [project],
      },
    ] as never
    workspace.currentProject = project as never
    return pinia
  }

  it('DOMAIN_QA_LEAD 在 DEV VIEWER 阶段项目看不到 DOMAIN 写按钮与 STAGE 共享按钮', () => {
    const pinia = setupDomainMaintainer(['dashboard:read', 'case:read', 'prompt:read'])
    const domain = track(
      mount(PromptAssetCenter, {
        props: { template: makePromptTemplate('DOMAIN'), loading: false },
        global: { plugins: [pinia] },
      }),
    )
    const domainButtons = domain.findAll('button').map((item) => item.text().trim())
    expect(domainButtons).toContain('跨团队引用')
    expect(domainButtons).toContain('引用明细')
    expect(domainButtons).not.toContain('发布新版本')
    expect(domainButtons).not.toContain('编辑')
    expect(domainButtons).not.toContain('删除')
    expect(domainButtons).not.toContain('下线停用')
    expect(domainButtons.some((label) => label.includes('回滚到此版本'))).toBe(false)

    const stage = track(
      mount(PromptAssetCenter, {
        props: { template: makePromptTemplate('STAGE'), loading: false },
        global: { plugins: [pinia] },
      }),
    )
    const stageButtons = stage.findAll('button').map((item) => item.text().trim())
    expect(stageButtons).not.toContain('共享到项目')
    expect(stageButtons).not.toContain('申请项目共享')
    expect(stageButtons).not.toContain('发布新版本')
    expect(stageButtons).not.toContain('编辑')
  })

  it('同时具备 canPublishDomain 与 prompt:write 时显示写按钮/共享按钮，回滚仍要求 prompt:rollback', () => {
    const pinia = setupDomainMaintainer(['prompt:write', 'prompt:read'])
    const domain = track(
      mount(PromptAssetCenter, {
        props: { template: makePromptTemplate('DOMAIN'), loading: false },
        global: { plugins: [pinia] },
      }),
    )
    const domainButtons = domain.findAll('button').map((item) => item.text().trim())
    expect(domainButtons).toContain('发布新版本')
    expect(domainButtons).toContain('编辑')
    expect(domainButtons).toContain('删除')
    expect(domainButtons.some((label) => label.includes('回滚到此版本'))).toBe(false)

    const stage = track(
      mount(PromptAssetCenter, {
        props: { template: makePromptTemplate('STAGE'), loading: false },
        global: { plugins: [pinia] },
      }),
    )
    const stageButtons = stage.findAll('button').map((item) => item.text().trim())
    expect(stageButtons).toContain('共享到项目')

    const workspace = useWorkspaceStore()
    workspace.currentProject = {
      ...(workspace.currentProject as never),
      permissions: ['prompt:write', 'prompt:rollback', 'prompt:read'],
    } as never
    const rollback = track(
      mount(PromptAssetCenter, {
        props: { template: makePromptTemplate('DOMAIN'), loading: false },
        global: { plugins: [pinia] },
      }),
    )
    expect(
      rollback.findAll('button').some((item) => item.text().includes('回滚到此版本')),
    ).toBe(true)
  })

  it('R1-12 仅持 prompt:rollback 的 DOMAIN 维护者可见回滚按钮（无需 prompt:write）', () => {
    const pinia = setupDomainMaintainer(['prompt:rollback', 'prompt:read'])
    const domain = track(
      mount(PromptAssetCenter, {
        props: { template: makePromptTemplate('DOMAIN'), loading: false },
        global: { plugins: [pinia] },
      }),
    )
    const buttons = domain.findAll('button').map((item) => item.text())
    expect(buttons.some((label) => label.includes('回滚到此版本'))).toBe(true)
  })

  it('R2-04 只读成员不可见“同步更新”，持有 prompt:write 才显示', () => {
    const pinia = setupDomainMaintainer(['prompt:read'])
    const readonly = track(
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
    expect(
      readonly.findAll('button').some((item) => item.text().includes('同步更新')),
    ).toBe(false)

    const workspace = useWorkspaceStore()
    workspace.currentProject = {
      ...(workspace.currentProject as never),
      permissions: ['prompt:write', 'prompt:read'],
    } as never
    const writable = track(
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
    expect(
      writable.findAll('button').some((item) => item.text().includes('同步更新')),
    ).toBe(true)
  })
})

describe('A4-05 前端 PAT 预设只读 scopes 补齐 stats:read', () => {
  it('DEFAULT_READONLY_SCOPES 包含 stats:read 且均为只读权限', () => {
    expect(DEFAULT_READONLY_SCOPES).toContain('stats:read')
    for (const scope of DEFAULT_READONLY_SCOPES) {
      expect(scope.endsWith(':read')).toBe(true)
    }
  })
})

describe('A5-04 / A5-05 TaskProcessingView 聚类上下文清理与 Trace 往返', () => {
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

  it('openCluster 清除旧 BatchFailure cluster_* 上下文并隐藏横幅', async () => {
    const router = taskRouter()
    await router.push(
      '/p/demo/tasks/1?tab=processing&triage_view=clusters&cluster_tasks=5&cluster_failures=30&cluster_task_ids=1,2',
    )
    await router.isReady()
    const pinia = createPinia()
    setActivePinia(pinia)
    const wrapper = track(
      mount(TaskProcessingView, {
        props: { task: taskFixture() },
        global: { plugins: [pinia, router], stubs: { teleport: true } },
      }),
    )
    await flushPromises()
    expect(wrapper.text()).toContain('跨 5 个任务')

    const clusterCard = wrapper
      .findAll('button')
      .find((item) => item.text().includes('支付') && item.text().includes('12'))
    expect(clusterCard).toBeTruthy()
    await clusterCard!.trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.query.cluster_tasks).toBeUndefined()
    expect(router.currentRoute.value.query.cluster_failures).toBeUndefined()
    expect(router.currentRoute.value.query.cluster_task_ids).toBeUndefined()
    expect(router.currentRoute.value.query.triage_view).toBe('table')
    expect(wrapper.text()).not.toContain('跨 5 个任务')
  })

  it('filterByAssignee 同样清除旧 cluster_* 上下文', async () => {
    const router = taskRouter()
    await router.push(
      '/p/demo/tasks/1?tab=processing&triage_view=people&cluster_tasks=5&cluster_failures=30&cluster_task_ids=1,2',
    )
    await router.isReady()
    const pinia = createPinia()
    setActivePinia(pinia)
    const wrapper = track(
      mount(TaskProcessingView, {
        props: { task: taskFixture() },
        global: { plugins: [pinia, router], stubs: { teleport: true } },
      }),
    )
    await flushPromises()
    expect(wrapper.text()).toContain('跨 5 个任务')
    const assigneeCard = wrapper.findAll('button').find((item) => item.text().includes('管理员'))
    expect(assigneeCard).toBeTruthy()
    await assigneeCard!.trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.query.cluster_tasks).toBeUndefined()
    expect(router.currentRoute.value.query.triage_assignee).toBe('admin')
    expect(wrapper.text()).not.toContain('跨 5 个任务')
  })

  it('openTrace 跳转 query 与队列快照保留 cluster_* 上下文', async () => {
    const router = taskRouter()
    await router.push(
      '/p/demo/tasks/1?tab=processing&triage_view=table&triage_issue_type=SYSTEM&cluster_tasks=5&cluster_failures=30&cluster_task_ids=1,2',
    )
    await router.isReady()
    const pinia = createPinia()
    setActivePinia(pinia)
    const workspace = useWorkspaceStore()
    workspace.currentProject = {
      id: 7,
      code: 'demo',
      name: 'Demo',
      permissions: ['execution:read'],
    } as never
    const wrapper = track(
      mount(TaskProcessingView, {
        props: { task: taskFixture() },
        global: { plugins: [pinia, router], stubs: { teleport: true } },
      }),
    )
    await flushPromises()
    const traceButton = wrapper.findAll('button').find((item) => item.text().trim() === 'Trace')
    expect(traceButton).toBeTruthy()
    await traceButton!.trigger('click')
    await flushPromises()

    expect(router.currentRoute.value.name).toBe('trace')
    expect(router.currentRoute.value.query).toMatchObject({
      from: 'processing',
      eq_source: 'triage',
      cluster_tasks: '5',
      cluster_failures: '30',
      cluster_task_ids: '1,2',
      focus: '11',
    })

    const snapshots = Array.from({ length: sessionStorage.length }, (_, index) =>
      sessionStorage.key(index),
    )
      .map((key) => (key ? sessionStorage.getItem(key) : null))
      .filter((value): value is string => Boolean(value && value.includes('"source":"triage"')))
      .map((value) => JSON.parse(value) as { cluster?: Record<string, string> })
    expect(snapshots.length).toBeGreaterThan(0)
    expect(snapshots[0].cluster).toMatchObject({
      cluster_tasks: '5',
      cluster_failures: '30',
      cluster_task_ids: '1,2',
    })
  })

  it('TraceView taskBackQuery 与地址栏保留 cluster_*，应用内返回与浏览器后退一致', async () => {
    const router = taskRouter()
    await router.push(
      '/p/demo/traces/11?execution=11&from=processing&eq_source=triage&eq_task=1&triage_view=table&triage_page=1&triage_size=50&triage_scope=actionable&triage_issue_type=SYSTEM&triage_tag=%E6%94%AF%E4%BB%98&focus=11&cluster_tasks=5&cluster_failures=30&cluster_task_ids=1,2',
    )
    await router.isReady()
    const pinia = createPinia()
    setActivePinia(pinia)
    const workspace = useWorkspaceStore()
    workspace.currentProject = {
      id: 7,
      code: 'demo',
      name: 'Demo',
      permissions: ['execution:read'],
    } as never
    mocks.executions.get.mockResolvedValue({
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
    })
    mocks.tasks.get.mockResolvedValue({
      id: 1,
      code: 'TASK-1',
      name: '演示任务',
      status: 'COMPLETED',
    })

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

    const breadcrumb = useBreadcrumbStore()
    const taskTrail = breadcrumb.trail.find((item) => item.label === '任务视图')
    expect(taskTrail?.to).toBeTruthy()
    const backParams = new URL(taskTrail!.to!, 'http://localhost').searchParams
    expect(backParams.get('tab')).toBe('processing')
    expect(backParams.get('cluster_tasks')).toBe('5')
    expect(backParams.get('cluster_failures')).toBe('30')
    expect(backParams.get('cluster_task_ids')).toBe('1,2')
    expect(backParams.get('triage_issue_type')).toBe('SYSTEM')
    expect(backParams.get('triage_tag')).toBe('支付')
    expect(backParams.get('focus')).toBe('11')

    expect(router.currentRoute.value.query.cluster_tasks).toBe('5')
    expect(router.currentRoute.value.query.cluster_failures).toBe('30')
    expect(router.currentRoute.value.query.cluster_task_ids).toBe('1,2')
    expect(wrapper.exists()).toBe(true)
  })

  it('R1-11 TraceView 无聚类 URL 命中旧缓存快照时清除 snapshot.cluster 且返回链接不携带 cluster_*', async () => {
    const router = taskRouter()
    const baseQuery =
      'from=processing&eq_source=triage&eq_task=1&triage_view=table&triage_page=1&triage_size=50&triage_scope=actionable&triage_issue_type=SYSTEM&triage_tag=%E6%94%AF%E4%BB%98&focus=11'
    mocks.executions.get.mockResolvedValue({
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
    })
    mocks.tasks.get.mockResolvedValue({
      id: 1,
      code: 'TASK-1',
      name: '演示任务',
      status: 'COMPLETED',
    })

    const mountTrace = async (withCluster: boolean) => {
      await router.push(
        `/p/demo/traces/11?execution=11&${baseQuery}${withCluster ? '&cluster_tasks=5&cluster_failures=30&cluster_task_ids=1,2' : ''}`,
      )
      await router.isReady()
      const pinia = createPinia()
      setActivePinia(pinia)
      const workspace = useWorkspaceStore()
      workspace.currentProject = {
        id: 7,
        code: 'demo',
        name: 'Demo',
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
      Array.from({ length: sessionStorage.length }, (_, index) =>
        sessionStorage.key(index),
      )
        .map((key) => (key ? sessionStorage.getItem(key) : null))
        .filter((value): value is string => Boolean(value && value.includes('"source":"triage"')))
        .map(
          (value) =>
            JSON.parse(value) as { cluster?: Record<string, string> },
        )

    const first = await mountTrace(true)
    expect(
      readSnapshots().some((snap) => snap.cluster?.cluster_tasks === '5'),
    ).toBe(true)
    first.unmount()
    mounted.splice(mounted.indexOf(first), 1)

    await mountTrace(false)
    expect(readSnapshots().every((snap) => snap.cluster === undefined)).toBe(true)
    const breadcrumb = useBreadcrumbStore()
    const taskTrail = breadcrumb.trail.find((item) => item.label === '任务视图')
    expect(taskTrail?.to).toBeTruthy()
    const backParams = new URL(taskTrail!.to!, 'http://localhost').searchParams
    expect(backParams.get('cluster_tasks')).toBeNull()
    expect(backParams.get('cluster_failures')).toBeNull()
    expect(backParams.get('cluster_task_ids')).toBeNull()
  })

  it('R2-02 分配未处理透传时间窗与环境筛选（含 0）且超 5000 条显式提示', async () => {
    const router = taskRouter()
    await router.push(
      '/p/demo/tasks/1?tab=processing&triage_range=7d&triage_env_id=0',
    )
    await router.isReady()
    const pinia = createPinia()
    setActivePinia(pinia)
    const workspace = useWorkspaceStore()
    workspace.currentProject = {
      id: 7,
      code: 'demo',
      name: 'Demo',
      permissions: ['task:triage', 'execution:read'],
    } as never
    mocks.tasks.triageItems.mockResolvedValueOnce({
      items: mocks.items,
      total: 1,
      page: 1,
      page_size: 200,
    })
    const wrapper = track(
      mount(TaskProcessingView, {
        props: { task: taskFixture() },
        global: { plugins: [pinia, router], stubs: { teleport: true } },
      }),
    )
    await flushPromises()
    mocks.tasks.triageItems.mockClear()
    mocks.tasks.triageItems.mockResolvedValueOnce({
      items: mocks.items,
      total: 1,
      page: 1,
      page_size: 200,
    })
    const assignButton = wrapper
      .findAll('button')
      .find((item) => item.text().includes('分配未处理'))
    expect(assignButton).toBeTruthy()
    await assignButton!.trigger('click')
    await flushPromises()
    expect(mocks.tasks.triageItems).toHaveBeenCalledWith(
      expect.any(Number),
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

    // 超大 total：循环拉取 25 页后明确提示仅选中前 5000 条
    const toast = useToastStore()
    mocks.tasks.triageItems.mockClear()
    mocks.tasks.triageSummary.mockResolvedValue({
      ...mocks.summary,
      unassigned: 6000,
      counts: { ...mocks.summary.counts, unassigned: 6000 },
    })
    mocks.tasks.triageItems.mockImplementation(
      async (_taskId: number, params: any) => {
        const page = Number(params?.page || 1)
        return {
          items: Array.from({ length: 200 }, (_, index) => ({
            ...mocks.items[0],
            execution: {
              ...mocks.items[0].execution,
              id: (page - 1) * 200 + index + 1,
            },
          })),
          total: 6000,
          page,
          page_size: 200,
        }
      },
    )
    await wrapper.vm.$nextTick()
    const reloaded = wrapper
      .findAll('button')
      .find((item) => item.text().includes('分配未处理'))
    expect(reloaded).toBeTruthy()
    await reloaded!.trigger('click')
    await flushPromises()
    expect(mocks.tasks.triageItems).toHaveBeenCalledTimes(25)
    expect(
      toast.items.some((item) => item.message.includes('仅选中前 5000 条')),
    ).toBe(true)
  })
})

describe('Item 35 PromptsView resetFiltersForReload 回归', () => {
  const listTemplate = (id: number, name: string) => ({
    id,
    code: `TPL_${id}`,
    name,
    description: '',
    template_type: 'STAGE',
    scope_type: 'STAGE',
    is_builtin: false,
    is_active: true,
    deprecated_at: null,
    forked_from_id: null,
    forked_from_version: null,
    upstream_updated: false,
    upstream_version: null,
    current_version: 1,
    ref_count: 0,
    created_at: '2026-12-10T00:00:00',
    updated_at: '2026-12-10T00:00:00',
  })
  const detailTemplate = (id: number, name: string) =>
    makePromptTemplate('STAGE', {
      id,
      code: `TPL_${id}`,
      name,
      template_type: 'USER_SIMULATOR',
      current_version: 1,
      versions: [
        {
          id: id * 10,
          version: 1,
          content: '这是一个足够长的模板内容',
          changelog: '',
          variables: [],
          created_by: 'u',
          created_at: '2026-12-10T00:00:00',
        },
      ],
    })

  it('新建后取消待执行 debounce、重置筛选/分页、仅抑制一次 watch、无重复加载且保留新建详情', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    const tpl1 = listTemplate(1, '模板一')
    const tpl2 = listTemplate(2, '模板二')
    const created = detailTemplate(99, '新建模板名称')
    mocks.prompts.list.mockResolvedValue({ items: [tpl1, tpl2], total: 120 })
    mocks.prompts.get.mockImplementation(async (id: number) => detailTemplate(id, `模板${id}`))
    mocks.prompts.create.mockResolvedValue(created)

    const pinia = createPinia()
    setActivePinia(pinia)
    const workspace = useWorkspaceStore()
    workspace.currentProject = {
      id: 1,
      code: 'demo',
      name: 'Demo',
      permissions: ['prompt:write', 'prompt:read'],
    } as never
    const auth = useAuthStore()
    auth.user = {
      id: 1,
      username: 'owner',
      display_name: 'Owner',
      roles: ['PLATFORM_MEMBER'],
      permissions: [],
      must_change_password: false,
    } as never

    const wrapper = track(
      mount(PromptsView, {
        attachTo: document.body,
        global: { plugins: [pinia], stubs: { teleport: true } },
      }),
    )
    await flushPromises()
    expect(mocks.prompts.list).toHaveBeenCalledTimes(1)
    expect(mocks.prompts.get).toHaveBeenCalledWith(1)

    // 翻到第 2 页
    const nextPage = wrapper.findAll('button').find((button) => button.text().trim() === '下一页')
    expect(nextPage).toBeTruthy()
    await nextPage!.trigger('click')
    await flushPromises()
    expect(mocks.prompts.list).toHaveBeenCalledTimes(2)
    expect(mocks.prompts.list.mock.calls.at(-1)![0]).toMatchObject({ page: 2, page_size: 50 })

    // 切换类型筛选
    const typeSelect = wrapper.find('select')
    await typeSelect.setValue('LLM_JUDGE')
    await flushPromises()
    expect(mocks.prompts.list).toHaveBeenCalledTimes(3)
    expect(mocks.prompts.list.mock.calls.at(-1)![0]).toMatchObject({
      page: 1,
      template_type: 'LLM_JUDGE',
    })

    // 输入关键词触发 300ms 防抖（尚未执行）
    const keywordInput = wrapper.find('input[placeholder^="搜索编码"]')
    await keywordInput.setValue('待取消')
    expect(mocks.prompts.list).toHaveBeenCalledTimes(3)

    // 新建模板提交 → resetFiltersForReload + 显式 loadTemplates
    const openCreate = wrapper.findAll('button').find((button) => button.text().trim() === '新建模板')
    expect(openCreate).toBeTruthy()
    await openCreate!.trigger('click')
    await nextTick()
    await wrapper.find('input[placeholder="SIM_MY_SCENARIO"]').setValue('NEW_TPL')
    await wrapper.find('input[placeholder="我的模拟器模板"]').setValue('新建模板名称')
    await wrapper
      .find('textarea[placeholder*="支持 {{variable}}"]')
      .setValue('这是一个足够长的模板内容用于校验')
    const createSubmit = wrapper.findAll('button').find((button) => button.text().trim() === '创建模板')
    expect(createSubmit).toBeTruthy()
    await createSubmit!.trigger('click')
    await flushPromises()
    await Promise.resolve()

    // 只产生一次新的列表请求，且 keyword / typeFilter / page 全部重置
    expect(mocks.prompts.list).toHaveBeenCalledTimes(4)
    expect(mocks.prompts.list.mock.calls.at(-1)![0]).toMatchObject({
      page: 1,
      page_size: 50,
      template_type: undefined,
      keyword: undefined,
    })
    expect((wrapper.find('input[placeholder^="搜索编码"]').element as HTMLInputElement).value).toBe('')
    expect((wrapper.find('select').element as HTMLSelectElement).value).toBe('')
    expect(wrapper.text()).toContain('第 1 / 3 页')
    expect(wrapper.text()).toContain('新建模板名称')
    // 详情保持为新建项，不额外重复请求详情
    expect(mocks.prompts.get).not.toHaveBeenCalledWith(99)

    // 之前 pending 的 debounce 定时器已被取消，推进时间不会再触发重复 load
    await vi.advanceTimersByTimeAsync(400)
    await flushPromises()
    expect(mocks.prompts.list).toHaveBeenCalledTimes(4)

    // suppressNextKeywordWatch 只抑制一次：后续手动输入关键词仍会正常防抖加载
    await wrapper.find('input[placeholder^="搜索编码"]').setValue('再次搜索')
    await vi.advanceTimersByTimeAsync(350)
    await flushPromises()
    expect(mocks.prompts.list).toHaveBeenCalledTimes(5)
    expect(mocks.prompts.list.mock.calls.at(-1)![0]).toMatchObject({
      page: 1,
      keyword: '再次搜索',
    })

    // 卸载清理 pending timer
    await wrapper.find('input[placeholder^="搜索编码"]').setValue('卸载前输入')
    wrapper.unmount()
    mounted.splice(mounted.indexOf(wrapper), 1)
    await vi.advanceTimersByTimeAsync(400)
    await flushPromises()
    expect(mocks.prompts.list).toHaveBeenCalledTimes(5)
  })
})

describe('R2-05 PromptsView 待共享候选/采纳项目写权与域权限口径', () => {
  const candidate = {
    id: 77,
    code: 'CAND-77',
    name: '候选模板',
    description: '',
    template_type: 'USER_SIMULATOR',
    project_stage: 'QA',
    project_code: 'ask-bill-qa',
    current_version: 1,
    updated_at: '2026-12-12T00:00:00',
  }

  function setupView(
    projectPermissions: string[],
    domainPermissions: string[],
    canManageDomain = false,
  ) {
    const pinia = createPinia()
    setActivePinia(pinia)
    const auth = useAuthStore()
    auth.user = {
      id: 2,
      username: 'domain_user',
      display_name: 'Domain User',
      roles: ['PLATFORM_MEMBER'],
      permissions: [],
      must_change_password: false,
    } as never
    const workspace = useWorkspaceStore()
    const project = {
      id: 1,
      domain_id: 1,
      code: 'ask-bill-dev',
      name: 'DEV',
      stage: 'DEV',
      permissions: projectPermissions,
      can_manage_domain: canManageDomain,
    }
    workspace.domains = [
      {
        domain: { id: 1, code: 'ask-bill', name: '问账' },
        domain_role: 'DOMAIN_QA_LEAD',
        domain_permissions: domainPermissions,
        projects: [project],
      },
    ] as never
    workspace.currentProject = project as never
    return pinia
  }

  it('canManageDomain 使用 canDomain(domain:asset_write)，项目权限同名不误放行；采纳按钮/入口受 prompt:write 门控', async () => {
    mocks.prompts.list.mockResolvedValue({ items: [], total: 0 })
    mocks.prompts.domainCandidates.mockResolvedValue([candidate])

    const piniaWrongScope = setupView(
      ['domain:asset_write', 'prompt:write', 'prompt:read'],
      [],
      false,
    )
    const wrongScope = track(
      mount(PromptsView, {
        attachTo: document.body,
        global: { plugins: [piniaWrongScope], stubs: { teleport: true } },
      }),
    )
    await flushPromises()
    expect(
      wrongScope.findAll('button').some((item) => item.text().trim() === '待共享候选'),
    ).toBe(false)

    const piniaNoWrite = setupView(
      ['prompt:read'],
      ['domain:asset_write'],
      false,
    )
    const noWrite = track(
      mount(PromptsView, {
        attachTo: document.body,
        global: { plugins: [piniaNoWrite], stubs: { teleport: true } },
      }),
    )
    await flushPromises()
    expect(
      noWrite.findAll('button').some((item) => item.text().trim() === '待共享候选'),
    ).toBe(false)

    const piniaWritable = setupView(
      ['prompt:write', 'prompt:read'],
      ['domain:asset_write'],
      false,
    )
    const writable = track(
      mount(PromptsView, {
        attachTo: document.body,
        global: { plugins: [piniaWritable], stubs: { teleport: true } },
      }),
    )
    await flushPromises()
    const entry = writable
      .findAll('button')
      .find((item) => item.text().trim() === '待共享候选')
    expect(entry).toBeTruthy()
    await entry!.trigger('click')
    await flushPromises()
    expect(
      writable.findAll('button').some((item) => item.text().trim() === '共享到项目'),
    ).toBe(true)

    const workspace = useWorkspaceStore()
    workspace.currentProject = {
      ...(workspace.currentProject as never),
      permissions: ['prompt:read'],
    } as never
    await nextTick()
    await flushPromises()
    expect(
      writable.findAll('button').some((item) => item.text().trim() === '共享到项目'),
    ).toBe(false)
  })
})
