/**
 * 单笔执行详情逐条翻看：队列快照、路由上下文与边界计算的纯函数。
 *
 * 队列只保存列表展示所需字段，避免把 case_snapshot / 裁判正文等大字段写入
 * sessionStorage。页面、筛选与顺序口径必须与服务端 `GET /tasks/{id}/executions`
 * 保持一致；本模块不重新排序结果。
 */

export type ExecutionSort =
  | ''
  | 'score_desc'
  | 'score_asc'
  | 'latency_desc'
  | 'latency_asc'

export type ExecutionQueueScope = 'all' | 'failed'

export const EXECUTION_QUEUE_STATUS_FILTERS = [
  'PASS',
  'FAIL',
  'ERROR',
  'MAX_TURNS_EXCEEDED',
  'REPETITION_ABORT',
  'ABORTED',
  'RUNNING',
  'PENDING',
] as const

/** 与后端状态口径一致：人工终止 ABORTED 不算测试未通过。 */
export const FAILED_EXECUTION_STATUSES = [
  'FAIL',
  'ERROR',
  'MAX_TURNS_EXCEEDED',
  'REPETITION_ABORT',
] as const

const FAILED_STATUS_SET = new Set<string>(FAILED_EXECUTION_STATUSES)
const SORT_VALUES = new Set<string>(['score_desc', 'score_asc', 'latency_desc', 'latency_asc'])
const SNAPSHOT_VERSION = 1
const SNAPSHOT_TTL_MS = 12 * 60 * 60 * 1000
const STORAGE_PREFIX = 'execNav:v1'

export interface ExecutionQueueQuery {
  latest_per_case: boolean
  status: string
  keyword: string
  mark_status: '' | 'MARKED' | 'UNMARKED'
  min_score: number | null
  max_score: number | null
  sort: ExecutionSort
}

export interface ExecutionQueueRow {
  id: number
  task_id: number | null
  case_id: number | null
  case_code: string | null
  case_name: string | null
  owner: string | null
  status: string
  attempt_no: number
  attempt_count: number
  pass_flag: boolean | null
  total_score: number | null
  latency_ms: number | null
  turns_used: number
  started_at: string
  finished_at: string | null
  error_kind: string | null
  self_check_status: string | null
  manual_issue_type: string | null
  manual_root_cause: string | null
  marked_at: string | null
}

/** CaseExecutionItem / ExecutionDetail 都能安全传给 toExecutionQueueRow。 */
export interface ExecutionQueueRowSource {
  id: number
  task_id: number | null
  case_id?: number | null
  case_code?: string | null
  case_name?: string | null
  owner?: string | null
  status: string
  attempt_no: number
  attempt_count?: number
  pass_flag: boolean | null
  total_score: number | null
  latency_ms: number | null
  turns_used?: number
  started_at?: string
  finished_at?: string | null
  error_kind?: string | null
  self_check_status?: string | null
  manual_issue_type?: string | null
  manual_root_cause?: string | null
  marked_at?: string | null
}

export interface ExecutionQueueSnapshot {
  version: 1
  projectId: number
  taskId: number
  taskCode: string
  query: ExecutionQueueQuery
  pageSize: number
  total: number
  /** page -> 按服务端顺序排列的行；key 使用字符串便于 JSON 往返。 */
  pages: Record<string, ExecutionQueueRow[]>
  focusId: number
  focusPage: number
  focusIndex: number
  failedTotal: number | null
  capturedAt: number
}

export interface ExecutionQueueRouteState {
  taskId: number | null
  page: number
  pageSize: number | null
  focusId: number | null
  scope: ExecutionQueueScope
  query: ExecutionQueueQuery
}

export interface ExecutionQueuePlacement {
  row: ExecutionQueueRow
  page: number
  index: number
}

export interface ExecutionQueuePosition {
  position: number
  total: number
  inScope: boolean
  atStart: boolean
  atEnd: boolean
}

export const DEFAULT_EXECUTION_QUEUE_QUERY: ExecutionQueueQuery = {
  latest_per_case: true,
  status: '',
  keyword: '',
  mark_status: '',
  min_score: null,
  max_score: null,
  sort: '',
}

function first(value: unknown): string {
  if (Array.isArray(value)) return value.length ? String(value[0]) : ''
  if (value === null || value === undefined) return ''
  return String(value)
}

