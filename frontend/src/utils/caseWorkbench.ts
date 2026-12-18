import type {
  CaseColumnConfig,
  CaseColumnDescriptor,
  CaseDensity,
  CaseExecStatusFilter,
  CaseFieldDefinition,
  CaseFieldOption,
  CaseFilterDescriptor,
  CaseLayout,
  CasePresetRule,
  CaseRuntimeFilters,
  CaseSortBy,
  CaseWorkbenchConfig,
} from '../types'

export const WORKBENCH_STORAGE_KEY = 'agent_eval_case_workbench_v2'

export function workbenchStorageKey(
  projectId: number | string | null | undefined,
  userId: number | string | null | undefined,
): string {
  return `${WORKBENCH_STORAGE_KEY}:${projectId ?? 'anon'}:${userId ?? 'anon'}`
}

const SYSTEM_COLUMNS: CaseColumnDescriptor[] = [
  {
    key: 'code',
    label: '用例编号',
    valueType: 'text',
    filterControl: 'text',
    supportsGrouping: false,
    supportsSorting: true,
    supportsFacet: false,
    supportsColumn: true,
    system: true,
    width: 180,
    defaultVisible: true,
    defaultPinned: true,
  },
  {
    key: 'name',
    label: '用例名称',
    valueType: 'text',
    filterControl: 'text',
    supportsGrouping: false,
    supportsSorting: false,
    supportsFacet: false,
    supportsColumn: true,
    system: true,
    width: 260,
    defaultVisible: true,
    defaultPinned: false,
  },
  {
    key: 'owner',
    label: '负责人',
    valueType: 'text',
    filterControl: 'text',
    supportsGrouping: true,
    supportsSorting: false,
    supportsFacet: true,
    supportsColumn: true,
    system: true,
    width: 108,
    defaultVisible: true,
    defaultPinned: false,
  },
  {
    key: 'priority',
    label: '优先级',
    valueType: 'status',
    filterControl: 'select',
    supportsGrouping: true,
    supportsSorting: true,
    supportsFacet: true,
    supportsColumn: true,
    system: true,
    width: 80,
    defaultVisible: true,
    defaultPinned: false,
  },
  {
    key: 'exec_status',
    label: '执行态',
    valueType: 'status',
    filterControl: 'select',
    supportsGrouping: true,
    supportsSorting: true,
    supportsFacet: true,
    supportsColumn: true,
    system: true,
    width: 132,
    defaultVisible: true,
    defaultPinned: false,
  },
  {
    key: 'pass_rate',
    label: '近20次通过率',
    valueType: 'number',
    filterControl: 'none',
    supportsGrouping: false,
    supportsSorting: true,
    supportsFacet: false,
    supportsColumn: true,
    system: true,
    width: 104,
    defaultVisible: true,
    defaultPinned: false,
  },
  {
    key: 'updated_at',
    label: '更新时间',
    valueType: 'date',
    filterControl: 'none',
    supportsGrouping: false,
    supportsSorting: true,
    supportsFacet: false,
    supportsColumn: true,
    system: true,
    width: 158,
    defaultVisible: false,
    defaultPinned: false,
  },
  {
    key: 'fail_streak',
    label: '连败',
    valueType: 'number',
    filterControl: 'none',
    supportsGrouping: false,
    supportsSorting: true,
    supportsFacet: false,
    supportsColumn: true,
    system: true,
    width: 78,
    defaultVisible: false,
    defaultPinned: false,
  },
  {
    key: 'last_finished_at',
    label: '最近执行',
    valueType: 'date',
    filterControl: 'none',
    supportsGrouping: false,
    supportsSorting: true,
    supportsFacet: false,
    supportsColumn: true,
    system: true,
    width: 158,
    defaultVisible: false,
    defaultPinned: false,
  },
  {
    key: 'case_tier',
    label: '层级',
    valueType: 'status',
    filterControl: 'select',
    supportsGrouping: true,
    supportsSorting: false,
    supportsFacet: true,
    supportsColumn: true,
    system: true,
    width: 96,
    defaultVisible: false,
    defaultPinned: false,
  },
  {
    key: 'status',
    label: '状态',
    valueType: 'status',
    filterControl: 'select',
    supportsGrouping: true,
    supportsSorting: false,
    supportsFacet: true,
    supportsColumn: true,
    system: true,
    width: 88,
    defaultVisible: false,
    defaultPinned: false,
  },
  {
    key: 'tags',
    label: '标签',
    valueType: 'tags',
    filterControl: 'text',
    supportsGrouping: false,
    supportsSorting: false,
    supportsFacet: false,
    supportsColumn: true,
    system: true,
    width: 180,
    defaultVisible: false,
    defaultPinned: false,
  },
  {
    key: 'case_type',
    label: '用例类型',
    valueType: 'text',
    filterControl: 'select',
    supportsGrouping: true,
    supportsSorting: false,
    supportsFacet: false,
    supportsColumn: true,
    system: true,
    width: 112,
    defaultVisible: false,
    defaultPinned: false,
  },
  {
    key: 'risk_level',
    label: '风险等级',
    valueType: 'status',
    filterControl: 'select',
    supportsGrouping: true,
    supportsSorting: false,
    supportsFacet: false,
    supportsColumn: true,
    system: true,
    width: 90,
    defaultVisible: false,
    defaultPinned: false,
  },
]

