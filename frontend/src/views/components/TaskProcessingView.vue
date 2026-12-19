<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { api } from '../../api'
import { ApiError } from '../../api/client'
import type {
  BatchTask,
  TriageAssignee,
  TriageBulkPayload,
  TriageCluster,
  TriageEvent,
  TriageItem,
  TriageStage,
  TriageSummary,
  TriageUpdatePayload,
} from '../../types'
import EmptyState from '../../components/EmptyState.vue'
import MetricCard from '../../components/MetricCard.vue'
import PaginationBar from '../../components/PaginationBar.vue'
import StatusPill from '../../components/StatusPill.vue'
import { useAuthStore } from '../../stores/auth'
import { useToastStore } from '../../stores/toast'
import { useWorkspaceStore } from '../../stores/workspace'
import { usePermissions } from '../../composables/usePermissions'
import { useConfirm } from '../../composables/useConfirm'
import { errorMessage } from '../../utils/errors'
import { formatDateTime } from '../../utils/format'
import {
  DEFAULT_EXECUTION_QUEUE_QUERY,
  buildTriageProcessingQuery,
  buildTriageQueueRouteQuery,
  createExecutionQueueSnapshot,
  parseTriageProcessingRoute,
  saveExecutionQueueSnapshot,
  triageItemToExecutionQueueRow,
} from '../../utils/executionQueue'
import type { TriageQueueQuery, TriageQueueView } from '../../utils/executionQueue'

const props = defineProps<{ task: BatchTask; refreshKey?: number }>()
const router = useRouter()
const route = useRoute()
const toast = useToastStore()
const auth = useAuthStore()
const workspace = useWorkspaceStore()
const { canInProject } = usePermissions()
const confirm = useConfirm()

const canTriage = computed(
  () => canInProject('task:triage') || canInProject('execution:annotate'),
)

function queryFirst(value: unknown): string {
  if (Array.isArray(value)) return value.length ? String(value[0] ?? '') : ''
  return value === null || value === undefined ? '' : String(value)
}

const clusterContext = computed(() => {
  const tasks = Number(queryFirst(route.query.cluster_tasks))
  const failures = Number(queryFirst(route.query.cluster_failures))
  const taskIds = queryFirst(route.query.cluster_task_ids)
    .split(',')
    .map((item) => Number(item.trim()))
    .filter((item) => Number.isFinite(item) && item > 0)
  if (!Number.isFinite(tasks) || tasks <= 1) {
    return { tasks: 0, failures: 0, taskIds: [] as number[] }
  }
  return {
    tasks,
    failures: Number.isFinite(failures) ? failures : 0,
    taskIds: Array.from(new Set(taskIds)),
  }
})

function clusterRouteQuery(): Record<string, string> {
  const result: Record<string, string> = {}
  const keys = ['cluster_tasks', 'cluster_failures', 'cluster_task_ids'] as const
  for (const key of keys) {
    const value = queryFirst(route.query[key])
    if (value) result[key] = value
  }
  return result
}

function switchClusterTask(taskId: number): void {
  if (!taskId || taskId === props.task.id) return
  const routeName = typeof route.name === 'string' ? route.name : 'task-detail'
  const nextQuery: Record<string, any> = { ...route.query }
  delete nextQuery.focus
  delete nextQuery.triage_page
  void router.push({
    name: routeName,
    params: { ...route.params, id: String(taskId) },
    query: nextQuery,
  })
}

const summary = ref<TriageSummary | null>(null)
const summaryWindowSince = ref<string | null>(null)
const summaryWindowUntil = ref<string | null>(null)
const items = ref<TriageItem[]>([])
const assignees = ref<TriageAssignee[]>([])
const clusters = ref<TriageCluster[]>([])
const total = ref(0)
const loading = ref(false)
const clustersLoading = ref(false)

const INITIAL_TRIAGE_ROUTE = parseTriageProcessingRoute(route.query)
const pageSizeOptions = [20, 50, 100, 200]
const scope = ref<'queue' | 'actionable'>(INITIAL_TRIAGE_ROUTE.query.scope)
const view = ref<'board' | 'table' | 'people' | 'clusters'>(
  INITIAL_TRIAGE_ROUTE.view,
)
const stage = ref(INITIAL_TRIAGE_ROUTE.query.stage)
const assignee = ref(INITIAL_TRIAGE_ROUTE.query.assignee)
const issueType = ref(INITIAL_TRIAGE_ROUTE.query.issue_type)
const errorCode = ref(INITIAL_TRIAGE_ROUTE.query.error_code)
const clusterTag = ref(INITIAL_TRIAGE_ROUTE.query.tag)
const clusterTagUnset = ref(INITIAL_TRIAGE_ROUTE.query.tag_unset)
const clusterIssueUnset = ref(INITIAL_TRIAGE_ROUTE.query.issue_type_unset)
const priority = ref(INITIAL_TRIAGE_ROUTE.query.priority)
const keyword = ref(INITIAL_TRIAGE_ROUTE.query.keyword)
const mine = ref(INITIAL_TRIAGE_ROUTE.query.mine)
const triageRange = ref<'' | '24h' | '7d' | '30d'>(INITIAL_TRIAGE_ROUTE.query.range)
const environmentId = ref<number | null>(INITIAL_TRIAGE_ROUTE.query.environment_id)
const page = ref(INITIAL_TRIAGE_ROUTE.page)
const pageSize = ref(
  pageSizeOptions.includes(INITIAL_TRIAGE_ROUTE.pageSize)
    ? INITIAL_TRIAGE_ROUTE.pageSize
    : 50,
)
const focusExecutionId = ref<number | null>(INITIAL_TRIAGE_ROUTE.focusId)
let focusScrollPending = Boolean(INITIAL_TRIAGE_ROUTE.focusId)
let focusFallbackAttempted = false

const selected = ref<Set<number>>(new Set())
const drawerItem = ref<TriageItem | null>(null)
const drawerEvents = ref<TriageEvent[]>([])
const drawerLoading = ref(false)
const drawerSaving = ref(false)
const drawerForm = ref({
  stage: 'UNASSIGNED' as TriageStage,
  assignee: '',
  priority: 'P1',
  issueType: '',
  rootCause: '',
  note: '',
})
const drawerIssueHint = ref(false)

const showAssign = ref(false)
const assignIds = ref<number[]>([])
const assignStrategy = ref<'SPECIFIC' | 'BALANCE'>('SPECIFIC')
const assignUser = ref('')
const assignSearch = ref('')
const assigning = ref(false)
const bulking = ref(false)
const boardTotals = ref<Record<string, number>>({})
const drawerRef = ref<HTMLElement | null>(null)
const drawerCloseRef = ref<HTMLButtonElement | null>(null)
const assignRef = ref<HTMLElement | null>(null)
const assignCloseRef = ref<HTMLButtonElement | null>(null)
let lastFocused: HTMLElement | null = null

let requestSeq = 0
let summarySeq = 0
let assigneeSeq = 0
let eventSeq = 0
let keywordTimer: number | null = null

const stageMeta: Record<string, { label: string; tone: string; dot: string }> = {
  UNASSIGNED: { label: '待分派', tone: 'bg-rose-50 text-rose-700 border-rose-200', dot: 'bg-rose-400' },
  IN_PROGRESS: { label: '处理中', tone: 'bg-amber-50 text-amber-700 border-amber-200', dot: 'bg-amber-400' },
  PENDING_VERIFY: { label: '待复核', tone: 'bg-sky-50 text-sky-700 border-sky-200', dot: 'bg-sky-400' },
  DONE: { label: '已关闭', tone: 'bg-emerald-50 text-emerald-700 border-emerald-200', dot: 'bg-emerald-400' },
  IGNORED: { label: '无需处理', tone: 'bg-slate-50 text-slate-600 border-slate-200', dot: 'bg-slate-400' },
}
const stageOrder: TriageStage[] = ['UNASSIGNED', 'IN_PROGRESS', 'PENDING_VERIFY', 'DONE']
const boardStages = computed<TriageStage[]>(() =>
  scope.value === 'queue' ? ['UNASSIGNED', 'IN_PROGRESS', 'PENDING_VERIFY'] : [...stageOrder, 'IGNORED'],
)
const visibleBoardStages = computed<TriageStage[]>(() =>
  stage.value
    ? boardStages.value.filter((item) => item === stage.value)
    : boardStages.value,
)
const canReadExecution = computed(() => canInProject('execution:read'))
const stageFilterOptions = computed<TriageStage[]>(() =>
  scope.value === 'queue' ? ['UNASSIGNED', 'IN_PROGRESS', 'PENDING_VERIFY'] : [...stageOrder, 'IGNORED'],
)
const issueOptions = [
  { key: 'CASE', label: '用例问题', cls: 'bg-indigo-50 text-indigo-700 border-indigo-200' },
  { key: 'SYSTEM', label: '系统问题', cls: 'bg-rose-50 text-rose-700 border-rose-200' },
  { key: 'ENVIRONMENT', label: '环境问题', cls: 'bg-amber-50 text-amber-700 border-amber-200' },
  { key: 'DATA', label: '数据问题', cls: 'bg-sky-50 text-sky-700 border-sky-200' },
  { key: 'PROMPT', label: 'Prompt 问题', cls: 'bg-violet-50 text-violet-700 border-violet-200' },
  { key: 'UNKNOWN', label: '未定位', cls: 'bg-slate-50 text-slate-600 border-slate-200' },
]
const priorityOptions = ['P0', 'P1', 'P2']
const teamAssignees = computed(() => assignees.value.filter((item) => item.total > 0))
const unassigned = computed(() => summary.value?.unassigned ?? 0)
const selectedCount = computed(() => selected.value.size)
const boardLimit = 20
const boardPages = ref<Record<string, number>>({})
const boardLoading = ref<Record<string, boolean>>({})
// 滚动中的列：滚动条只在悬停或滚动期间浮现，平时保持隐形
const scrollingBoard = ref<TriageStage | null>(null)
let boardScrollTimer: ReturnType<typeof setTimeout> | null = null