function positiveInt(value: unknown, fallback: number): number {
  const parsed = Number(first(value))
  return Number.isFinite(parsed) && parsed > 0 ? Math.floor(parsed) : fallback
}

function scoreValue(value: unknown): number | null {
  const raw = first(value)
  if (!raw.trim()) return null
  const parsed = Number(raw)
  return Number.isFinite(parsed) && parsed >= 0 && parsed <= 100 ? parsed : null
}

export function isFailedExecution(status?: string | null): boolean {
  return Boolean(status && FAILED_STATUS_SET.has(status))
}

/** 与批量任务详情的「单表执行中优先」排序保持一致。 */
function executionStatusPriority(status?: string | null): number {
  const value = String(status ?? '').toUpperCase()
  if (value === 'RUNNING' || value === 'SANDBOX') return 0
  if (value === 'PENDING' || value === 'QUEUED') return 1
  return 2
}

export function sortExecutionQueueRows<T extends { id: number; status: string }>(
  rows: readonly T[],
  sort: ExecutionSort,
): T[] {
  const next = [...rows]
  // 手动排序（得分 / 时延）时保持服务端顺序，不做执行中归档。
  if (sort) return next
  return next.sort((left, right) => {
    const priority = executionStatusPriority(left.status) - executionStatusPriority(right.status)
    if (priority !== 0) return priority
    return right.id - left.id
  })
}

export function normalizeExecutionQueueQuery(
  input: Partial<ExecutionQueueQuery> = {},
  defaults: ExecutionQueueQuery = DEFAULT_EXECUTION_QUEUE_QUERY,
  raw?: Record<string, unknown>,
): ExecutionQueueQuery {
  const rawQuery = raw ?? {}
  const latestRaw = rawQuery.eq_latest
  const latest =
    latestRaw === undefined || latestRaw === null || first(latestRaw) === ''
      ? input.latest_per_case ?? defaults.latest_per_case
      : !['0', 'false', 'off'].includes(first(latestRaw).toLowerCase())
  const statusRaw = first(rawQuery.eq_status) || input.status || defaults.status
  const status = (EXECUTION_QUEUE_STATUS_FILTERS as readonly string[]).includes(statusRaw)
    ? statusRaw
    : ''
  const markRaw = first(rawQuery.eq_mark) || input.mark_status || defaults.mark_status
  const mark = markRaw === 'MARKED' || markRaw === 'UNMARKED' ? markRaw : ''
  const sortRaw = first(rawQuery.eq_sort) || input.sort || defaults.sort
  return {
    latest_per_case: latest,
    status,
    keyword: (first(rawQuery.eq_keyword) || input.keyword || defaults.keyword).trim().slice(0, 200),
    mark_status: mark,
    min_score:
      first(rawQuery.eq_min) !== '' ? scoreValue(rawQuery.eq_min) : input.min_score ?? defaults.min_score,
    max_score:
      first(rawQuery.eq_max) !== '' ? scoreValue(rawQuery.eq_max) : input.max_score ?? defaults.max_score,
    sort: (SORT_VALUES.has(sortRaw) ? sortRaw : '') as ExecutionSort,
  }
}

export function parseExecutionQueueRoute(
  raw: Record<string, unknown>,
  defaults: ExecutionQueueQuery = DEFAULT_EXECUTION_QUEUE_QUERY,
): ExecutionQueueRouteState {
  const taskId = Number(first(raw.eq_task))
  const focusId = Number(first(raw.focus))
  const pageSizeRaw = Number(first(raw.eq_size))
  return {
    taskId: Number.isFinite(taskId) && taskId > 0 ? taskId : null,
    page: positiveInt(raw.eq_page, 1),
    pageSize:
      Number.isFinite(pageSizeRaw) && pageSizeRaw > 0 && pageSizeRaw <= 200
        ? Math.floor(pageSizeRaw)
        : null,
    focusId: Number.isFinite(focusId) && focusId > 0 ? focusId : null,
    scope: first(raw.eq_scope) === 'failed' ? 'failed' : 'all',
    query: normalizeExecutionQueueQuery({}, defaults, raw),
  }
}

export interface BuildExecutionQueueRouteInput {
  taskId?: number | null
  page: number
  pageSize: number
  scope?: ExecutionQueueScope
  focusId?: number | null
  query: ExecutionQueueQuery
}