const SYSTEM_FILTERS: CaseFilterDescriptor[] = [
  {
    key: 'keyword',
    label: '关键词搜索',
    control: 'text',
    // 与后端 /cases?keyword 的匹配口径一致：编号 / 名称 / 描述 / 负责人 / 标签，
    // 多个关键词用分号（; 或 ；）分隔，命中任意一个即视为匹配。
    placeholder: '搜索编号 / 名称 / 描述 / 负责人 / 标签，多个关键词用分号分隔',
  },
  {
    key: 'exec_env_id',
    label: '执行环境口径',
    control: 'select',
    options: [{ value: '', label: '全正式环境汇总' }],
  },
  {
    key: 'exec_status',
    label: '执行状态',
    control: 'select',
    options: [
      { value: '', label: '全部执行态' },
      { value: 'PASS', label: '最近通过' },
      { value: 'FAIL', label: '最近失败' },
      { value: 'FLAKY', label: '波动' },
      { value: 'NEVER', label: '从未执行' },
      { value: 'ERROR', label: '执行异常' },
    ],
  },
  {
    key: 'case_tier',
    label: '用例层级',
    control: 'select',
    options: [
      { value: '', label: '全部层级' },
      { value: 'QA_GOLDEN', label: '黄金集' },
      { value: 'QA_BASELINE', label: '基准集' },
      { value: 'DEV_WORKING', label: '开发稿' },
    ],
  },
  {
    key: 'priority',
    label: '优先级',
    control: 'select',
    options: [
      { value: '', label: '全部优先级' },
      { value: 'P0', label: 'P0' },
      { value: 'P1', label: 'P1' },
      { value: 'P2', label: 'P2' },
      { value: 'P3', label: 'P3' },
    ],
  },
  {
    key: 'status',
    label: '用例状态',
    control: 'select',
    options: [
      { value: '', label: '全部状态' },
      { value: 'ACTIVE', label: '启用' },
      { value: 'DRAFT', label: '草稿' },
      { value: 'DISABLED', label: '停用' },
    ],
  },
  { key: 'owner', label: '负责人', control: 'text', placeholder: '输入负责人…' },
  {
    key: 'risk_level',
    label: '风险等级',
    control: 'select',
    options: [
      { value: '', label: '全部风险' },
      { value: 'LOW', label: '低风险' },
      { value: 'HIGH', label: '高风险' },
    ],
  },
  { key: 'tag', label: '标签', control: 'text', placeholder: '输入标签…' },
  {
    key: 'case_type',
    label: '用例类型',
    control: 'select',
    options: [
      { value: '', label: '全部类型' },
      { value: 'SINGLE', label: '单轮' },
      { value: 'STATIC_MULTI', label: '静态多轮' },
      { value: 'DYNAMIC_MULTI', label: '动态多轮' },
    ],
  },
]

export function copyConfig<T>(value: T): T {
  return JSON.parse(JSON.stringify(value)) as T
}

export function emptyRuntimeFilters(): CaseRuntimeFilters {
  return {
    keyword: '',
    execEnvId: null,
    execStatus: '',
    caseTier: '',
    priority: '',
    status: '',
    owner: '',
    riskLevel: '',
    tag: '',
    customFilters: {},
  }
}

