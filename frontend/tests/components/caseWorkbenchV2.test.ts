import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'

const api = vi.hoisted(() => ({
  fields: vi.fn(async () => []),
  views: vi.fn(async () => []),
  defaultView: vi.fn(async () => ({ view_id: null })),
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
  facets: vi.fn(),
  batchFields: vi.fn(),
}))

vi.mock('../../src/api/caseWorkbench', () => ({ caseWorkbenchApi: api }))

import { useCaseWorkbenchStore } from '../../src/stores/caseWorkbench'
import type { CaseSavedView } from '../../src/types'
import {
  clearMissingCustomFields,
  defaultWorkbenchConfig,
  sanitizeWorkbenchConfig,
  serializeWorkbenchConfig,
  toCaseListQuery,
  emptyRuntimeFilters,
} from '../../src/utils/caseWorkbench'

function savedView(overrides: Partial<CaseSavedView> = {}): CaseSavedView {
  return {
    id: 11,
    owner_user_id: 1,
    scope: 'PERSONAL',
    name: '失败高危分栏排查',
    description: null,
    config: {
      schema_version: 2,
      layout: 'SPLIT',
      density: 'COMPACT',
      groupBy: '',
      sortBy: 'fail_streak',
      sortDir: 'desc',
      explorer: { visible: false, facetField: 'case_tier', showTags: true },
      searchFields: ['keyword', 'custom:business_line'],
      presetRules: [{ field: 'exec_status', value: 'FAIL' }],
      columns: [
        { key: 'code', visible: true, pinned: true },
        { key: 'name', visible: true, pinned: false },
      ],
    },
    created_by: 'u',
    updated_by: 'u',
    is_default: true,
    ...overrides,
  }
}

beforeEach(() => {
  localStorage.clear()
  setActivePinia(createPinia())
  vi.clearAllMocks()
  api.fields.mockResolvedValue([])
  api.views.mockResolvedValue([])
  api.defaultView.mockResolvedValue({ view_id: null })
})

