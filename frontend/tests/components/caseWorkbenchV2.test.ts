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
  applyFacetSelection,
  clearMissingCustomFields,
  defaultWorkbenchConfig,
  emptyRuntimeFilters,
  formatCustomFieldValue,
  formatFacetValue,
  mergeFilters,
  sanitizeWorkbenchConfig,
  serializeWorkbenchConfig,
  toCaseListQuery,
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
  it('未配置时使用系统默认配置（TABLE + 编号/名称/负责人等列 + 仅关键词搜索 + 左侧栏默认关闭）', async () => {
    const store = useCaseWorkbenchStore()
    store.initScope(1, 1)
    await store.loadMeta({ applyDefault: true })

    expect(store.effectiveConfig.layout).toBe('TABLE')
    expect(store.effectiveConfig.density).toBe('COMFORTABLE')
    expect(store.effectiveConfig.groupBy).toBe('')
    expect(store.effectiveConfig.presetRules).toEqual([])
    // 系统默认视图顶部只露出一个关键词搜索框（关键词本身支持多字段模糊 + 分号分隔多词）。
    expect(store.effectiveConfig.searchFields).toEqual(['keyword'])
    expect(store.effectiveConfig.explorer).toEqual({
      visible: false,
      facetField: 'case_tier',
      showTags: true,
    })
    expect(
      store.effectiveConfig.columns
        .filter((column) => column.visible)
        .map((column) => column.key),
    ).toEqual([
      'code',
      'name',
      'owner',
      'priority',
      'exec_status',
      'pass_rate',
    ])
    // 系统默认按用例编号升序，便于按 CASE-XXXX 顺序浏览。
    expect(store.effectiveConfig.sortBy).toBe('code')
    expect(store.effectiveConfig.sortDir).toBe('asc')
    expect(store.draftDirty).toBe(false)
  })

  it('存在用户默认视图时进入即按保存配置生效（SPLIT / 定制搜索栏 / 预置失败条件）', async () => {
    api.views.mockResolvedValue([savedView()])
    api.defaultView.mockResolvedValue({ view_id: 11 })
    api.fields.mockResolvedValue([
      {
        id: 2,
        key: 'business_line',
        label: '业务线',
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

  it('P0-01 新建视图后保存必须 createView，绝不覆盖当前激活视图', async () => {
    api.views.mockResolvedValue([savedView()])
    api.defaultView.mockResolvedValue({ view_id: 11 })

    const store = useCaseWorkbenchStore()
    store.initScope(1, 1)
    await store.loadMeta({ applyDefault: true })
    expect(store.activeViewId).toBe(11)

    store.startNewView(defaultWorkbenchConfig())
    expect(store.creatingNewView).toBe(true)
    expect(store.draftDirty).toBe(true)

    api.createView.mockResolvedValue(savedView({ id: 12, name: '新建自定义视图' }))
    await store.saveDraft({ name: '新建自定义视图', scope: 'PERSONAL' })

    expect(api.createView).toHaveBeenCalledTimes(1)
    expect(api.updateView).not.toHaveBeenCalled()
    expect(store.activeViewId).toBe(12)
    expect(store.creatingNewView).toBe(false)
  })

  it('P1-05 名称 / 说明 / 范围纳入草稿，仅改名称也算 dirty 且刷新后保留', async () => {
    api.views.mockResolvedValue([savedView()])
    api.defaultView.mockResolvedValue({ view_id: 11 })

    const store = useCaseWorkbenchStore()
    store.initScope(1, 1)
    await store.loadMeta({ applyDefault: true })
    store.beginDraft()
    store.setDraftIdentity({ name: '本周失败排查' })

    expect(store.draftDirty).toBe(true)
    expect(store.effectiveIdentity.name).toBe('本周失败排查')

    setActivePinia(createPinia())
    const restored = useCaseWorkbenchStore()
    api.views.mockResolvedValue([savedView()])
    restored.initScope(1, 1)
    await restored.loadMeta({ applyDefault: true })
    expect(restored.effectiveIdentity.name).toBe('本周失败排查')
    expect(restored.draftDirty).toBe(true)
  })

  it('P1-09 刷新恢复草稿时保留 custom 列的显隐 / 顺序，字段目录就绪后再 reconcile', async () => {
    const draftConfig = defaultWorkbenchConfig()
    draftConfig.columns = [
      { key: 'code', visible: true, pinned: true },
      { key: 'custom:business_line', visible: false, pinned: true },
    ]
    localStorage.setItem(
      'agent_eval_case_workbench_v2:1:1',
      JSON.stringify({
        config: draftConfig,
        activeViewId: 11,
        savedAt: Date.now(),
      }),
    )
    api.fields.mockResolvedValue([
      {
        id: 2,
        key: 'business_line',
        label: '业务线',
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
    api.views.mockResolvedValue([savedView()])

    const store = useCaseWorkbenchStore()
    store.initScope(1, 1)
    // 字段目录尚未加载：草稿中的 custom 列此时不能被删除。
    expect(
      store.draftConfig?.columns.some((column) => column.key === 'custom:business_line'),
    ).toBe(true)
    await store.loadMeta({ applyDefault: true })

    const custom = store.effectiveConfig.columns.find(
      (column) => column.key === 'custom:business_line',
    )
    expect(custom).toEqual({
      key: 'custom:business_line',
      visible: false,
      pinned: true,
    })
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
    expect(query.sort_by).toBe('code')
    expect(query.sort_dir).toBe('asc')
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

  it('P1-02 运行态筛选覆盖视图预置规则，而不是被预置覆盖', () => {
    const config = defaultWorkbenchConfig()
    config.presetRules = [{ field: 'exec_status', value: 'FAIL' }]
    const runtime = { ...emptyRuntimeFilters(), execStatus: 'PASS' as const }
    const query = toCaseListQuery(config, runtime, 1, 20)
    expect(query.exec_status).toBe('PASS')
    expect(mergeFilters(config, runtime).execStatus).toBe('PASS')

    const fallback = toCaseListQuery(config, emptyRuntimeFilters(), 1, 20)
    expect(fallback.exec_status).toBe('FAIL')
  })

  it('P1-06 case_type 运行态筛选进入 customFilters 并出现在查询参数', () => {
    const config = defaultWorkbenchConfig()
    const runtime = emptyRuntimeFilters()
    runtime.customFilters.case_type = 'SINGLE'
    const query = toCaseListQuery(config, runtime, 1, 20)
    expect(query.case_type).toBe('SINGLE')
    expect(query.custom_filters).toBeUndefined()
  })

  it('P2-11 MULTI_SELECT 自定义筛选以数组发送 JSONB 条件', () => {
    const config = defaultWorkbenchConfig()
    const runtime = emptyRuntimeFilters()
    runtime.customFilters.audience = ['企业', '个人']
    const query = toCaseListQuery(config, runtime, 1, 20)
    expect(query.custom_filters).toBe('{"audience":["企业","个人"]}')
  })

  it('P2-10 未设置/未分配统一映射 __EMPTY__ 哨兵', () => {
    const owner = applyFacetSelection(emptyRuntimeFilters(), 'owner', '未分配')
    expect(owner.owner).toBe('__EMPTY__')
    const priority = applyFacetSelection(emptyRuntimeFilters(), 'priority', '未设置')
    expect(priority.priority).toBe('__EMPTY__')
    const custom = applyFacetSelection(emptyRuntimeFilters(), 'custom:business_line', '未设置')
    expect(custom.customFilters.business_line).toBe('__EMPTY__')
  })

  it('P2-09 custom:<key> 分组与 facet 能通过白名单，非法 key 回退默认', () => {
    const config = sanitizeWorkbenchConfig({
      groupBy: 'custom:business_line',
      explorer: { visible: true, facetField: 'custom:business_line', showTags: true },
    })
    expect(config.groupBy).toBe('custom:business_line')
    expect(config.explorer.facetField).toBe('custom:business_line')

    const fallback = sanitizeWorkbenchConfig({
      explorer: { visible: true, facetField: 'business_line', showTags: true },
    })
    expect(fallback.explorer.facetField).toBe('case_tier')
  })

  it('自定义字段归类展示 label，单选/多选都按 options 映射', () => {
    const options = [
      { value: 'ENT', label: '企业' },
      { value: 'IND', label: '个人' },
    ]
    expect(formatFacetValue('custom:audience', 'ENT', options)).toBe('企业')
    expect(formatFacetValue('custom:audience', '["ENT", "IND"]', options)).toBe('企业、个人')
    expect(formatFacetValue('custom:audience', 'UNKNOWN', options)).toBe('UNKNOWN')
    // 未提供 options（例如字段定义尚未加载）时保持原值，避免空标签。
    expect(formatFacetValue('custom:audience', 'ENT')).toBe('ENT')
  })

  it('formatCustomFieldValue 覆盖单元格 / 卡片 / 详情的选项 label 映射', () => {
    const options = [{ value: 'bill', label: '账单' }]
    expect(formatCustomFieldValue('bill', options)).toBe('账单')
    expect(formatCustomFieldValue(['bill'], options)).toBe('账单')
    expect(formatCustomFieldValue(['bill', 'other'], options)).toBe('账单、other')
    expect(formatCustomFieldValue(['bill'], options, { separator: ', ' })).toBe('账单')
    expect(formatCustomFieldValue(true, options)).toBe('是')
    expect(formatCustomFieldValue(null, options)).toBe('—')
  })
})