export function defaultWorkbenchConfig(): CaseWorkbenchConfig {
  return {
    schema_version: 2,
    layout: 'TABLE',
    density: 'COMFORTABLE',
    groupBy: '',
    // 系统默认按用例编号升序，便于按 CASE-XXXX 顺序浏览资产。
    sortBy: 'code',
    sortDir: 'asc',
    explorer: { visible: false, facetField: 'case_tier', showTags: true },
    // 系统默认视图只露出一个关键词搜索框；其余条件仍可通过视图设置按需添加。
    searchFields: ['keyword'],
    presetRules: [],
    columns: SYSTEM_COLUMNS.map((column) => ({
      key: column.key,
      visible: column.defaultVisible,
      pinned: column.defaultPinned,
    })),
  }
}

function customFieldValueType(field: CaseFieldDefinition): CaseColumnDescriptor['valueType'] {
  if (field.field_type === 'NUMBER') return 'number'
  if (field.field_type === 'BOOLEAN') return 'boolean'
  if (field.field_type === 'DATE' || field.field_type === 'DATETIME') return 'date'
  return 'text'
}

function customFieldControl(field: CaseFieldDefinition): CaseFilterDescriptor['control'] {
  if (field.field_type === 'MULTI_SELECT') return 'multi'
  return field.field_type === 'SELECT' ? 'select' : 'text'
}

/** 系统列 + 后端字段定义合并为统一列注册表。 */
export function buildColumnCatalog(fields: CaseFieldDefinition[]): CaseColumnDescriptor[] {
  const custom = [...fields]
    .sort((left, right) => left.sort_order - right.sort_order || left.id - right.id)
    .map<CaseColumnDescriptor>((field) => ({
      key: `custom:${field.key}`,
      label: field.label,
      valueType: customFieldValueType(field),
      filterControl: customFieldControl(field),
      supportsGrouping: true,
      supportsSorting: false,
      supportsFacet: true,
      supportsColumn: true,
      system: false,
      width: 140,
      defaultVisible: field.show_in_list,
      defaultPinned: false,
      options: field.options ?? undefined,
    }))
  return [...SYSTEM_COLUMNS.map((column) => ({ ...column })), ...custom]
}

/** 系统搜索控件 + 自定义字段合并为统一筛选注册表。 */
export function buildFilterCatalog(fields: CaseFieldDefinition[]): CaseFilterDescriptor[] {
  const custom = [...fields]
    .sort((left, right) => left.sort_order - right.sort_order || left.id - right.id)
    .map<CaseFilterDescriptor>((field) => ({
      key: `custom:${field.key}`,
      label: field.label,
      control: customFieldControl(field),
      placeholder: field.field_type === 'TEXT' ? `输入${field.label}…` : undefined,
      options:
        field.field_type === 'SELECT' || field.field_type === 'MULTI_SELECT'
          ? [{ value: '', label: `全部${field.label}` }, ...(field.options ?? [])]
          : undefined,
      facetField: `custom:${field.key}`,
    }))
  return [
    ...SYSTEM_FILTERS.map((descriptor) => ({ ...descriptor })),
    ...custom.map((descriptor) => ({
      ...descriptor,
      facetField: descriptor.facetField ?? undefined,
    })),
  ]
}

const LAYOUTS: CaseLayout[] = ['TABLE', 'CARD', 'SPLIT']
const DENSITIES: CaseDensity[] = ['COMPACT', 'COMFORTABLE', 'LOOSE']
const SORT_FIELDS: CaseSortBy[] = [
  'updated_at',
  'code',
  'priority',
  'exec_status',
  'pass_rate',
  'fail_streak',
  'last_finished_at',
]
const EXEC_STATUSES: CaseExecStatusFilter[] = ['PASS', 'FAIL', 'FLAKY', 'NEVER', 'ERROR']
/** 前后端统一的“未设置”哨兵；不能与字面量“未设置/未分配”混用。 */
export const EMPTY_FILTER_VALUE = '__EMPTY__'
const EMPTY_LABELS = new Set(['未设置', '未分配', EMPTY_FILTER_VALUE])

function isCustomFieldKey(value: string): boolean {
  return /^custom:[a-z][a-z0-9_]{1,39}$/.test(value)
}

const SYSTEM_GROUP_FIELDS = new Set([
  '',
  'case_tier',
  'status',
  'priority',
  'exec_status',
  'owner',
  'case_type',
  'risk_level',
])
const SYSTEM_FACET_FIELDS = new Set([
  'case_tier',
  'status',
  'priority',
  'exec_status',
  'owner',
])