function markBoardScrolling(stageKey: TriageStage): void {
  scrollingBoard.value = stageKey
  if (boardScrollTimer) clearTimeout(boardScrollTimer)
  boardScrollTimer = setTimeout(() => {
    scrollingBoard.value = null
    boardScrollTimer = null
  }, 800)
}
const selectableItems = computed(() =>
  items.value.filter((item) => !['DONE', 'IGNORED'].includes(item.triage.stage)),
)
const allLoadedSelected = computed(
  () =>
    selectableItems.value.length > 0 &&
    selectableItems.value.every((item) => selected.value.has(item.execution.id)),
)

const itemsForStage = (key: TriageStage) => items.value.filter((item) => item.triage.stage === key)

const activeAssigneeName = (username: string | null): string => {
  if (!username) return '未分派'
  return assignees.value.find((item) => item.username === username)?.display_name || username
}

const environmentFilterLabel = computed(() => {
  if (environmentId.value === null) return ''
  if (environmentId.value === 0) return '未绑定环境'
  if (
    props.task.environment_id === environmentId.value &&
    props.task.environment_name
  ) {
    return props.task.environment_name
  }
  return `#${environmentId.value}`
})

const issueMeta = (key: string | null) => issueOptions.find((item) => item.key === key) || null

const waitText = (item: TriageItem): string => {
  const info = item.triage
  if (!info.due_at) return '—'
  const due = new Date(info.due_at).getTime()
  const diff = due - Date.now()
  const abs = Math.abs(diff)
  const hours = abs / 3600000
  const text = hours < 24 ? `${hours.toFixed(1)}h` : `${(hours / 24).toFixed(1)}d`
  return diff < 0 ? `超期 ${text}` : `剩余 ${text}`
}

const isOverdue = (item: TriageItem): boolean => {
  return Boolean(item.triage.due_at && new Date(item.triage.due_at).getTime() < Date.now() && ['UNASSIGNED', 'IN_PROGRESS', 'PENDING_VERIFY'].includes(item.triage.stage))
}

function resetSelection(): void {
  selected.value = new Set()
}

function toggleSelect(id: number): void {
  const next = new Set(selected.value)
  if (next.has(id)) next.delete(id)
  else next.add(id)
  selected.value = next
}

function selectionIds(): number[] {
  return Array.from(selected.value)
}

async function loadSummary(): Promise<void> {
  const seq = ++summarySeq
  summaryWindowSince.value = null
  summaryWindowUntil.value = null
  try {
    const query: { range?: '24h' | '7d' | '30d'; environment_id?: number } = {
      range: triageRange.value || undefined,
    }
    if (environmentId.value !== null) query.environment_id = environmentId.value
    const result = await api.tasks.triageSummary(props.task.id, query)
    if (seq === summarySeq) {
      summary.value = result
      summaryWindowSince.value = result.window_since ?? null
      summaryWindowUntil.value = result.window_until ?? null
    }
  } catch (exc) {
    if (seq === summarySeq) toast.error(errorMessage(exc))
  }
}

async function loadAssignees(): Promise<void> {
  const seq = ++assigneeSeq
  try {
    const result = await api.tasks.triageAssignees(props.task.id)
    if (seq === assigneeSeq) assignees.value = result
  } catch (exc) {
    if (seq === assigneeSeq) toast.error(errorMessage(exc))
  }
}

function currentTriageQuery(): TriageQueueQuery {
  return {
    scope: scope.value,
    stage: stage.value,
    assignee: assignee.value,
    issue_type: issueType.value,
    issue_type_unset: clusterIssueUnset.value,
    error_code: errorCode.value,
    tag: clusterTag.value,
    tag_unset: clusterTagUnset.value,
    priority: priority.value,
    keyword: keyword.value.trim(),
    mine: mine.value,
    range: triageRange.value,
    environment_id: environmentId.value,
  }
}

// R-02：写操作（PATCH / bulk / BALANCE）携带与当前列表一致的环境与时间窗作用域，
// 避免时间窗/环境筛选下钻的处理项在写路径被误判为非最新失败。
function triageWriteScope(): {
  environment_id?: number
  range?: string
  since?: string
  until?: string
} {
  return {
    environment_id: environmentId.value === null ? undefined : environmentId.value,
    range: triageRange.value || undefined,
    ...(summaryWindowSince.value ? { since: summaryWindowSince.value } : {}),
    ...(summaryWindowUntil.value ? { until: summaryWindowUntil.value } : {}),
  }
}

function clearFocusedExecution(): void {
  focusExecutionId.value = null
  focusScrollPending = false
  focusFallbackAttempted = false
}

function applyTriageRoute(): void {
  const parsed = parseTriageProcessingRoute(route.query)
  scope.value = parsed.query.scope
  view.value = parsed.view
  stage.value = parsed.query.stage
  assignee.value = parsed.query.assignee
  issueType.value = parsed.query.issue_type
  clusterIssueUnset.value = parsed.query.issue_type_unset
  errorCode.value = parsed.query.error_code
  clusterTag.value = parsed.query.tag
  clusterTagUnset.value = parsed.query.tag_unset
  priority.value = parsed.query.priority
  keyword.value = parsed.query.keyword
  mine.value = parsed.query.mine
  triageRange.value = parsed.query.range
  environmentId.value = parsed.query.environment_id
  page.value = parsed.page
  pageSize.value = pageSizeOptions.includes(parsed.pageSize) ? parsed.pageSize : 50
  focusExecutionId.value = parsed.focusId
  focusScrollPending = Boolean(parsed.focusId)
  focusFallbackAttempted = false
}

async function syncTriageRoute(
  focusId: number | null = null,
  clearCluster = false,
): Promise<void> {
  const next: Record<string, string> = {}
  Object.entries(route.query).forEach(([key, value]) => {
    if (key.startsWith('triage_') || key === 'focus') return
    if (
      clearCluster &&
      (key === 'cluster_tasks' ||
        key === 'cluster_failures' ||
        key === 'cluster_task_ids')
    ) {
      return
    }
    if (typeof value === 'string') next[key] = value
  })
  Object.assign(
    next,
    buildTriageProcessingQuery({
      page: page.value,
      pageSize: pageSize.value,
      view: view.value,
      query: currentTriageQuery(),
      focusId,
    }),
  )
  const currentKeys = Object.keys(route.query)
  const same =
    Object.keys(next).length === currentKeys.length &&
    currentKeys.every((key) => route.query[key] === next[key])
  if (same) return
  await router.replace({ query: next }).catch(() => undefined)
}

async function scrollToFocusedExecution(): Promise<void> {
  if (!focusExecutionId.value || !focusScrollPending) return
  await nextTick()
  const target = document.querySelector<HTMLElement>(
    `#task-processing-panel [data-execution-id="${focusExecutionId.value}"]`,
  )
  if (target) {
    focusScrollPending = false
    target.scrollIntoView({ block: 'center', behavior: 'smooth' })
    return
  }
  // 看板每列只渲染前 20 张，目标可能不在当前预览区；回退到台账定位。
  if (view.value === 'board' && !focusFallbackAttempted) {
    focusFallbackAttempted = true
    view.value = 'table'
    focusScrollPending = true
    resetSelection()
    void syncTriageRoute(focusExecutionId.value)
    await loadItems()
    return
  }
  focusScrollPending = false
  toast.info('当前用例已不在任务视图的当前筛选结果中')
}

function triageBaseQuery(): {
  scope: 'queue' | 'actionable'
  assignee: string | undefined
  issue_type: string | undefined
  issue_type_unset: boolean | undefined
  error_code: string | undefined
  tag: string | undefined
  tag_unset: boolean | undefined
  priority: string | undefined
  keyword: string | undefined
  mine: boolean
  range: '24h' | '7d' | '30d' | undefined
  environment_id: number | undefined
} {
  return {
    scope: scope.value,
    assignee: assignee.value || undefined,
    issue_type: issueType.value || undefined,
    issue_type_unset: clusterIssueUnset.value || undefined,
    error_code: errorCode.value || undefined,
    tag: clusterTag.value || undefined,
    tag_unset: clusterTagUnset.value || undefined,
    priority: priority.value || undefined,
    keyword: keyword.value.trim() || undefined,
    mine: mine.value,
    range: triageRange.value || undefined,
    environment_id: environmentId.value === null ? undefined : environmentId.value,
  }
}

function boardHasMore(stageKey: TriageStage): boolean {
  return (boardTotals.value[stageKey] ?? 0) > itemsForStage(stageKey).length
}

async function loadMoreBoard(stageKey: TriageStage): Promise<void> {
  if (view.value !== 'board' || boardLoading.value[stageKey] || !props.task.id) return
  if (!boardHasMore(stageKey)) return
  const seq = requestSeq
  boardLoading.value = { ...boardLoading.value, [stageKey]: true }
  const page = (boardPages.value[stageKey] ?? 1) + 1
  try {
    const result = await api.tasks.triageItems(props.task.id, {
      ...triageBaseQuery(),
      stage: stageKey,
      page,
      page_size: boardLimit,
    })
    if (seq !== requestSeq || view.value !== 'board') return
    const known = new Set(items.value.map((item) => item.execution.id))
    const next = result.items.filter((item) => !known.has(item.execution.id))
    items.value = [...items.value, ...next]
    boardPages.value = { ...boardPages.value, [stageKey]: page }
    boardTotals.value = { ...boardTotals.value, [stageKey]: result.total }
    total.value = Object.values(boardTotals.value).reduce((sum, count) => sum + count, 0)
  } catch (exc) {
    if (seq === requestSeq) toast.error(errorMessage(exc))
  } finally {
    boardLoading.value = { ...boardLoading.value, [stageKey]: false }
  }
}