describe('ARCH-010 v2 工作台 Store 三条铁律', () => {
  it('未配置时使用系统默认配置（TABLE + 默认基础列 + 默认搜索栏）', async () => {
    const store = useCaseWorkbenchStore()
    store.initScope(1, 1)
    await store.loadMeta({ applyDefault: true })

    expect(store.effectiveConfig.layout).toBe('TABLE')
    expect(store.effectiveConfig.density).toBe('COMFORTABLE')
    expect(store.effectiveConfig.searchFields).toEqual([
      'keyword',
      'exec_env_id',
      'exec_status',
    ])
    expect(store.effectiveConfig.explorer).toEqual({
      visible: true,
      facetField: 'case_tier',
      showTags: true,
    })
    expect(store.draftDirty).toBe(false)
  })

  it('存在用户默认视图时进入即按保存配置生效（SPLIT / 定制搜索栏 / 预置失败条件）', async () => {
    api.views.mockResolvedValue([savedView()])
    api.defaultView.mockResolvedValue({ view_id: 11 })

    const store = useCaseWorkbenchStore()
    store.initScope(1, 1)
    await store.loadMeta({ applyDefault: true })

    expect(store.activeViewId).toBe(11)
    expect(store.effectiveConfig.layout).toBe('SPLIT')
    expect(store.effectiveConfig.searchFields).toEqual(['keyword', 'custom:business_line'])
    expect(store.effectiveConfig.presetRules).toEqual([{ field: 'exec_status', value: 'FAIL' }])
    expect(store.draftDirty).toBe(false)
  })

  it('收起抽屉后草稿预览不丢失，并按 projectId:userId 缓存供刷新恢复', async () => {
    api.views.mockResolvedValue([savedView()])
    api.defaultView.mockResolvedValue({ view_id: 11 })

    const store = useCaseWorkbenchStore()
    store.initScope(1, 1)
    await store.loadMeta({ applyDefault: true })
    store.beginDraft()
    store.patchDraft({ layout: 'CARD', density: 'LOOSE' })
    expect(store.draftDirty).toBe(true)

    // 点击「收起看效果」：仅调用 minimizeDraft，草稿必须继续生效。
    store.minimizeDraft()
    expect(store.effectiveConfig.layout).toBe('CARD')
    expect(store.effectiveConfig.density).toBe('LOOSE')
    expect(store.draftDirty).toBe(true)

    // 模拟刷新：新 Pinia 实例读取同一 projectId:userId 的本地草稿。
    setActivePinia(createPinia())
    const restored = useCaseWorkbenchStore()
    restored.initScope(1, 1)
    api.views.mockResolvedValue([savedView()])
    await restored.loadMeta({ applyDefault: true })
    expect(restored.effectiveConfig.layout).toBe('CARD')
    expect(restored.draftDirty).toBe(true)
  })

  it('草稿按项目 / 用户隔离，切换作用域不会串预览', () => {
    const store = useCaseWorkbenchStore()
    store.initScope(1, 1)
    store.beginDraft()
    store.patchDraft({ layout: 'CARD' })

    store.initScope(2, 1)
    expect(store.draftConfig).toBeNull()
    expect(store.effectiveConfig.layout).toBe('TABLE')

    store.initScope(1, 1)
    expect(store.effectiveConfig.layout).toBe('CARD')
  })

  it('元数据请求竞态：旧作用域晚到响应被丢弃，不覆盖新项目字段目录', async () => {
    let resolveFirst: (value: unknown) => void = () => undefined
    const first = new Promise((resolve) => {
      resolveFirst = resolve
    })
    api.fields
      .mockImplementationOnce(() => first as Promise<never>)
      .mockResolvedValueOnce([
        {
          id: 2,
          key: 'launch_batch',
          label: '上线批次',
          field_type: 'TEXT',
          options: null,
          required: false,
          default_value: null,
          applies_to: 'ALL',
          show_in_list: true,
          sort_order: 1,
          is_system: false,
        },
      ])

    const store = useCaseWorkbenchStore()
    store.initScope(1, 1)
    const stale = store.loadMeta()
    store.initScope(2, 2)
    const fresh = store.loadMeta()
    await fresh
    resolveFirst([])
    await stale

    expect(store.fields.map((field) => field.key)).toEqual(['launch_batch'])
  })
})

describe('ARCH-010 v2 查询与字段清理口径', () => {
  it('toCaseListQuery 合并视图预置规则与运行态筛选，列表 / 全选 / 导出共用', () => {
    const config = defaultWorkbenchConfig()
    config.presetRules = [{ field: 'exec_status', value: 'FAIL' }]
    const runtime = { ...emptyRuntimeFilters(), keyword: '退款' }
    runtime.customFilters = { business_line: '账单中心' }

    const query = toCaseListQuery(config, runtime, 2, 50)
    expect(query.page).toBe(2)
    expect(query.page_size).toBe(50)
    expect(query.keyword).toBe('退款')
    expect(query.exec_status).toBe('FAIL')
    expect(query.custom_filters).toBe('{"business_line":"账单中心"}')
    expect(query.sort_by).toBe('updated_at')
  })

  it('TestCaseDrawer 清空自定义字段时按 key 显式传 null', () => {
    const payload = clearMissingCustomFields(
      { business_line: '账单中心' },
      [
        { key: 'business_line', applies_to: 'ALL' },
        { key: 'launch_batch', applies_to: 'ALL' },
        { key: 'dynamic_only', applies_to: 'DYNAMIC_MULTI' },
      ],
      'SINGLE',
    )
    expect(payload.business_line).toBe('账单中心')
    expect(payload.launch_batch).toBeNull()
    expect('dynamic_only' in payload).toBe(false)
  })

  it('非法视图配置回退默认，合法配置稳定序列化', () => {
    const fallback = sanitizeWorkbenchConfig({ layout: 'UNKNOWN' as never })
    expect(fallback.layout).toBe('TABLE')
    const config = defaultWorkbenchConfig()
    expect(serializeWorkbenchConfig(config)).toBe(serializeWorkbenchConfig(fallback))
  })
})