function isAllowedGroupField(value: string): boolean {
  return SYSTEM_GROUP_FIELDS.has(value) || isCustomFieldKey(value)
}

function isAllowedFacetField(value: string): boolean {
  return SYSTEM_FACET_FIELDS.has(value) || isCustomFieldKey(value)
}

function text(value: unknown): string {
  return typeof value === 'string' ? value : ''
}

function boolean(value: unknown, fallback: boolean): boolean {
  return typeof value === 'boolean' ? value : fallback
}

function isColumnConfig(value: unknown): value is CaseColumnConfig {
  if (!value || typeof value !== 'object') return false
  const column = value as Partial<CaseColumnConfig>
  return typeof column.key === 'string' && column.key.length > 0
}

function sanitizePresetRules(input: unknown): CasePresetRule[] {
  if (!Array.isArray(input)) return []
  const seen = new Set<string>()
  const rules: CasePresetRule[] = []
  for (const item of input) {
    if (!item || typeof item !== 'object') continue
    const rule = item as Partial<CasePresetRule>
    const field = text(rule.field).trim()
    if (!field || seen.has(field)) continue
    seen.add(field)
    rules.push({ field, value: text(rule.value) })
  }
  return rules
}

/** 对本地缓存 / 保存视图 / 导入 JSON 做白名单校验，非法值回退系统默认。 */
export function sanitizeWorkbenchConfig(
  input: Partial<CaseWorkbenchConfig> | null | undefined,
): CaseWorkbenchConfig {
  const base = defaultWorkbenchConfig()
  if (!input || typeof input !== 'object') return base
  const layout = text(input.layout) as CaseLayout
  const density = text(input.density) as CaseDensity
  const sortBy = text(input.sortBy) as CaseSortBy
  const groupBy = text(input.groupBy)
  const explorer = (input.explorer ?? {}) as Partial<CaseWorkbenchConfig['explorer']>
  const columns = Array.isArray(input.columns)
    ? input.columns.filter(isColumnConfig).map((column) => ({
        key: column.key,
        visible: boolean(column.visible, true),
        pinned: boolean(column.pinned, false),
      }))
    : []
  const deduped: CaseColumnConfig[] = []
  const seen = new Set<string>()
  for (const column of columns) {
    if (seen.has(column.key)) continue
    seen.add(column.key)
    deduped.push(column)
  }
  const searchFields = Array.isArray(input.searchFields)
    ? input.searchFields.filter((key): key is string => typeof key === 'string' && Boolean(key.trim()))
    : base.searchFields
  return {
    schema_version: 2,
    layout: LAYOUTS.includes(layout) ? layout : base.layout,
    density: DENSITIES.includes(density) ? density : base.density,
    groupBy: isAllowedGroupField(groupBy) ? groupBy : '',
    sortBy: SORT_FIELDS.includes(sortBy) ? sortBy : base.sortBy,
    // 未显式给出方向时跟随系统默认（当前为用例编号升序），避免回退成 desc 与默认排序不一致。
    sortDir:
      text(input.sortDir) === 'asc'
        ? 'asc'
        : text(input.sortDir) === 'desc'
          ? 'desc'
          : base.sortDir,
    explorer: {
      visible: boolean(explorer.visible, base.explorer.visible),
      facetField: isAllowedFacetField(text(explorer.facetField).trim())
        ? text(explorer.facetField).trim()
        : base.explorer.facetField,
      showTags: boolean(explorer.showTags, base.explorer.showTags),
    },
    searchFields,
    presetRules: sanitizePresetRules(input.presetRules),
    columns: deduped.length ? deduped : base.columns,
  }
}

/** 把保存的列偏好叠加到最新注册表：label/类型始终取最新定义。 */
export function reconcileColumns(
  config: CaseWorkbenchConfig,
  catalog: CaseColumnDescriptor[],
): CaseWorkbenchConfig {
  const preferences = new Map(config.columns.map((column) => [column.key, column]))
  const ordered: CaseColumnConfig[] = []
  for (const column of config.columns) {
    if (!catalog.some((item) => item.key === column.key)) continue
    const preference = preferences.get(column.key)
    ordered.push({
      key: column.key,
      visible: preference?.visible ?? true,
      pinned: preference?.pinned ?? false,
    })
  }
  for (const descriptor of catalog) {
    if (ordered.some((item) => item.key === descriptor.key)) continue
    ordered.push({
      key: descriptor.key,
      visible: descriptor.defaultVisible,
      pinned: descriptor.defaultPinned,
    })
  }
  return { ...config, columns: ordered }
}