/** 写入 URL 的上下文统一使用 eq_ 前缀，避免与 Trace 自身的 status/tab 参数冲突。 */
export function buildExecutionQueueRouteQuery(
  input: BuildExecutionQueueRouteInput,
): Record<string, string> {
  const query = normalizeExecutionQueueQuery(input.query)
  const result: Record<string, string> = {
    eq_page: String(Math.max(1, Math.floor(input.page || 1))),
    eq_size: String(Math.max(1, Math.floor(input.pageSize || 30))),
    eq_latest: query.latest_per_case ? '1' : '0',
  }
  if (input.taskId && input.taskId > 0) result.eq_task = String(input.taskId)
  if (input.focusId && input.focusId > 0) result.focus = String(input.focusId)
  if (query.status) result.eq_status = query.status
  if (query.keyword) result.eq_keyword = query.keyword
  if (query.mark_status) result.eq_mark = query.mark_status
  if (query.min_score !== null) result.eq_min = String(query.min_score)
  if (query.max_score !== null) result.eq_max = String(query.max_score)
  if (query.sort) result.eq_sort = query.sort
  if ((input.scope ?? 'all') === 'failed') result.eq_scope = 'failed'
  return result
}

export function executionQueueQuerySignature(query: ExecutionQueueQuery): string {
  const normalized = normalizeExecutionQueueQuery(query)
  return JSON.stringify([
    normalized.latest_per_case,
    normalized.status,
    normalized.keyword,
    normalized.mark_status,
    normalized.min_score,
    normalized.max_score,
    normalized.sort,
  ])
}

function hashSignature(value: string): string {
  let hash = 2166136261
  for (let index = 0; index < value.length; index += 1) {
    hash ^= value.charCodeAt(index)
    hash = Math.imul(hash, 16777619)
  }
  return (hash >>> 0).toString(36)
}

export function executionQueueStorageKey(
  projectId: number,
  taskId: number,
  query: ExecutionQueueQuery,
): string {
  return `${STORAGE_PREFIX}:${projectId}:${taskId}:${hashSignature(executionQueueQuerySignature(query))}`
}

export function executionQueueApiQuery(query: ExecutionQueueQuery): {
  latest_per_case: boolean
  status: string | undefined
  keyword: string | undefined
  mark_status: 'MARKED' | 'UNMARKED' | undefined
  min_score: number | undefined
  max_score: number | undefined
  sort: Exclude<ExecutionSort, ''> | undefined
} {
  const normalized = normalizeExecutionQueueQuery(query)
  return {
    latest_per_case: normalized.latest_per_case,
    status: normalized.status || undefined,
    keyword: normalized.keyword || undefined,
    mark_status: normalized.mark_status || undefined,
    min_score: normalized.min_score ?? undefined,
    max_score: normalized.max_score ?? undefined,
    sort: normalized.sort ? (normalized.sort as Exclude<ExecutionSort, ''>) : undefined,
  }
}

export function toExecutionQueueRow(item: ExecutionQueueRowSource): ExecutionQueueRow {
  return {
    id: Number(item.id),
    task_id: item.task_id ?? null,
    case_id: item.case_id ?? null,
    case_code: item.case_code ?? null,
    case_name: item.case_name ?? null,
    owner: item.owner ?? null,
    status: String(item.status || ''),
    attempt_no: Number(item.attempt_no || 1),
    attempt_count: Math.max(1, Number(item.attempt_count ?? item.attempt_no ?? 1)),
    pass_flag: item.pass_flag ?? null,
    total_score: item.total_score ?? null,
    latency_ms: item.latency_ms ?? null,
    turns_used: Number(item.turns_used ?? 0),
    started_at: item.started_at ?? '',
    finished_at: item.finished_at ?? null,
    error_kind: item.error_kind ?? null,
    self_check_status: item.self_check_status ?? null,
    manual_issue_type: item.manual_issue_type ?? null,
    manual_root_cause: item.manual_root_cause ?? null,
    marked_at: item.marked_at ?? null,
  }
}

export interface CreateExecutionQueueSnapshotInput {
  projectId: number
  taskId: number
  taskCode?: string
  query: ExecutionQueueQuery
  page: number
  pageSize: number
  total: number
  rows: ExecutionQueueRowSource[]
  focusId: number
  failedTotal?: number | null
}

