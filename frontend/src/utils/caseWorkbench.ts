import type {
  CaseColumnConfig,
  CaseFieldDefinition,
  CaseWorkbenchConfig,
  CaseWorkbenchFilters,
} from '../types'

export const WORKBENCH_STORAGE_KEY = 'agent_eval_case_workbench_v1'

export const SYSTEM_COLUMNS: CaseColumnConfig[] = [
  { key: 'code', label: '用例编号', visible: true, pinned: true, system: true },
  { key: 'name', label: '用例名称', visible: true, pinned: true, system: true },
  { key: 'category_path', label: '分类路径', visible: true, pinned: false, system: true },
  { key: 'case_tier', label: '层级', visible: true, pinned: false, system: true },
  { key: 'status', label: '状态', visible: true, pinned: false, system: true },
  { key: 'priority', label: '优先级', visible: true, pinned: false, system: true },
  { key: 'exec_status', label: '执行态', visible: true, pinned: false, system: true },
  { key: 'pass_rate', label: '通过率', visible: true, pinned: false, system: true },
  { key: 'fail_streak', label: '连败', visible: false, pinned: false, system: true },
  { key: 'last_finished_at', label: '最近执行', visible: true, pinned: false, system: true },
  { key: 'owner', label: '负责人', visible: false, pinned: false, system: true },
  { key: 'tags', label: '标签', visible: false, pinned: false, system: true },
  { key: 'updated_at', label: '更新时间', visible: true, pinned: false, system: true },
]

export function emptyFilters(): CaseWorkbenchFilters {
  return {
    keyword: '',
    categoryId: null,
    includeDescendants: true,
    uncategorized: false,
    caseTier: '',
    riskLevel: '',
    execEnvId: null,
    execStatus: '',
    luckyPassOnly: false,
    customFilters: {},
  }
}

export function defaultWorkbenchConfig(): CaseWorkbenchConfig {
  return {
    filters: emptyFilters(),
    sortBy: 'updated_at',
    sortDir: 'desc',
    layout: 'TABLE',
    density: 'COMFORTABLE',
    groupBy: '',
    columns: SYSTEM_COLUMNS.map((column) => ({ ...column })),
    sidebarVisible: true,
    sidebarWidth: 248,
  }
}

export function buildColumnCatalog(fields: CaseFieldDefinition[]): CaseColumnConfig[] {
  const system = SYSTEM_COLUMNS.map((column) => ({ ...column }))
  const custom = fields.map<CaseColumnConfig>((field) => ({
    key: `custom:${field.key}`,
    label: field.label,
    visible: field.show_in_list,
    pinned: false,
    system: false,
  }))
  return [...system, ...custom]
}

export function serializeWorkbenchConfig(config: CaseWorkbenchConfig): string {
  return JSON.stringify({
    filters: {
      ...config.filters,
      keyword: '',
      customFilters: { ...config.filters.customFilters },
    },
    sortBy: config.sortBy,
    sortDir: config.sortDir,
    layout: config.layout,
    density: config.density,
    groupBy: config.groupBy,
    columns: config.columns.map((column) => ({
      key: column.key,
      visible: column.visible,
      pinned: column.pinned,
    })),
    sidebarVisible: config.sidebarVisible,
    sidebarWidth: config.sidebarWidth,
  })
}

export function isWorkbenchDirty(
  config: CaseWorkbenchConfig,
  savedSnapshot: string | null,
): boolean {
  if (!savedSnapshot) return false
  return serializeWorkbenchConfig(config) !== savedSnapshot
}

export function clampSidebarWidth(width: number): number {
  return Math.min(420, Math.max(200, Math.round(width)))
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

export function toCaseListQuery(
  config: CaseWorkbenchConfig,
  page: number,
  pageSize: number,
): Record<string, string | number | boolean | undefined> {
  const filters = config.filters
  const customFilters = Object.keys(filters.customFilters).length
    ? JSON.stringify(filters.customFilters)
    : undefined
  return {
    page,
    page_size: pageSize,
    keyword: filters.keyword.trim() || undefined,
    category_id: filters.categoryId ?? undefined,
    include_descendants: filters.categoryId !== null ? filters.includeDescendants : undefined,
    uncategorized: filters.uncategorized || undefined,
    case_tier: filters.caseTier || undefined,
    risk_level: filters.riskLevel || undefined,
    exec_env_id: filters.execEnvId ?? undefined,
    exec_status: filters.execStatus || undefined,
    lucky_pass_only: filters.luckyPassOnly || undefined,
    custom_filters: customFilters,
    sort_by: config.sortBy,
    sort_dir: config.sortDir,
  }
}