export function serializeWorkbenchConfig(config: CaseWorkbenchConfig): string {
  return JSON.stringify({
    schema_version: 2,
    layout: config.layout,
    density: config.density,
    groupBy: config.groupBy,
    sortBy: config.sortBy,
    sortDir: config.sortDir,
    explorer: config.explorer,
    searchFields: config.searchFields,
    presetRules: config.presetRules,
    columns: config.columns,
  })
}

export function isWorkbenchDirty(
  config: CaseWorkbenchConfig,
  savedSnapshot: string | null,
): boolean {
  if (!savedSnapshot) return false
  return serializeWorkbenchConfig(config) !== savedSnapshot
}

export function moveColumn(
  columns: CaseColumnConfig[],
  key: string,
  delta: number,
): CaseColumnConfig[] {
  const index = columns.findIndex((column) => column.key === key)
  if (index < 0) return columns
  const target = Math.min(columns.length - 1, Math.max(0, index + delta))
  if (target === index) return columns
  const next = [...columns]
  const [item] = next.splice(index, 1)
  next.splice(target, 0, item)
  return next
}

/**
 * 编辑用例时把当前可编辑字段中缺失的 key 显式写 `null`。
 *
 * 后端 `PUT /cases/{id}` 会按 key 删除显式 null，从而真正清空被用户删掉的值，
 * 而不是在服务端合并时保留旧值。
 */
export function clearMissingCustomFields(
  customFields: Record<string, unknown> | null | undefined,
  fields: Pick<CaseFieldDefinition, 'key' | 'applies_to'>[],
  caseType: string,
): Record<string, unknown> {
  const custom = { ...(customFields ?? {}) }
  for (const field of fields) {
    if (field.applies_to !== 'ALL' && field.applies_to !== caseType) continue
    if (!(field.key in custom)) custom[field.key] = null
  }
  return custom
}

/**
 * 编辑 / 复制用例时按当前启用的自定义字段目录过滤取值（R1-A08）。
 * 软删除 / 停用字段不在 `/cases/fields` 目录中，历史值不再回传，避免触发后端
 * “字段已停用，不能写入”的 422；后端未收到该 key 时会保留历史值不丢失。
 */
export function filterActiveCustomFields(
  customFields: Record<string, unknown> | null | undefined,
  fields: Pick<CaseFieldDefinition, 'key' | 'deleted_at' | 'is_active'>[] | null | undefined,
): Record<string, unknown> {
  const custom = { ...(customFields ?? {}) }
  if (!Array.isArray(fields)) return custom
  const activeKeys = new Set(
    fields
      .filter((field) => !field.deleted_at && field.is_active !== false)
      .map((field) => field.key),
  )
  for (const key of Object.keys(custom)) {
    if (!activeKeys.has(key)) delete custom[key]
  }
  return custom
}

function setFilterValue(
  filters: CaseRuntimeFilters,
  field: string,
  rawValue: unknown,
): void {
  if (rawValue === null || rawValue === undefined) return
  const value = String(rawValue).trim()
  if (!value) return
  if (field === 'keyword') filters.keyword = value
  else if (field === 'exec_env_id') {
    const parsed = Number(value)
    filters.execEnvId = Number.isFinite(parsed) && parsed > 0 ? parsed : null
  } else if (field === 'exec_status') {
    filters.execStatus = EXEC_STATUSES.includes(value as CaseExecStatusFilter)
      ? (value as CaseExecStatusFilter)
      : ''
  } else if (field === 'case_tier') filters.caseTier = value
  else if (field === 'priority') filters.priority = value
  else if (field === 'status') filters.status = value
  else if (field === 'owner') filters.owner = value
  else if (field === 'risk_level') filters.riskLevel = value
  else if (field === 'tag') filters.tag = value
  else if (field === 'case_type') filters.customFilters.case_type = value
  else if (field.startsWith('custom:')) {
    filters.customFilters[field.slice('custom:'.length)] = value
  }
}