export function createExecutionQueueSnapshot(
  input: CreateExecutionQueueSnapshotInput,
): ExecutionQueueSnapshot {
  const page = Math.max(1, Math.floor(input.page || 1))
  const pageSize = Math.max(1, Math.floor(input.pageSize || 30))
  const rows = sortExecutionQueueRows(
    input.rows.map(toExecutionQueueRow),
    normalizeExecutionQueueQuery(input.query).sort,
  )
  const focusIndex = Math.max(
    0,
    rows.findIndex((row) => row.id === input.focusId),
  )
  return {
    version: SNAPSHOT_VERSION,
    projectId: Number(input.projectId || 0),
    taskId: Number(input.taskId),
    taskCode: input.taskCode ?? '',
    query: normalizeExecutionQueueQuery(input.query),
    pageSize,
    total: Math.max(0, Number(input.total || 0)),
    // 空页不写入 pages，否则“按 URL 定位”会把空格子误判为已加载页而跳过。
    pages: rows.length ? { [String(page)]: rows } : {},
    focusId: Number(input.focusId),
    focusPage: page,
    focusIndex,
    failedTotal: input.failedTotal ?? null,
    capturedAt: Date.now(),
  }
}

export function mergeExecutionQueuePage(
  snapshot: ExecutionQueueSnapshot,
  page: number,
  rows: ExecutionQueueRowSource[],
  total?: number,
): ExecutionQueueSnapshot {
  const normalizedPage = Math.max(1, Math.floor(page || 1))
  const nextRows = sortExecutionQueueRows(
    rows.map(toExecutionQueueRow),
    snapshot.query.sort,
  )
  const pages = { ...snapshot.pages, [String(normalizedPage)]: nextRows }
  const nextTotal = total === undefined ? snapshot.total : Math.max(0, Number(total))
  const focusInPage = nextRows.findIndex((row) => row.id === snapshot.focusId)
  return {
    ...snapshot,
    total: nextTotal,
    pages,
    focusPage: focusInPage >= 0 ? normalizedPage : snapshot.focusPage,
    focusIndex: focusInPage >= 0 ? focusInPage : snapshot.focusIndex,
  }
}

export function setExecutionQueueFocus(
  snapshot: ExecutionQueueSnapshot,
  id: number,
): ExecutionQueueSnapshot {
  const placement = findExecutionQueuePlacement(snapshot, id)
  if (!placement) return snapshot
  return {
    ...snapshot,
    focusId: id,
    focusPage: placement.page,
    focusIndex: placement.index,
  }
}

export function replaceExecutionQueueRow(
  snapshot: ExecutionQueueSnapshot,
  row: ExecutionQueueRowSource,
): ExecutionQueueSnapshot {
  const nextRow = toExecutionQueueRow(row)
  const placement = findExecutionQueuePlacement(snapshot, nextRow.id)
  if (!placement) return snapshot
  const rows = [...(snapshot.pages[String(placement.page)] ?? [])]
  rows.splice(placement.index, 1, nextRow)
  return {
    ...snapshot,
    pages: { ...snapshot.pages, [String(placement.page)]: rows },
  }
}

export function findExecutionQueuePlacement(
  snapshot: ExecutionQueueSnapshot,
  id: number,
): ExecutionQueuePlacement | null {
  for (const key of Object.keys(snapshot.pages)) {
    const page = Number(key)
    if (!Number.isFinite(page)) continue
    const rows = snapshot.pages[key] ?? []
    const index = rows.findIndex((row) => row.id === id)
    if (index >= 0) return { row: rows[index], page, index }
  }
  return null
}

export function loadedExecutionQueuePlacements(
  snapshot: ExecutionQueueSnapshot,
): ExecutionQueuePlacement[] {
  return Object.keys(snapshot.pages)
    .map(Number)
    .filter((page) => Number.isFinite(page))
    .sort((left, right) => left - right)
    .flatMap((page) => (snapshot.pages[String(page)] ?? []).map((row, index) => ({ row, page, index })))
}

export function scopedExecutionQueuePlacements(
  snapshot: ExecutionQueueSnapshot,
  scope: ExecutionQueueScope,
): ExecutionQueuePlacement[] {
  const rows = loadedExecutionQueuePlacements(snapshot)
  return scope === 'failed' ? rows.filter((item) => isFailedExecution(item.row.status)) : rows
}

export function executionQueuePageCount(snapshot: ExecutionQueueSnapshot): number {
  return Math.max(1, Math.ceil(Math.max(0, snapshot.total) / Math.max(1, snapshot.pageSize)))
}