function onBoardScroll(stageKey: TriageStage, event: Event): void {
  const target = event.currentTarget
  if (!(target instanceof HTMLElement)) return
  markBoardScrolling(stageKey)
  if (target.scrollTop + target.clientHeight < target.scrollHeight - 120) return
  void loadMoreBoard(stageKey)
}

async function loadItems(): Promise<void> {
  if (!props.task.id) return
  const seq = ++requestSeq
  loading.value = true
  const baseQuery = triageBaseQuery()
  try {
    if (view.value === 'board') {
      const stages = visibleBoardStages.value
      const results = await Promise.all(
        stages.map((stageKey) =>
          api.tasks.triageItems(props.task.id, {
            ...baseQuery,
            stage: stageKey,
            page: 1,
            page_size: boardLimit,
          }),
        ),
      )
      if (seq !== requestSeq) return
      const totals: Record<string, number> = {}
      const pages: Record<string, number> = {}
      items.value = results.flatMap((result, index) => {
        totals[stages[index]] = result.total
        pages[stages[index]] = 1
        return result.items
      })
      boardTotals.value = totals
      boardPages.value = pages
      boardLoading.value = {}
      total.value = results.reduce((sum, result) => sum + result.total, 0)
      return
    }
    const result = await api.tasks.triageItems(props.task.id, {
      ...baseQuery,
      stage: stage.value || undefined,
      page: page.value,
      page_size: pageSize.value,
    })
    if (seq !== requestSeq) return
    if (page.value > 1 && result.items.length === 0 && result.total > 0) {
      const clamped = Math.max(1, Math.ceil(result.total / pageSize.value))
      if (clamped !== page.value) {
        page.value = clamped
        resetSelection()
        await syncTriageRoute()
        // P2-04：等待内层重载完成，保持 loading 直到实际页码数据返回，避免空态闪烁。
        return await loadItems()
      }
    }
    items.value = result.items
    total.value = result.total
  } catch (exc) {
    if (seq === requestSeq) toast.error(errorMessage(exc))
  } finally {
    if (seq === requestSeq) {
      loading.value = false
      void scrollToFocusedExecution()
    }
  }
}

async function loadClusters(): Promise<void> {
  const seq = ++requestSeq
  clustersLoading.value = true
  try {
    const query: { range?: '24h' | '7d' | '30d'; environment_id?: number } = {
      range: triageRange.value || undefined,
    }
    if (environmentId.value !== null) query.environment_id = environmentId.value
    clusters.value = await api.tasks.triageClusters(props.task.id, query)
  } catch (exc) {
    if (seq === requestSeq) toast.error(errorMessage(exc))
  } finally {
    if (seq === requestSeq) clustersLoading.value = false
  }
}

async function reloadAll(): Promise<void> {
  loading.value = true
  try {
    await Promise.allSettled([loadSummary(), loadAssignees()])
    if (view.value === 'clusters') await loadClusters()
    else await loadItems()
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    loading.value = false
  }
}

function applyFiltersInternal(clearCluster = false): void {
  clearFocusedExecution()
  page.value = 1
  resetSelection()
  void syncTriageRoute(null, clearCluster)
  void loadSummary()
  if (view.value === 'clusters') void loadClusters()
  else void loadItems()
}

function applyFilters(): void {
  applyFiltersInternal(false)
}

function applyClusterDimensionFilters(): void {
  applyFiltersInternal(true)
}

function changeView(next: 'board' | 'table' | 'people' | 'clusters'): void {
  if (view.value === next) return
  view.value = next
  clearFocusedExecution()
  resetSelection()
  page.value = 1
  void syncTriageRoute()
  if (next === 'clusters') void loadClusters()
  else if (next !== 'people') {
    void loadItems()
  }
}

function changeScope(next: 'queue' | 'actionable'): void {
  scope.value = next
  stage.value = ''
  clearFocusedExecution()
  page.value = 1
  resetSelection()
  void syncTriageRoute()
  if (view.value === 'clusters') void loadClusters()
  else void loadItems()
}

function resetFilters(): void {
  stage.value = ''
  assignee.value = ''
  issueType.value = ''
  errorCode.value = ''
  clusterTag.value = ''
  clusterTagUnset.value = false
  clusterIssueUnset.value = false
  priority.value = ''
  keyword.value = ''
  mine.value = false
  triageRange.value = ''
  environmentId.value = null
  clearFocusedExecution()
  page.value = 1
  resetSelection()
  void syncTriageRoute(null, true)
  void loadSummary()
  if (view.value === 'clusters') void loadClusters()
  else void loadItems()
}

function toggleMine(): void {
  mine.value = !mine.value
  if (mine.value) assignee.value = ''
  applyFilters()
}

function onKeywordInput(): void {
  if (keywordTimer) window.clearTimeout(keywordTimer)
  keywordTimer = window.setTimeout(applyFilters, 300)
}

function goPage(next: number): void {
  clearFocusedExecution()
  page.value = next
  resetSelection()
  void syncTriageRoute()
  void loadItems()
}

function changePageSize(size: number): void {
  pageSize.value = size
  clearFocusedExecution()
  page.value = 1
  resetSelection()
  void syncTriageRoute()
  void loadItems()
}

function syncDrawerForm(item: TriageItem): void {
  drawerForm.value = {
    stage: item.triage.stage,
    assignee: item.triage.assignee || '',
    priority: item.triage.priority,
    issueType: item.triage.issue_type || '',
    rootCause: item.triage.root_cause || '',
    note: item.triage.note || '',
  }
}

function openDrawer(item: TriageItem): void {
  lastFocused = document.activeElement instanceof HTMLElement ? document.activeElement : null
  drawerItem.value = item
  drawerEvents.value = []
  drawerIssueHint.value = false
  syncDrawerForm(item)
  void loadEvents(item.execution.id)
  void nextTick(() => drawerCloseRef.value?.focus())
}

async function loadEvents(executionId: number): Promise<void> {
  const seq = ++eventSeq
  drawerLoading.value = true
  try {
    const result = await api.tasks.triageEvents(
      props.task.id,
      executionId,
      triageWriteScope(),
    )
    if (seq !== eventSeq || drawerItem.value?.execution.id !== executionId) return
    drawerEvents.value = result
  } catch (exc) {
    if (seq === eventSeq) toast.error(errorMessage(exc))
  } finally {
    if (seq === eventSeq) drawerLoading.value = false
  }
}

function closeDrawer(): void {
  eventSeq += 1
  drawerItem.value = null
  drawerEvents.value = []
  void nextTick(() => lastFocused?.focus())
}

function trapFocus(event: KeyboardEvent, container: HTMLElement | null): void {
  if (event.key !== 'Tab' || !container) return
  const nodes = Array.from(
    container.querySelectorAll<HTMLElement>(
      'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])',
    ),
  ).filter((el) => el.offsetParent !== null)
  if (!nodes.length) return
  const first = nodes[0]
  const last = nodes[nodes.length - 1]
  if (event.shiftKey && document.activeElement === first) {
    event.preventDefault()
    last.focus()
  } else if (!event.shiftKey && document.activeElement === last) {
    event.preventDefault()
    first.focus()
  }
}

function onDrawerKeydown(event: KeyboardEvent): void {
  trapFocus(event, drawerRef.value)
}

function onAssignKeydown(event: KeyboardEvent): void {
  trapFocus(event, assignRef.value)
}

async function patchItem(item: TriageItem, payload: TriageUpdatePayload): Promise<boolean> {
  if (!canTriage.value) {
    toast.error('没有处理权限')
    return false
  }
  try {
    const updated = await api.tasks.triageUpdate(props.task.id, item.execution.id, {
      ...payload,
      ...triageWriteScope(),
      version: item.triage.version,
    })
    const index = items.value.findIndex((row) => row.execution.id === item.execution.id)
    if (index >= 0) items.value[index] = updated
    if (drawerItem.value?.execution.id === item.execution.id) {
      drawerItem.value = updated
      syncDrawerForm(updated)
      void loadEvents(updated.execution.id)
    }
    await Promise.allSettled([loadSummary(), loadAssignees()])
    if (view.value === 'clusters') await loadClusters()
    else if (view.value !== 'people') await loadItems()
    toast.success('处理状态已更新')
    return true
  } catch (exc) {
    toast.error(errorMessage(exc))
    if (exc instanceof ApiError && exc.status === 409) {
      await Promise.allSettled([loadSummary(), loadAssignees(), loadItems()])
      const fresh = items.value.find((row) => row.execution.id === item.execution.id)
      if (fresh) {
        drawerItem.value = fresh
        syncDrawerForm(fresh)
        void loadEvents(fresh.execution.id)
      } else {
        closeDrawer()
      }
    }
    return false
  }
}

async function moveStage(item: TriageItem, nextStage: TriageStage): Promise<void> {
  if (item.triage.stage === nextStage) return
  if (nextStage === 'UNASSIGNED' && item.triage.assignee) {
    toast.error('已分派用例不能直接移回待分派，请先转派或清空处理人')
    return
  }
  if (nextStage === 'DONE' && !item.triage.issue_type) {
    openDrawer(item)
    drawerIssueHint.value = true
    toast.error('关闭前请先填写问题归属')
    return
  }
  await patchItem(item, { stage: nextStage })
}

async function quickAction(action: 'claim' | 'verify' | 'close' | 'reopen' | 'skip'): Promise<void> {
  const item = drawerItem.value
  if (!item) return
  const payload: TriageUpdatePayload = {}
  if (action === 'claim') {
    payload.stage = 'IN_PROGRESS'
    payload.assignee = item.triage.assignee || auth.username
  } else if (action === 'verify') payload.stage = 'PENDING_VERIFY'
  else if (action === 'close') {
    if (!item.triage.issue_type && !drawerForm.value.issueType) {
      drawerIssueHint.value = true
      toast.error('关闭前请先填写问题归属')
      return
    }
    payload.stage = 'DONE'
    payload.issue_type = drawerForm.value.issueType || item.triage.issue_type
  } else if (action === 'reopen') payload.stage = 'IN_PROGRESS'
  else if (action === 'skip') payload.stage = 'IGNORED'
  await patchItem(item, payload)
}