/** 视图预置规则先落底，用户当前运行态筛选优先覆盖。 */
export function mergeFilters(
  config: CaseWorkbenchConfig,
  runtime: CaseRuntimeFilters,
): CaseRuntimeFilters {
  const merged = emptyRuntimeFilters()
  for (const rule of config.presetRules) setFilterValue(merged, rule.field, rule.value)
  const runtimeCopy = copyConfig({
    ...runtime,
    customFilters: { ...runtime.customFilters },
  })
  if (runtimeCopy.keyword.trim()) merged.keyword = runtimeCopy.keyword
  if (runtimeCopy.execEnvId !== null) merged.execEnvId = runtimeCopy.execEnvId
  if (runtimeCopy.execStatus) merged.execStatus = runtimeCopy.execStatus
  if (runtimeCopy.caseTier) merged.caseTier = runtimeCopy.caseTier
  if (runtimeCopy.priority) merged.priority = runtimeCopy.priority
  if (runtimeCopy.status) merged.status = runtimeCopy.status
  if (runtimeCopy.owner.trim()) merged.owner = runtimeCopy.owner
  if (runtimeCopy.riskLevel) merged.riskLevel = runtimeCopy.riskLevel
  if (runtimeCopy.tag.trim()) merged.tag = runtimeCopy.tag
  for (const [key, value] of Object.entries(runtimeCopy.customFilters)) {
    if (value === '' || value === null || value === undefined) {
      delete merged.customFilters[key]
    } else {
      merged.customFilters[key] = value
    }
  }
  return merged
}

export function applyFacetSelection(
  runtime: CaseRuntimeFilters,
  field: string,
  value: string,
  fieldType?: string,
): CaseRuntimeFilters {
  const next = copyConfig({ ...runtime, customFilters: { ...runtime.customFilters } })
  if (!value) {
    if (field === 'case_tier') next.caseTier = ''
    else if (field === 'status') next.status = ''
    else if (field === 'priority') next.priority = ''
    else if (field === 'exec_status') next.execStatus = ''
    else if (field === 'owner') next.owner = ''
    else if (field === 'case_type') delete next.customFilters.case_type
    else if (field.startsWith('custom:')) delete next.customFilters[field.slice(7)]
    return next
  }
  // 空值哨兵必须走 NULL/空白语义，不能退化成字面量“未设置”。
  const sentinel = canonicalFacetToken(value, fieldType)
  if (field === 'case_tier') next.caseTier = sentinel
  else if (field === 'status') next.status = sentinel
  else if (field === 'priority') next.priority = sentinel
  else if (field === 'exec_status') {
    next.execStatus = EXEC_STATUSES.includes(value as CaseExecStatusFilter)
      ? (value as CaseExecStatusFilter)
      : ''
  } else if (field === 'owner') next.owner = sentinel
  else if (field === 'case_type') next.customFilters.case_type = sentinel
  else if (field.startsWith('custom:')) {
    const key = field.slice(7)
    // R2-A14 / R2-A17：分面桶已按单选项展开；仅 MULTI_SELECT 允许认识 JSON 数组文本，
    // 普通 TEXT/SELECT 的 `["..."]` 字面量必须保持字符串语义。
    if (fieldType && fieldType !== 'MULTI_SELECT') {
      next.customFilters[key] = sentinel
      return next
    }
    const parts = facetValueParts(value)
    if (parts) {
      if (parts.length) next.customFilters[key] = parts
      else delete next.customFilters[key]
    } else {
      next.customFilters[key] = sentinel
    }
  }
  return next
}

/** 列表 / 跨页全选 / 导出严格共用的查询构造器。 */
export function toCaseListQuery(
  config: CaseWorkbenchConfig,
  runtime: CaseRuntimeFilters,
  page: number,
  pageSize: number,
): Record<string, string | number | boolean | undefined> {
  const filters = mergeFilters(config, runtime)
  const customFilters = Object.fromEntries(
    Object.entries(filters.customFilters).filter(([, value]) => value !== '' && value !== null && value !== undefined),
  )
  const caseType = typeof customFilters.case_type === 'string' ? customFilters.case_type : ''
  delete customFilters.case_type
  return {
    page,
    page_size: pageSize,
    keyword: filters.keyword.trim() || undefined,
    exec_env_id: filters.execEnvId ?? undefined,
    exec_status: filters.execStatus || undefined,
    case_tier: filters.caseTier || undefined,
    priority: filters.priority || undefined,
    status: filters.status || undefined,
    owner: filters.owner.trim() || undefined,
    risk_level: filters.riskLevel || undefined,
    tag: filters.tag.trim() || undefined,
    case_type: caseType || undefined,
    custom_filters: Object.keys(customFilters).length
      ? JSON.stringify(customFilters)
      : undefined,
    sort_by: config.sortBy,
    sort_dir: config.sortDir,
  }
}