export function loadedExecutionQueuePageCount(snapshot: ExecutionQueueSnapshot): number {
  return Object.keys(snapshot.pages).length
}

export function executionQueuePosition(
  snapshot: ExecutionQueueSnapshot,
  scope: ExecutionQueueScope,
): ExecutionQueuePosition {
  if (scope === 'failed') {
    const placements = scopedExecutionQueuePlacements(snapshot, 'failed')
    const index = placements.findIndex((item) => item.row.id === snapshot.focusId)
    const loadedAll = loadedExecutionQueuePageCount(snapshot) >= executionQueuePageCount(snapshot)
    return {
      position: index >= 0 ? index + 1 : 0,
      total: snapshot.failedTotal ?? placements.length,
      inScope: index >= 0,
      atStart: index <= 0,
      atEnd: index >= 0 && index === placements.length - 1 && loadedAll,
    }
  }
  const pageRows = snapshot.pages[String(snapshot.focusPage)] ?? []
  const atEnd =
    snapshot.focusPage >= executionQueuePageCount(snapshot) &&
    snapshot.focusIndex >= Math.max(0, pageRows.length - 1)
  return {
    position:
      snapshot.total > 0 ? (snapshot.focusPage - 1) * snapshot.pageSize + snapshot.focusIndex + 1 : 0,
    total: snapshot.total,
    inScope: true,
    atStart: snapshot.focusPage <= 1 && snapshot.focusIndex <= 0,
    atEnd,
  }
}

export function executionQueueFocusRow(snapshot: ExecutionQueueSnapshot): ExecutionQueueRow | null {
  return findExecutionQueuePlacement(snapshot, snapshot.focusId)?.row ?? null
}

export function failedTotalFromTask(task: {
  fail_count?: number | null
  error_count?: number | null
  max_turns_count?: number | null
} | null | undefined): number {
  return Math.max(0, Number(task?.fail_count ?? 0)) +
    Math.max(0, Number(task?.error_count ?? 0)) +
    Math.max(0, Number(task?.max_turns_count ?? 0))
}

export function isDefaultExecutionQueueQuery(query: ExecutionQueueQuery): boolean {
  const normalized = normalizeExecutionQueueQuery(query)
  return (
    normalized.latest_per_case === true &&
    !normalized.status &&
    !normalized.keyword &&
    !normalized.mark_status &&
    normalized.min_score === null &&
    normalized.max_score === null &&
    !normalized.sort
  )
}

export function saveExecutionQueueSnapshot(snapshot: ExecutionQueueSnapshot): void {
  if (typeof window === 'undefined' || !window.sessionStorage) return
  try {
    window.sessionStorage.setItem(
      executionQueueStorageKey(snapshot.projectId, snapshot.taskId, snapshot.query),
      JSON.stringify(snapshot),
    )
  } catch {
    // 隐私模式 / 配额不足时降级为仅内存快照，不影响当前页面翻看。
  }
}

export function readExecutionQueueSnapshot(
  projectId: number,
  taskId: number,
  query: ExecutionQueueQuery,
): ExecutionQueueSnapshot | null {
  if (typeof window === 'undefined' || !window.sessionStorage) return null
  try {
    const raw = window.sessionStorage.getItem(executionQueueStorageKey(projectId, taskId, query))
    if (!raw) return null
    const parsed = JSON.parse(raw) as ExecutionQueueSnapshot
    if (!parsed || parsed.version !== SNAPSHOT_VERSION) return null
    if (parsed.projectId !== projectId || parsed.taskId !== taskId) return null
    if (executionQueueQuerySignature(parsed.query) !== executionQueueQuerySignature(query)) return null
    if (!parsed.capturedAt || Date.now() - parsed.capturedAt > SNAPSHOT_TTL_MS) return null
    if (!parsed.pages || typeof parsed.pages !== 'object') return null
    if (!Number.isFinite(parsed.pageSize) || parsed.pageSize <= 0) return null
    return parsed
  } catch {
    return null
  }
}

export function clearExecutionQueueSnapshot(
  projectId: number,
  taskId: number,
  query: ExecutionQueueQuery,
): void {
  if (typeof window === 'undefined' || !window.sessionStorage) return
  try {
    window.sessionStorage.removeItem(executionQueueStorageKey(projectId, taskId, query))
  } catch {
    // ignore
  }
}

/** 仅用于类型收窄：CaseExecutionItem 与 ExecutionQueueRow 的字段兼容。 */