async function saveDrawer(): Promise<void> {
  const item = drawerItem.value
  if (!item) return
  if (drawerForm.value.stage === 'DONE' && !drawerForm.value.issueType) {
    drawerIssueHint.value = true
    toast.error('关闭前请先填写问题归属')
    return
  }
  drawerSaving.value = true
  const ok = await patchItem(item, {
    stage: drawerForm.value.stage,
    assignee: drawerForm.value.assignee || null,
    priority: drawerForm.value.priority as TriageUpdatePayload['priority'],
    issue_type: drawerForm.value.issueType || null,
    root_cause: drawerForm.value.rootCause || null,
    note: drawerForm.value.note || null,
  })
  if (ok) closeDrawer()
  drawerSaving.value = false
}

async function onDropStage(nextStage: TriageStage, event: DragEvent): Promise<void> {
  event.preventDefault()
  const id = Number(event.dataTransfer?.getData('text/triage-id') || '')
  const item = items.value.find((row) => row.execution.id === id)
  if (item) await moveStage(item, nextStage)
}

function onDragStart(item: TriageItem, event: DragEvent): void {
  event.dataTransfer?.setData('text/triage-id', String(item.execution.id))
  if (event.dataTransfer) event.dataTransfer.effectAllowed = 'move'
}

async function openAssign(ids: number[], strategy: 'SPECIFIC' | 'BALANCE' = 'SPECIFIC'): Promise<void> {
  if (!canTriage.value) {
    toast.error('没有处理权限')
    return
  }
  if (!ids.length) {
    toast.info('没有可分配的用例')
    return
  }
  assignIds.value = ids
  assignStrategy.value = strategy
  assignUser.value = assignees.value.find((item) => item.username === auth.username)?.username || assignees.value[0]?.username || ''
  assignSearch.value = ''
  lastFocused = document.activeElement instanceof HTMLElement ? document.activeElement : null
  showAssign.value = true
  void nextTick(() => assignCloseRef.value?.focus())
}

function closeAssign(): void {
  showAssign.value = false
  void nextTick(() => lastFocused?.focus())
}