export function facetFieldLabel(key: string, catalog: CaseFilterDescriptor[]): string {
  return catalog.find((item) => item.facetField === key || item.key === key)?.label ?? key
}

/** 多选自定义字段的聚合值可能是 JSON 数组文本，先还原为原始取值列表。 */
function facetValueParts(value: string): string[] | null {
  const trimmed = value.trim()
  if (!trimmed.startsWith('[') || !trimmed.endsWith(']')) return null
  try {
    const parsed: unknown = JSON.parse(trimmed)
    return Array.isArray(parsed) ? parsed.map((item) => String(item)) : null
  } catch {
    return null
  }
}

/** R2-A17：分面选中态统一比较口径，兼容带空格/紧凑 JSON 数组与单选项值。 */
export function normalizeFacetValueToken(value: string): string {
  const parts = facetValueParts(value)
  if (parts) {
    if (parts.length === 0) return EMPTY_FILTER_VALUE
    if (parts.length === 1) return parts[0]
    return JSON.stringify(parts)
  }
  return value
}

/**
 * 分面 token 统一规范化：
 * - 后端空值桶字面量（未设置 / 未分配）与前后端哨兵 __EMPTY__ 归一到同一 canonical token；
 * - MULTI_SELECT 字段先兼容 JSON 数组文本与单选项值。
 * 选中态比较与二次点击取消筛选必须共用该口径，避免标签↔哨兵混用导致恒不匹配。
 */
export function canonicalFacetToken(value: string, fieldType?: string | null): string {
  const raw = value ?? ''
  const normalized =
    String(fieldType || '').toUpperCase() === 'MULTI_SELECT'
      ? normalizeFacetValueToken(raw)
      : raw
  return EMPTY_LABELS.has(normalized) ? EMPTY_FILTER_VALUE : normalized
}

/** 选项值 → 展示 label，找不到时回退原值。 */
function optionLabel(value: string, options?: CaseFieldOption[] | null): string {
  return options?.find((option) => option.value === value)?.label ?? value
}

/**
 * 自定义字段取值统一转展示文案：多选数组、布尔与 SELECT/MULTI_SELECT 的 label。
 * 表格 / 卡片墙 / 分栏 / 详情页共用，避免界面上直接暴露存储值。
 */
export function formatCustomFieldValue(
  value: unknown,
  options?: CaseFieldOption[] | null,
  config: { separator?: string; empty?: string } = {},
): string {
  const separator = config.separator ?? '、'
  const empty = config.empty ?? '—'
  if (value === null || value === undefined || value === '') return empty
  if (Array.isArray(value)) {
    if (!value.length) return empty
    return value.map((item) => optionLabel(String(item), options)).join(separator)
  }
  if (typeof value === 'boolean') return value ? '是' : '否'
  return optionLabel(String(value), options)
}

/**
 * 把聚合/分组的原始取值翻译为界面文案。
 * 自定义字段传入字段定义里的 options 后，单选/多选都按 label 展示，
 * 避免左侧归类直接暴露存储值（例如 `P0`、`"[\"企业\"]"`）。
 */
export function formatFacetValue(
  field: string,
  value: string,
  options?: CaseFieldOption[] | null,
): string {
  if (value === EMPTY_FILTER_VALUE) return field === 'owner' ? '未分配' : '未设置'
  const labels: Record<string, string> = {
    PASS: '最近通过',
    FAIL: '最近失败',
    FLAKY: '波动',
    NEVER: '从未执行',
    ERROR: '执行异常',
    QA_GOLDEN: '黄金集',
    QA_BASELINE: '基准集',
    DEV_WORKING: '开发稿',
    ACTIVE: '启用',
    DRAFT: '草稿',
    DISABLED: '停用',
    LOW: '低风险',
    HIGH: '高风险',
    SINGLE: '单轮',
    STATIC_MULTI: '静态多轮',
    DYNAMIC_MULTI: '动态多轮',
  }
  if (field === 'exec_status' || field === 'case_tier' || field === 'status' || field === 'risk_level' || field === 'case_type') {
    return labels[value] ?? value
  }
  if (options?.length) {
    const parts = facetValueParts(value)
    if (parts) {
      if (!parts.length) return '未设置'
      return parts.map((part) => optionLabel(part, options)).join('、')
    }
    return optionLabel(value, options)
  }
  return value
}