async function openAssignUnassigned(): Promise<void> {
  try {
    const ids: number[] = []
    let nextPage = 1
    let expected = 1
    while (ids.length < expected && nextPage <= 25) {
      // R2-02：与 loadSummary / triageBaseQuery 同口径透传时间窗与环境筛选（含 0=未绑定）。
      const result = await api.tasks.triageItems(props.task.id, {
        scope: 'actionable',
        stage: 'UNASSIGNED',
        assignee: 'unassigned',
        range: triageRange.value || undefined,
        environment_id: environmentId.value ?? undefined,
        page: nextPage,
        page_size: 200,
      })
      expected = result.total
      ids.push(...result.items.map((item) => item.execution.id))
      if (!result.items.length) break
      nextPage += 1
    }
    const selected = ids.slice(0, 5000)
    if (expected > 5000 || ids.length > selected.length) {
      toast.info(
        `共 ${expected} 条未处理用例，超出单次分配上限，本次仅选中前 ${selected.length} 条；请缩小时间窗或环境筛选后分批处理`,
      )
    }
    await openAssign(selected, 'BALANCE')
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

function openAssignSelected(): void {
  void openAssign(selectionIds(), 'SPECIFIC')
}

const assigneeChoices = computed(() => {
  const query = assignSearch.value.trim().toLowerCase()
  return assignees.value
    .filter((item) => !query || `${item.username} ${item.display_name} ${item.role_name || ''}`.toLowerCase().includes(query))
    .slice()
    .sort((a, b) => a.open - b.open || a.username.localeCompare(b.username))
})

async function confirmAssign(): Promise<void> {
  if (!canTriage.value) {
    toast.error('没有处理权限')
    return
  }
  if (assigning.value) return
  if (!assignIds.value.length) return
  if (assignStrategy.value === 'SPECIFIC' && !assignUser.value) {
    toast.error('请选择处理人')
    return
  }
  assigning.value = true
  try {
    const payload: TriageBulkPayload = {
      ...triageWriteScope(),
      execution_ids: assignIds.value,
      action: 'assign',
      strategy: assignStrategy.value,
      assignee: assignStrategy.value === 'SPECIFIC' ? assignUser.value : null,
    }
    const result = await api.tasks.triageBulk(props.task.id, payload)
    toast.success(result.message)
    closeAssign()
    resetSelection()
    await reloadAll()
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    assigning.value = false
  }
}

async function bulkAction(action: 'progress' | 'verify' | 'skip'): Promise<void> {
  if (!canTriage.value) {
    toast.error('没有处理权限')
    return
  }
  if (bulking.value || !selectedCount.value) return
  if (action === 'skip') {
    const ok = await confirm({
      title: '批量标记无需处理',
      message: `确认将 ${selectedCount.value} 条用例移出任务队列？`,
      detail: '标记后仍可在台账中重新打开。',
      tone: 'warning',
      confirmText: '确认标记',
    })
    if (!ok) return
  }
  bulking.value = true
  try {
    const result = await api.tasks.triageBulk(props.task.id, {
      ...triageWriteScope(),
      execution_ids: selectionIds(),
      action,
    })
    toast.success(result.message)
    resetSelection()
    await reloadAll()
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    bulking.value = false
  }
}

function selectAllLoaded(): void {
  selected.value = new Set(selectableItems.value.map((item) => item.execution.id))
}

function filterByAssignee(username: string): void {
  assignee.value = username
  mine.value = false
  scope.value = 'actionable'
  clearFocusedExecution()
  page.value = 1
  resetSelection()
  view.value = 'table'
  // 从人员负载下钻到具体处理人时同样结束旧 BatchFailure 聚类上下文，避免横幅误导。
  void syncTriageRoute(null, true)
  void loadItems()
}

function clearTagFilter(): void {
  clusterTag.value = ''
  clusterTagUnset.value = false
  applyClusterDimensionFilters()
}

function clearErrorCodeFilter(): void {
  errorCode.value = ''
  applyClusterDimensionFilters()
}

function clearEnvironmentFilter(): void {
  environmentId.value = null
  applyClusterDimensionFilters()
}

function openCluster(cluster: TriageCluster): void {
  issueType.value = cluster.issue_type || ''
  clusterIssueUnset.value = !cluster.issue_type
  errorCode.value = ''
  clusterTag.value = cluster.tag || ''
  clusterTagUnset.value = !cluster.tag
  keyword.value = ''
  assignee.value = ''
  priority.value = ''
  mine.value = false
  stage.value = ''
  scope.value = 'actionable'
  clearFocusedExecution()
  page.value = 1
  resetSelection()
  view.value = 'table'
  // 切到新的 Triage 聚类时必须清除上一聚类（BatchFailure）的 cluster_* 上下文。
  void syncTriageRoute(null, true)
  void loadItems()
}

function queueShape(): {
  view: TriageQueueView
  page: number
  pageSize: number
  rows: TriageItem[]
} {
  const queueView: TriageQueueView = view.value === 'table' ? 'table' : 'board'
  const queuePage = queueView === 'table' ? page.value : 1
  const queueSize = pageSize.value
  return {
    view: queueView,
    page: queuePage,
    pageSize: queueSize,
    rows: items.value.slice(0, queueSize),
  }
}

function captureTriageQueue(item: TriageItem): {
  view: TriageQueueView
  page: number
  pageSize: number
} {
  const shape = queueShape()
  const snapshot = createExecutionQueueSnapshot({
    source: 'triage',
    projectId: workspace.currentProject?.id ?? 0,
    taskId: props.task.id,
    taskCode: props.task.code,
    query: { ...DEFAULT_EXECUTION_QUEUE_QUERY },
    triageQuery: currentTriageQuery(),
    triageView: shape.view,
    page: shape.page,
    pageSize: shape.pageSize,
    total: total.value,
    rows: shape.rows.map(triageItemToExecutionQueueRow),
    focusId: item.execution.id,
  })
  const cluster = clusterRouteQuery()
  if (Object.keys(cluster).length) {
    ;(snapshot as typeof snapshot & { cluster?: Record<string, string> }).cluster = cluster
  }
  // 看板每列只加载前 20 张；若总共还有更多数据，快照不是完整页，交给 Trace 端重新按页加载。
  if (shape.view === 'table' || shape.rows.length >= total.value) {
    saveExecutionQueueSnapshot(snapshot)
  }
  return shape
}

async function openTrace(item: TriageItem): Promise<void> {
  const shape = captureTriageQueue(item)
  await syncTriageRoute(item.execution.id)
  const queueQuery = buildTriageQueueRouteQuery({
    taskId: props.task.id,
    page: shape.page,
    pageSize: shape.pageSize,
    view: shape.view,
    query: currentTriageQuery(),
    focusId: item.execution.id,
  })
  void router.push({
    name: 'trace',
    params: { projectCode: route.params.projectCode, id: item.execution.id },
    query: {
      execution: String(item.execution.id),
      from: 'processing',
      ...queueQuery,
      ...clusterRouteQuery(),
    },
  })
}

function stageClass(value: string): string {
  return stageMeta[value]?.tone || 'bg-slate-50 text-slate-600 border-slate-200'
}

function stageLabel(value: string): string {
  return stageMeta[value]?.label || value
}

function eventActionLabel(action: string): string {
  return (
    {
      CREATE: '进入队列',
      UPDATE: '更新处理信息',
      START: '认领 / 开始处理',
      SUBMIT: '提交复核',
      CLOSE: '复核通过并关闭',
      REOPEN: '重新打开',
      IGNORE: '标记无需处理',
      ASSIGN: '分派处理人',
      PROGRESS: '开始处理',
      VERIFY: '提交复核',
      SKIP: '标记无需处理',
      TRANSFER: '转派',
      NOTE: '添加备注',
    }[action] || action
  )
}

function resultLabel(item: TriageItem): string {
  return item.execution.status === 'ERROR' ? '执行异常' : item.execution.pass_flag === false ? '未通过' : item.execution.status
}

function formatScore(value: number | null): string {
  return value == null ? '—' : value.toFixed(1)
}

watch(
  () => props.task.id,
  () => {
    applyTriageRoute()
    resetSelection()
    void reloadAll()
  },
  { immediate: true },
)

// 页面级「刷新」按钮：父组件自增 refreshKey 时同步重拉处理视图数据。
watch(
  () => props.refreshKey,
  (next, previous) => {
    if (next === undefined || previous === undefined || next === previous) return
    void reloadAll()
  },
)

onBeforeUnmount(() => {
  if (keywordTimer) window.clearTimeout(keywordTimer)
  if (boardScrollTimer) clearTimeout(boardScrollTimer)
  window.removeEventListener('keydown', handleKeydown)
  requestSeq += 1
})

function handleKeydown(event: KeyboardEvent): void {
  if (event.key !== 'Escape') return
  const target = event.target as HTMLElement | null
  if (target && ['INPUT', 'TEXTAREA', 'SELECT'].includes(target.tagName)) return
  if (showAssign.value) {
    closeAssign()
    return
  }
  if (drawerItem.value) closeDrawer()
}

onMounted(() => window.addEventListener('keydown', handleKeydown))
</script>

<template>
  <div id="task-processing-panel" class="space-y-4" role="tabpanel" aria-labelledby="task-processing-tab">
    <section class="card overflow-hidden">
      <header class="flex flex-wrap items-start justify-between gap-3 border-b border-line px-5 py-4">
        <div>
          <div class="flex flex-wrap items-center gap-2">
            <h2 class="panel-title">任务视图</h2>
            <span class="tag border-indigo-200 bg-indigo-50 text-indigo-700">
              {{ summary?.total ?? 0 }} 条需处理
            </span>
          </div>
          <p class="mt-1 text-xs text-slate-600">
            失败与异常用例默认由用例负责人承接；负责人不可用时进入待分派。
          </p>
        </div>
        <div v-if="canTriage && unassigned" class="flex flex-wrap items-center gap-2">
          <button class="btn-primary btn-xs" @click="openAssignUnassigned">
            分配未处理 {{ unassigned }}
          </button>
        </div>
      </header>

      <div class="grid grid-cols-2 gap-3 px-5 py-4 md:grid-cols-3 xl:grid-cols-5">
        <MetricCard
          label="需处理"
          :value="summary?.total ?? 0"
          hint="失败 / 异常"
          accent="indigo"
        />
        <MetricCard
          label="待分派"
          :value="summary?.counts.unassigned ?? 0"
          hint="负责人不可用"
          accent="rose"
        />
        <MetricCard
          label="在办"
          :value="(summary?.counts.in_progress ?? 0) + (summary?.counts.pending_verify ?? 0)"
          :hint="`处理中 ${summary?.counts.in_progress ?? 0} · 待复核 ${summary?.counts.pending_verify ?? 0}`"
          accent="amber"
        />
        <MetricCard
          label="已关闭"
          :value="summary?.closed ?? 0"
          :hint="`超期 ${summary?.overdue ?? 0} 条`"
          accent="emerald"
        />
        <div class="col-span-2 xl:col-span-1">
          <MetricCard
            class="h-full"
            label="闭环率"
            :value="`${Math.round((summary?.closure_rate ?? 0) * 100)}%`"
            :hint="`占 ${summary?.total ?? 0} 条需处理`"
            accent="sky"
          />
        </div>
      </div>

      <div class="border-t border-line-soft px-5 py-2.5">
        <div class="flex items-center gap-3">
          <div class="h-1 flex-1 overflow-hidden rounded-full bg-slate-100/80">
            <div
              class="h-full rounded-full bg-emerald-400/75 transition-[width] duration-500 ease-out"
              :style="{ width: `${Math.round((summary?.closure_rate ?? 0) * 100)}%` }"
            />
          </div>
          <span class="text-[10px] tabular-nums text-slate-400">
            {{ summary?.closed ?? 0 }} / {{ summary?.total ?? 0 }} 已闭环
          </span>
        </div>
      </div>
    </section>

    <div v-if="clusterContext.tasks > 1" class="rounded-tile border border-indigo-200 bg-indigo-50/70 px-4 py-2.5 text-[11px] text-indigo-800">
      <div class="flex flex-wrap items-center gap-2">
        <span>
          跨 <b>{{ clusterContext.tasks }}</b> 个任务（共 <b>{{ clusterContext.failures }}</b> 条），
          当前查看任务 <b>#{{ task.id }}</b>（<b>{{ total }}</b> 条）
        </span>
        <span class="flex flex-wrap items-center gap-1.5">
          <button
            v-for="taskId in clusterContext.taskIds"
            :key="taskId"
            type="button"
            class="rounded-md border px-2 py-0.5 text-[10px] font-medium"
            :class="taskId === task.id ? 'border-indigo-300 bg-white text-indigo-700' : 'border-indigo-200 bg-indigo-50 text-indigo-500'"
            :aria-pressed="taskId === task.id"
            @click="switchClusterTask(taskId)"
          >
            任务 #{{ taskId }}
          </button>
        </span>
      </div>
    </div>

    <div class="flex flex-wrap items-center gap-2">
      <div class="inline-flex rounded-lg border border-slate-200 bg-slate-50 p-0.5 text-[11px]" role="group" aria-label="数据范围">
        <button class="rounded-md px-2.5 py-1" :aria-pressed="scope === 'queue'" :class="scope === 'queue' ? 'bg-white text-brand shadow-sm font-semibold' : 'text-slate-500 hover:text-slate-700'" title="全部未关闭的需处理项（待分派 / 处理中 / 待复核），可用「只看我的」过滤到本人" @click="changeScope('queue')">
          工作队列
        </button>
        <button class="rounded-md px-2.5 py-1" :aria-pressed="scope === 'actionable'" :class="scope === 'actionable' ? 'bg-white text-brand shadow-sm font-semibold' : 'text-slate-500 hover:text-slate-700'" title="包含已关闭 / 无需处理在内的全部处理记录" @click="changeScope('actionable')">
          全部需处理 {{ summary?.total ?? 0 }}
        </button>
      </div>
      <input v-model="keyword" class="input max-w-[220px]" aria-label="搜索用例编号、名称或标签" placeholder="搜索编号 / 名称 / 标签" @input="onKeywordInput" />
      <select v-model="stage" class="input w-[120px]" aria-label="按处理阶段筛选" @change="applyFilters">
        <option value="">全部阶段</option>
        <option v-for="key in stageFilterOptions" :key="key" :value="key">{{ stageMeta[key].label }}</option>
      </select>
      <select v-model="assignee" class="input w-[132px]" aria-label="按处理人筛选" @change="applyFilters">
        <option value="">全部处理人</option>
        <option value="unassigned">未分派</option>
        <option v-for="item in assignees" :key="item.username" :value="item.username">{{ item.display_name }}</option>
      </select>
      <select v-model="issueType" class="input w-[132px]" aria-label="按问题归属筛选" @change="clusterIssueUnset = false; clusterTag = ''; clusterTagUnset = false; applyClusterDimensionFilters()">
        <option value="">全部问题归属</option>
        <option v-for="item in issueOptions" :key="item.key" :value="item.key">{{ item.label }}</option>
      </select>
      <select v-model="priority" class="input w-[100px]" aria-label="按优先级筛选" @change="applyFilters">
        <option value="">优先级</option>
        <option v-for="item in priorityOptions" :key="item" :value="item">{{ item }}</option>
      </select>
      <select v-model="triageRange" class="input w-[116px]" aria-label="按时间范围筛选" @change="applyClusterDimensionFilters">
        <option value="">全部时间</option>
        <option value="24h">近 24h</option>
        <option value="7d">近 7 天</option>
        <option value="30d">近 30 天</option>
      </select>
      <button v-if="environmentId !== null" class="tag border-sky-200 bg-sky-50 text-sky-700" :aria-label="`清除环境筛选 ${environmentFilterLabel}`" @click="clearEnvironmentFilter">
        环境: {{ environmentFilterLabel }} ✕
      </button>
      <button v-if="clusterTag || clusterTagUnset" class="tag border-indigo-200 bg-indigo-50 text-indigo-700" :aria-label="`清除标签筛选 ${clusterTag || '未打标签'}`" @click="clearTagFilter">
        {{ clusterTag ? `#${clusterTag}` : '未打标签' }} ✕
      </button>
      <button v-if="errorCode" class="tag border-rose-200 bg-rose-50 text-rose-700" :aria-label="`清除错误码筛选 ${errorCode}`" @click="clearErrorCodeFilter">
        错误码 {{ errorCode }} ✕
      </button>
      <button
        class="px-3 py-2 text-sm"
        :class="mine ? 'btn-soft' : 'btn-ghost'"
        :aria-pressed="mine"
        @click="toggleMine"
      >
        只看我的
      </button>
      <button class="btn-ghost px-3 py-2 text-sm" @click="resetFilters">重置</button>
      <span class="flex-1" />
      <div class="inline-flex rounded-lg border border-slate-200 bg-slate-50 p-0.5 text-[11px]" role="group" aria-label="视图切换">
        <button class="rounded-md px-2.5 py-1" :aria-pressed="view === 'board'" :class="view === 'board' ? 'bg-white text-brand shadow-sm font-semibold' : 'text-slate-500 hover:text-slate-700'" @click="changeView('board')">看板</button>
        <button class="rounded-md px-2.5 py-1" :aria-pressed="view === 'table'" :class="view === 'table' ? 'bg-white text-brand shadow-sm font-semibold' : 'text-slate-500 hover:text-slate-700'" @click="changeView('table')">台账</button>
        <button class="rounded-md px-2.5 py-1" :aria-pressed="view === 'clusters'" :class="view === 'clusters' ? 'bg-white text-brand shadow-sm font-semibold' : 'text-slate-500 hover:text-slate-700'" @click="changeView('clusters')">聚类</button>
        <button class="rounded-md px-2.5 py-1" :aria-pressed="view === 'people'" :class="view === 'people' ? 'bg-white text-brand shadow-sm font-semibold' : 'text-slate-500 hover:text-slate-700'" @click="changeView('people')">人员负载</button>
      </div>
    </div>

    <div v-if="loading && !items.length" class="card px-6 py-16 text-center text-sm text-slate-500" role="status" aria-live="polite" aria-busy="true">
      正在加载处理数据…
    </div>

    <div v-else-if="view === 'board'" class="grid gap-3 md:grid-cols-2 h-[calc(100vh-320px)] min-h-[380px]" :class="visibleBoardStages.length >= 5 ? 'xl:grid-cols-5' : visibleBoardStages.length === 4 ? 'xl:grid-cols-4' : 'xl:grid-cols-3'">
      <section v-for="column in visibleBoardStages" :key="column" class="card flex min-h-0 flex-col overflow-hidden" :data-stage="column">
        <header class="flex items-center gap-2 border-b border-line-soft px-3 py-2.5">
          <span class="h-2 w-2 rounded-full" :class="stageMeta[column].dot" />
          <b class="text-xs text-slate-700">{{ stageMeta[column].label }}</b>
          <span class="rounded bg-slate-100 px-1.5 py-0.5 text-[10px] tabular-nums text-slate-500">{{ boardTotals[column] ?? 0 }}</span>
          <button v-if="column === 'UNASSIGNED' && unassigned && canTriage" class="ml-auto text-[10px] text-brand" @click="openAssignUnassigned">分配</button>
        </header>
        <div
          class="board-scroll flex-1 space-y-2 overflow-y-auto p-2"
          :class="{ 'is-scrolling': scrollingBoard === column }"
          :data-board-drop="column"
          @dragover.prevent
          @drop="onDropStage(column, $event)"
          @scroll="onBoardScroll(column, $event)"
        >
          <article
            v-for="item in itemsForStage(column)"
            :key="item.execution.id"
            :data-execution-id="item.execution.id"
            class="cursor-pointer rounded-tile border border-line bg-white p-3 shadow-sm transition hover:-translate-y-px hover:border-slate-300"
            :class="{ 'border-l-2 border-l-rose-300': isOverdue(item), 'ring-2 ring-brand/25': focusExecutionId === item.execution.id }"
            :draggable="canTriage"
            @dragstart="onDragStart(item, $event)"
            @click="openDrawer(item)"
          >
            <div class="flex items-center gap-1.5">
              <input
                v-if="!['DONE', 'IGNORED'].includes(item.triage.stage)"
                type="checkbox"
                class="h-3 w-3 accent-indigo-600"
                :checked="selected.has(item.execution.id)"
                :aria-label="`选择 ${item.execution.case_code}`"
                @click.stop
                @change="toggleSelect(item.execution.id)"
              />
              <span class="rounded border px-1 py-0.5 text-[9px] font-semibold" :class="item.triage.priority === 'P0' ? 'border-rose-200 bg-rose-50 text-rose-700' : item.triage.priority === 'P1' ? 'border-amber-200 bg-amber-50 text-amber-700' : 'border-slate-200 bg-slate-50 text-slate-600'">
                {{ item.triage.priority }}
              </span>
              <span class="font-mono text-[10px] text-slate-500">{{ item.execution.case_code }}</span>
              <span class="ml-auto text-[9px]" :class="isOverdue(item) ? 'font-semibold text-rose-600' : 'text-slate-500'">
                {{ waitText(item) }}
              </span>
            </div>
            <button type="button" class="mt-2 block w-full text-left" @click.stop="openDrawer(item)">
              <span class="line-clamp-2 min-h-8 text-xs font-semibold leading-4 text-slate-800">
                {{ item.execution.case_name || item.execution.case_code }}
              </span>
            </button>
            <div class="mt-2 flex items-center gap-1.5">
              <span class="rounded border px-1 py-0.5 text-[9px]" :class="resultLabel(item) === '执行异常' ? 'border-amber-200 bg-amber-50 text-amber-700' : 'border-rose-200 bg-rose-50 text-rose-700'">
                {{ resultLabel(item) }}
              </span>
              <span v-if="issueMeta(item.triage.issue_type)" class="rounded border px-1 py-0.5 text-[9px]" :class="issueMeta(item.triage.issue_type)?.cls">
                {{ issueMeta(item.triage.issue_type)?.label }}
              </span>
            </div>
            <div class="mt-2 flex items-center gap-1.5 border-t border-dashed border-line-soft pt-2 text-[10px] text-slate-500">
              <span class="grid h-4 w-4 place-items-center rounded-full bg-indigo-50 text-[7px] font-bold text-indigo-600">
                {{ (activeAssigneeName(item.triage.assignee) || '?').slice(0, 1) }}
              </span>
              <span>{{ activeAssigneeName(item.triage.assignee) }}</span>
              <span v-if="item.triage.auto_assigned" class="rounded border border-emerald-200 bg-emerald-50 px-1 text-[8px] text-emerald-700">负责人</span>
              <span class="ml-auto text-slate-500">{{ formatScore(item.execution.total_score) }} 分</span>
            </div>
          </article>
          <div v-if="!itemsForStage(column).length" class="py-10 text-center text-[11px] text-slate-500">当前没有用例</div>
          <div
            v-if="boardLoading[column]"
            class="flex w-full items-center justify-center gap-2 py-3 text-[10px] text-slate-400"
            role="status"
            aria-live="polite"
          >
            <span class="h-3 w-3 animate-spin rounded-full border-2 border-brand-edge border-t-brand" />
            正在加载更多…
          </div>
        </div>
        <button
          v-if="boardHasMore(column)"
          type="button"
          class="flex shrink-0 items-center justify-center gap-1 border-t border-line-soft py-1.5 text-[10px] text-slate-400 transition hover:bg-slate-50 hover:text-brand disabled:cursor-default disabled:hover:bg-transparent"
          :disabled="boardLoading[column]"
          @click="loadMoreBoard(column)"
        >
          <svg class="h-3 w-3" viewBox="0 0 20 20" fill="currentColor" aria-hidden="true">
            <path d="M10 14.5a1 1 0 0 1-.7-.3l-4.5-4.5a1 1 0 0 1 1.4-1.4L10 12.08l3.8-3.78a1 1 0 1 1 1.4 1.4l-4.5 4.5a1 1 0 0 1-.7.3Z" />
          </svg>
          {{ itemsForStage(column).length }} / {{ boardTotals[column] ?? 0 }}
        </button>
      </section>
    </div>

    <section v-else-if="view === 'table'" class="card overflow-hidden">
      <div class="overflow-x-auto">
        <table class="table-shell min-w-[820px]">
          <thead>
            <tr>
              <th class="th w-[4%]">
                <input
                  type="checkbox"
                  class="h-3 w-3 accent-indigo-600"
                  :checked="allLoadedSelected"
                  aria-label="选择当前页可处理用例"
                  @change="allLoadedSelected ? resetSelection() : selectAllLoaded()"
                />
              </th>
              <th class="th w-[28%]">用例</th>
              <th class="th w-[9%]">得分</th>
              <th class="th w-[14%]">处理阶段</th>
              <th class="th w-[12%]">问题归属</th>
              <th class="th w-[8%]">处理人</th>
              <th class="th w-[8%]">优先级</th>
              <th class="th w-[8%]">SLA</th>
              <th class="th w-[9%]" />
            </tr>
          </thead>
          <tbody>
            <tr v-for="item in items" :key="item.execution.id" class="cursor-pointer" :data-execution-id="item.execution.id" :class="{ 'bg-brand-soft/60': focusExecutionId === item.execution.id }" @click="openDrawer(item)">
              <td class="td" @click.stop>
                <input
                  v-if="!['DONE', 'IGNORED'].includes(item.triage.stage)"
                  type="checkbox"
                  class="h-3 w-3 accent-indigo-600"
                  :checked="selected.has(item.execution.id)"
                  :aria-label="`选择 ${item.execution.case_code}`"
                  @change="toggleSelect(item.execution.id)"
                />
              </td>
              <td class="td">
                <div class="flex flex-col gap-0.5">
                  <span class="font-mono text-[10px] text-slate-500">{{ item.execution.case_code }}</span>
                  <button type="button" class="block w-full truncate text-left text-xs font-semibold text-slate-800 hover:text-brand" @click.stop="openDrawer(item)">
                    {{ item.execution.case_name }}
                  </button>
                  <span class="flex gap-1">
                    <span v-for="tag in (item.execution.case_tags || []).slice(0, 2)" :key="tag" class="tag">#{{ tag }}</span>
                  </span>
                </div>
              </td>
              <td class="td whitespace-nowrap">
                <span class="text-xs font-semibold tabular-nums text-slate-700">{{ formatScore(item.execution.total_score) }}</span>
              </td>
              <td class="td">
                <span class="inline-flex items-center gap-1 rounded border px-1.5 py-0.5 text-[10px]" :class="stageClass(item.triage.stage)">
                  <span class="h-1.5 w-1.5 rounded-full" :class="stageMeta[item.triage.stage].dot" />
                  {{ stageLabel(item.triage.stage) }}
                </span>
              </td>
              <td class="td">
                <span v-if="issueMeta(item.triage.issue_type)" class="rounded border px-1.5 py-0.5 text-[10px]" :class="issueMeta(item.triage.issue_type)?.cls">
                  {{ issueMeta(item.triage.issue_type)?.label }}
                </span>
                <span v-else class="text-[10px] text-slate-500">待定位</span>
              </td>
              <td class="td text-[11px] text-slate-600">{{ activeAssigneeName(item.triage.assignee) }}</td>
              <td class="td">
                <span class="rounded border px-1.5 py-0.5 text-[10px]" :class="item.triage.priority === 'P0' ? 'border-rose-200 bg-rose-50 text-rose-700' : item.triage.priority === 'P1' ? 'border-amber-200 bg-amber-50 text-amber-700' : 'border-slate-200 bg-slate-50 text-slate-600'">
                  {{ item.triage.priority }}
                </span>
              </td>
              <td class="td text-[10px]" :class="isOverdue(item) ? 'font-semibold text-rose-600' : 'text-slate-500'">{{ waitText(item) }}</td>
              <td class="td text-right">
                <button v-if="canReadExecution" class="btn-ghost btn-xs" @click.stop="openTrace(item)">Trace</button>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <EmptyState v-if="!loading && !items.length" compact title="当前没有需处理用例" description="调整筛选条件或切换到工作队列。" />
      <PaginationBar
        v-if="total > 0"
        :total="total"
        :page="page"
        :page-size="pageSize"
        :page-size-options="pageSizeOptions"
        :loading="loading"
        @update:page="goPage"
        @update:page-size="changePageSize"
      />
    </section>

    <div v-else-if="view === 'people'" class="space-y-3">
      <div class="grid gap-3 md:grid-cols-2 xl:grid-cols-4">
        <button v-for="item in teamAssignees" :key="item.username" class="card p-4 text-left transition hover:-translate-y-px hover:border-slate-300" @click="filterByAssignee(item.username)">
          <div class="flex items-center gap-2">
            <span class="grid h-9 w-9 place-items-center rounded-full bg-indigo-50 text-xs font-bold text-indigo-600">{{ item.display_name.slice(0, 1) }}</span>
            <div class="min-w-0 flex-1">
              <p class="truncate text-xs font-semibold text-slate-800">{{ item.display_name }}</p>
              <p class="truncate text-[10px] text-slate-500">{{ item.role_name || item.username }}</p>
            </div>
            <div class="text-right">
              <p class="text-xl font-bold tabular-nums text-slate-800">{{ item.open }}</p>
              <p class="text-[9px] text-slate-500">在办</p>
            </div>
          </div>
          <div class="mt-3 flex items-center gap-2">
            <div
              class="h-1.5 flex-1 overflow-hidden rounded-full bg-slate-100"
              role="progressbar"
              :aria-valuenow="item.total ? Math.round((item.done / item.total) * 100) : 0"
              aria-valuemin="0"
              aria-valuemax="100"
              :aria-label="`${item.display_name} 闭环率`"
            >
              <div
                class="h-full rounded-full bg-indigo-500 transition-[width] duration-500"
                :style="{ width: `${item.total ? Math.round((item.done / item.total) * 100) : 0}%` }"
              />
            </div>
            <span class="shrink-0 text-[10px] text-slate-500">
              闭环 <b
                class="text-[11px] font-semibold tabular-nums"
                :class="item.total && item.done >= item.total ? 'text-emerald-600' : 'text-slate-700'"
              >{{ item.total ? Math.round((item.done / item.total) * 100) : 0 }}%</b>
            </span>
          </div>
          <div class="mt-2 flex flex-wrap gap-1 text-[9px]">
            <span class="tag border-amber-200 bg-amber-50 text-amber-700">处理中 {{ item.in_progress }}</span>
            <span class="tag border-sky-200 bg-sky-50 text-sky-700">待复核 {{ item.pending_verify }}</span>
            <span class="tag border-emerald-200 bg-emerald-50 text-emerald-700">已关闭 {{ item.done }}</span>
            <span v-if="item.overdue" class="tag border-rose-200 bg-rose-50 text-rose-700">超期 {{ item.overdue }}</span>
          </div>
        </button>
        <button class="card border-rose-200 bg-gradient-to-br from-white to-rose-50 p-4 text-left" @click="canTriage && openAssignUnassigned()">
          <div class="flex items-center gap-2">
            <span class="grid h-9 w-9 place-items-center rounded-full bg-rose-50 text-xs font-bold text-rose-600">?</span>
            <div class="flex-1">
              <p class="text-xs font-semibold text-slate-800">未分派</p>
              <p class="text-[10px] text-slate-500">负责人缺失，等待手动分派</p>
            </div>
            <div class="text-right">
              <p class="text-xl font-bold tabular-nums text-rose-600">{{ unassigned }}</p>
              <p class="text-[9px] text-slate-500">在办</p>
            </div>
          </div>
          <p class="mt-4 text-[10px] text-slate-500">点击打开分派弹窗，可指定成员或按负载均衡。</p>
        </button>
      </div>
    </div>

    <div v-else class="space-y-3">
      <div class="card flex flex-wrap items-center justify-between gap-2 px-4 py-3">
        <div>
          <h3 class="panel-title">问题聚类</h3>
          <p class="mt-0.5 text-[10px] text-slate-500">按问题归属 + 首个标签聚合，可下钻到台账。</p>
        </div>
        <span class="text-[10px] text-slate-500">共 {{ clusters.length }} 组</span>
      </div>
      <div class="grid gap-3 md:grid-cols-2 xl:grid-cols-3">
        <button v-for="cluster in clusters.slice(0, 30)" :key="cluster.key" class="card p-3 text-left transition hover:-translate-y-px hover:border-slate-300" @click="openCluster(cluster)">
          <div class="flex items-center gap-1.5">
            <span v-if="issueMeta(cluster.issue_type)" class="rounded border px-1.5 py-0.5 text-[9px]" :class="issueMeta(cluster.issue_type)?.cls">{{ issueMeta(cluster.issue_type)?.label }}</span>
            <span v-else class="rounded border border-slate-200 bg-slate-50 px-1.5 py-0.5 text-[9px] text-slate-600">待定位</span>
            <span class="tag">#{{ cluster.tag }}</span>
            <span class="ml-auto text-xs font-bold tabular-nums text-slate-800">{{ cluster.total }}</span>
          </div>
          <div class="mt-2 h-1.5 overflow-hidden rounded-full bg-slate-100">
            <div class="h-full rounded-full bg-emerald-500" :style="{ width: `${cluster.total ? Math.round((cluster.closed / cluster.total) * 100) : 0}%` }" />
          </div>
          <div class="mt-2 flex flex-wrap gap-2 text-[9px] text-slate-500">
            <span>未关闭 {{ cluster.open }}</span>
            <span>已关闭 {{ cluster.closed }}</span>
            <span v-if="cluster.unassigned" class="text-rose-600">未分派 {{ cluster.unassigned }}</span>
            <span v-if="cluster.overdue" class="text-rose-600">超期 {{ cluster.overdue }}</span>
          </div>
        </button>
      </div>
      <EmptyState v-if="!clustersLoading && !clusters.length" compact title="暂无聚类数据" description="当前筛选下没有需处理用例。" />
    </div>

    <div v-if="selectedCount && canTriage" class="sticky bottom-3 z-20 mx-auto flex w-fit flex-wrap items-center gap-2 rounded-xl bg-slate-900 px-3 py-2 text-white shadow-xl" role="status" aria-live="polite">
      <span class="px-1 text-xs"><b>{{ selectedCount }}</b> 条已选</span>
      <button class="rounded-md bg-white/10 px-2 py-1 text-[10px] hover:bg-white/20" :disabled="bulking" @click="openAssignSelected">分派给…</button>
      <button class="rounded-md px-2 py-1 text-[10px] hover:bg-white/10" :disabled="bulking" @click="bulkAction('progress')">开始处理</button>
      <button class="rounded-md px-2 py-1 text-[10px] hover:bg-white/10" :disabled="bulking" @click="bulkAction('verify')">提交复核</button>
      <button class="rounded-md px-2 py-1 text-[10px] text-rose-200 hover:bg-rose-500/20" :disabled="bulking" @click="bulkAction('skip')">无需处理</button>
      <button class="px-2 py-1 text-[10px] text-slate-300 hover:text-white" @click="resetSelection">取消</button>
    </div>
  </div>

  <Teleport to="body">
    <div v-if="drawerItem" class="fixed inset-0 z-40 bg-slate-900/30" @click="closeDrawer" />
    <aside v-if="drawerItem" ref="drawerRef" class="fixed inset-y-0 right-0 z-50 flex w-full max-w-[560px] flex-col bg-white shadow-2xl" role="dialog" aria-modal="true" aria-label="处理详情" @keydown="onDrawerKeydown">
      <header class="flex items-start gap-3 border-b border-line px-5 py-4">
        <div class="min-w-0 flex-1">
          <p class="font-mono text-[10px] text-slate-500">{{ drawerItem.execution.case_code }}</p>
          <h2 class="mt-1 text-base font-semibold text-slate-900">{{ drawerItem.execution.case_name }}</h2>
          <div class="mt-2 flex flex-wrap items-center gap-1.5">
            <StatusPill :status="drawerItem.execution.status" size="sm" />
            <span class="tag">{{ drawerItem.triage.priority }}</span>
            <span v-if="issueMeta(drawerItem.triage.issue_type)" class="tag" :class="issueMeta(drawerItem.triage.issue_type)?.cls">{{ issueMeta(drawerItem.triage.issue_type)?.label }}</span>
            <span v-for="tag in drawerItem.execution.case_tags || []" :key="tag" class="tag">#{{ tag }}</span>
          </div>
        </div>
        <button ref="drawerCloseRef" class="btn-ghost btn-xs" @click="closeDrawer">关闭</button>
      </header>
      <div class="flex-1 space-y-5 overflow-y-auto px-5 py-4">
        <div class="grid grid-cols-4 gap-2">
          <div class="rounded-lg bg-slate-50 p-2"><p class="text-[9px] text-slate-500">得分</p><p class="text-sm font-semibold">{{ formatScore(drawerItem.execution.total_score) }}</p></div>
          <div class="rounded-lg bg-slate-50 p-2"><p class="text-[9px] text-slate-500">轮次</p><p class="text-sm font-semibold">{{ drawerItem.execution.turns_used }}</p></div>
          <div class="rounded-lg bg-slate-50 p-2"><p class="text-[9px] text-slate-500">耗时</p><p class="text-sm font-semibold">{{ drawerItem.execution.latency_ms ? `${(drawerItem.execution.latency_ms / 1000).toFixed(1)}s` : '—' }}</p></div>
          <div class="rounded-lg bg-slate-50 p-2"><p class="text-[9px] text-slate-500">执行时间</p><p class="text-[10px] font-medium">{{ formatDateTime(drawerItem.execution.started_at) }}</p></div>
        </div>

        <div v-if="drawerItem.execution.error_kind" class="rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-[10px] text-amber-800">
          {{ drawerItem.execution.error_kind }}
        </div>

        <div class="space-y-3">
          <div class="flex items-center justify-between">
            <p class="text-[10px] font-semibold uppercase tracking-wider text-slate-500">处理阶段</p>
            <span class="text-[10px]" :class="stageClass(drawerForm.stage)">{{ stageLabel(drawerForm.stage) }}</span>
          </div>
          <div class="grid grid-cols-2 gap-2">
            <label class="label">处理人
              <select v-model="drawerForm.assignee" class="input mt-1">
                <option value="">未分派</option>
                <option v-for="item in assignees" :key="item.username" :value="item.username" :disabled="!item.available">
                  {{ item.display_name }}{{ item.available ? '' : '（已离开项目）' }}
                </option>
              </select>
            </label>
            <label class="label">优先级
              <select v-model="drawerForm.priority" class="input mt-1">
                <option v-for="item in priorityOptions" :key="item" :value="item">{{ item }}</option>
              </select>
            </label>
          </div>
          <label class="label">阶段
            <select v-model="drawerForm.stage" class="input mt-1">
              <option v-for="(meta, key) in stageMeta" :key="key" :value="key">{{ meta.label }}</option>
            </select>
          </label>
          <div class="rounded-lg border p-2.5" :class="drawerIssueHint ? 'border-rose-300 bg-rose-50' : 'border-line bg-slate-50'">
            <div class="mb-2 flex items-center justify-between">
              <p class="text-[10px] font-semibold text-slate-500">问题归属</p>
              <span v-if="drawerIssueHint" class="text-[9px] text-rose-600">关闭前必须选择</span>
            </div>
            <div class="grid grid-cols-3 gap-1.5">
              <button
                v-for="item in issueOptions"
                :key="item.key"
                class="rounded-md border px-1.5 py-1 text-[10px]"
                :aria-pressed="drawerForm.issueType === item.key"
                :class="drawerForm.issueType === item.key ? 'border-indigo-300 bg-indigo-50 font-semibold text-indigo-700' : 'border-line bg-white text-slate-500 hover:border-indigo-200'"
                @click="drawerForm.issueType = item.key; drawerIssueHint = false"
              >
                {{ item.label }}
              </button>
            </div>
          </div>
          <label class="label">根因
            <input v-model="drawerForm.rootCause" class="input mt-1" placeholder="一句话说明根因" />
          </label>
          <label class="label">处理备注
            <textarea v-model="drawerForm.note" class="input mt-1 min-h-[70px]" placeholder="记录定位过程、修复方案或复核结论…" />
          </label>
        </div>

        <div>
          <p class="mb-2 text-[10px] font-semibold uppercase tracking-wider text-slate-500">处理记录</p>
          <p v-if="drawerLoading" class="text-[10px] text-slate-500">加载中…</p>
          <div v-else class="space-y-3 border-l border-line pl-3">
            <div v-for="event in drawerEvents" :key="event.id" class="relative">
              <span class="absolute -left-[17px] top-1 h-2 w-2 rounded-full border-2 border-indigo-300 bg-white" />
              <div class="flex flex-wrap items-center gap-1.5 text-[10px]">
                <b class="text-slate-700">{{ event.actor }}</b>
                <span class="text-slate-500">{{ eventActionLabel(event.action) }}</span>
                <span class="ml-auto text-[9px] text-slate-500">{{ formatDateTime(event.created_at) }}</span>
              </div>
              <p v-if="event.note" class="mt-0.5 text-[10px] text-slate-500">{{ event.note }}</p>
            </div>
          </div>
        </div>
      </div>
      <footer class="flex flex-wrap items-center gap-2 border-t border-line px-5 py-3">
        <button v-if="canReadExecution" class="btn-ghost btn-xs" @click="openTrace(drawerItem)">Trace</button>
        <span class="flex-1" />
        <template v-if="canTriage">
          <button v-if="drawerItem.triage.stage === 'UNASSIGNED'" class="btn-soft btn-xs" @click="quickAction('claim')">认领并开始</button>
          <button v-if="drawerItem.triage.stage === 'IN_PROGRESS'" class="btn-soft btn-xs" @click="quickAction('verify')">提交复核</button>
          <button v-if="drawerItem.triage.stage === 'PENDING_VERIFY'" class="btn-soft btn-xs" @click="quickAction('reopen')">打回处理</button>
          <button v-if="drawerItem.triage.stage === 'DONE' || drawerItem.triage.stage === 'IGNORED'" class="btn-soft btn-xs" @click="quickAction('reopen')">重新打开</button>
          <button v-if="!['DONE', 'IGNORED'].includes(drawerItem.triage.stage)" class="btn-ghost btn-xs text-rose-600" @click="quickAction('skip')">无需处理</button>
          <button class="btn-primary btn-xs" :disabled="drawerSaving" @click="saveDrawer">{{ drawerSaving ? '保存中…' : '保存处理' }}</button>
        </template>
        <span v-else class="text-[10px] text-slate-500">只读：没有处理权限</span>
      </footer>
    </aside>
  </Teleport>

  <Teleport to="body">
    <div v-if="showAssign" class="fixed inset-0 z-50 grid place-items-center bg-slate-900/40 p-4">
      <div ref="assignRef" class="flex max-h-[86vh] w-full max-w-[560px] flex-col overflow-hidden rounded-tile bg-white shadow-2xl" role="dialog" aria-modal="true" aria-label="分配处理人" @keydown="onAssignKeydown">
        <header class="flex items-start justify-between border-b border-line px-5 py-4">
          <div>
            <h2 class="text-base font-semibold text-slate-900">分配处理人</h2>
            <p class="mt-1 text-[10px] text-slate-500">共 {{ assignIds.length }} 条用例；选择指定成员或按当前负载均衡。</p>
          </div>
          <button ref="assignCloseRef" class="btn-ghost btn-xs" @click="closeAssign">关闭</button>
        </header>
        <div class="flex-1 space-y-3 overflow-y-auto p-5">
          <div class="grid grid-cols-2 gap-2">
            <button class="rounded-lg border p-2 text-left text-xs" :aria-pressed="assignStrategy === 'SPECIFIC'" :class="assignStrategy === 'SPECIFIC' ? 'border-indigo-300 bg-indigo-50' : 'border-line'" @click="assignStrategy = 'SPECIFIC'">
              <b>指定处理人</b>
              <span class="mt-0.5 block text-[9px] text-slate-500">全部交给同一位成员</span>
            </button>
            <button class="rounded-lg border p-2 text-left text-xs" :aria-pressed="assignStrategy === 'BALANCE'" :class="assignStrategy === 'BALANCE' ? 'border-indigo-300 bg-indigo-50' : 'border-line'" @click="assignStrategy = 'BALANCE'">
              <b>按负载均衡</b>
              <span class="mt-0.5 block text-[9px] text-slate-500">在办最少者优先轮转</span>
            </button>
          </div>
          <input v-model="assignSearch" class="input" aria-label="搜索处理人姓名或角色" placeholder="搜索姓名 / 角色" />
          <div class="max-h-[280px] overflow-y-auto rounded-lg border border-line">
            <button
              v-for="item in assigneeChoices"
              :key="item.username"
              class="flex w-full items-center gap-2 border-b border-line-soft px-3 py-2 text-left last:border-b-0"
              :aria-pressed="assignStrategy === 'SPECIFIC' && assignUser === item.username"
              :class="assignStrategy === 'SPECIFIC' && assignUser === item.username ? 'bg-indigo-50' : 'hover:bg-slate-50'"
              :disabled="!item.available"
              @click="assignStrategy = 'SPECIFIC'; assignUser = item.username"
            >
              <span class="grid h-7 w-7 place-items-center rounded-full bg-indigo-50 text-[9px] font-bold text-indigo-600">{{ item.display_name.slice(0, 1) }}</span>
              <span class="min-w-0 flex-1">
                <b class="block truncate text-[11px] text-slate-800">{{ item.display_name }}</b>
                <span class="block truncate text-[9px] text-slate-500">{{ item.role_name || item.username }}</span>
              </span>
              <span class="text-[9px] text-slate-500">在办 <b class="text-slate-700">{{ item.open }}</b><span v-if="item.overdue" class="text-rose-600"> · 超期 {{ item.overdue }}</span></span>
            </button>
          </div>
        </div>
        <footer class="flex items-center gap-2 border-t border-line px-5 py-3">
          <span class="text-[10px] text-slate-500">
            <template v-if="assignStrategy === 'BALANCE'">将在 {{ assigneeChoices.length }} 位可用成员间均衡分配</template>
            <template v-else>已选 {{ assigneeChoices.find((item) => item.username === assignUser)?.display_name || '—' }}</template>
          </span>
          <span class="flex-1" />
          <button class="btn-ghost btn-xs" @click="closeAssign">取消</button>
          <button class="btn-primary btn-xs" :disabled="assigning" @click="confirmAssign">{{ assigning ? '分配中…' : `确认分配 ${assignIds.length} 条` }}</button>
        </footer>
      </div>
    </div>
  </Teleport>
</template>
