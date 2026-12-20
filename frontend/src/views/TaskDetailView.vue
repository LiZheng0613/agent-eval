<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { api } from '../api'
import { useConfirm } from '../composables/useConfirm'
import { useTaskEventStream } from '../composables/useTaskEventStream'
import { getToken, notifyAuthExpired, openWebSocket } from '../api/client'
import { matchesAnyKeyword } from '../utils/search'
import EmptyState from '../components/EmptyState.vue'
import MetricCard from '../components/MetricCard.vue'
import PageHeader from '../components/PageHeader.vue'
import PaginationBar from '../components/PaginationBar.vue'
import StatusPill from '../components/StatusPill.vue'
import SwapText from '../components/SwapText.vue'
import BatchMonitor from './components/BatchMonitor.vue'
import MultiTurnAnalyticsPanel from './components/MultiTurnAnalyticsPanel.vue'
import TaskProcessingView from './components/TaskProcessingView.vue'
import MultiRoundExportModal from './components/MultiRoundExportModal.vue'
import TaskCreateModal from './components/TaskCreateModal.vue'
import TaskRuntimeConfigModal from './components/TaskRuntimeConfigModal.vue'
import type {
  BatchTask,
  CaseExecutionItem,
  TaskMetrics,
  TaskMultiTurnAnalytics,
  TaskProgressEvent,
  TaskRetryCandidates,
  TaskRunSummary,
} from '../types'
import { errorMessage } from '../utils/errors'
import { formatDateTime, formatPercent } from '../utils/format'
import { readPageSize, savePageSize } from '../utils/pagination'
import {
  canStopPlanTask,
  isPlanStopped,
  isPlanTask,
  roundLabel,
  stripRoundSuffix,
  taskScheduleLabel,
} from '../utils/schedule'
import { useToastStore } from '../stores/toast'
import { usePermissions } from '../composables/usePermissions'
import { isAbortError, useLatestRequest } from '../composables/useLatestRequest'
import { useWorkspaceStore } from '../stores/workspace'
import {
  buildExecutionQueueRouteQuery,
  createExecutionQueueSnapshot,
  failedTotalFromTask,
  isDefaultExecutionQueueQuery,
  parseExecutionQueueRoute,
  saveExecutionQueueSnapshot,
} from '../utils/executionQueue'
import type { ExecutionQueueQuery } from '../utils/executionQueue'

const route = useRoute()
const router = useRouter()
const toast = useToastStore()
const workspace = useWorkspaceStore()
const { canInProject } = usePermissions()
const confirm = useConfirm()

const rootId = computed(() => Number(route.params.id))
const detailTab = ref<'monitor' | 'processing'>(route.query.tab === 'processing' ? 'processing' : 'monitor')
// 页面级「刷新」同时驱动任务视图重拉分诊数据。
const processingRefreshKey = ref(0)

function switchDetailTab(next: 'monitor' | 'processing'): void {
  if (next === 'processing' && !task.value) return
  detailTab.value = next
  const query = { ...route.query }
  if (next === 'processing') query.tab = 'processing'
  else delete query.tab
  void router.replace({ query }).catch(() => undefined)
}

watch(
  () => route.query.tab,
  (value) => {
    detailTab.value = value === 'processing' ? 'processing' : 'monitor'
  },
)

// 周期计划本身，以及当前展示的执行任务（普通任务就是自身，周期计划是选中的一次派生执行）
const plan = ref<BatchTask | null>(null)
const task = ref<BatchTask | null>(null)
const RUNTIME_EDITABLE_STATUSES = new Set(['RUNNING', 'PENDING', 'SCHEDULED'])
const runtimeConfigTarget = computed<BatchTask | null>(() => {
  const current = task.value
  if (current && RUNTIME_EDITABLE_STATUSES.has(current.status)) return current
  const root = plan.value
  if (root && RUNTIME_EDITABLE_STATUSES.has(root.status)) return root
  return null
})
const metrics = ref<TaskMetrics | null>(null)
const mtAnalytics = ref<TaskMultiTurnAnalytics | null>(null)
const executions = ref<CaseExecutionItem[]>([])

let mtAnalyticsTimer: number | null = null
let lastMtAnalyticsTaskId: number | null = null

async function loadMtAnalytics(taskId: number): Promise<void> {
  try {
    const res = await api.tasks.multiTurnAnalytics(taskId)
    if (task.value?.id === taskId) {
      mtAnalytics.value = res
    }
  } catch {
    // 多轮分析为增强视图，拉取失败不阻塞主监控
  }
}

function scheduleMtAnalytics(taskId: number, immediate: boolean): void {
  if (mtAnalyticsTimer !== null) {
    window.clearTimeout(mtAnalyticsTimer)
    mtAnalyticsTimer = null
  }
  if (immediate) {
    void loadMtAnalytics(taskId)
    return
  }
  mtAnalyticsTimer = window.setTimeout(() => {
    mtAnalyticsTimer = null
    if (task.value?.id === taskId) {
      void loadMtAnalytics(taskId)
    }
  }, 850)
}

watch(
  () => [task.value?.id, task.value?.finished_cases, task.value?.status] as const,
  ([id, _finished, status]) => {
    if (typeof id === 'number' && id > 0) {
      const taskSwitched = id !== lastMtAnalyticsTaskId
      lastMtAnalyticsTaskId = id
      const isTerminal = status !== 'RUNNING' && status !== 'PENDING'
      scheduleMtAnalytics(id, taskSwitched || isTerminal)
    } else {
      lastMtAnalyticsTaskId = null
      if (mtAnalyticsTimer !== null) {
        window.clearTimeout(mtAnalyticsTimer)
        mtAnalyticsTimer = null
      }
      mtAnalytics.value = null
    }
  },
  { immediate: true },
)
const retryCandidates = ref<TaskRetryCandidates | null>(null)
const executionTotal = ref(0)
const EXECUTION_PAGE_SIZE_OPTIONS = [10, 20, 30, 50]
const INITIAL_EXECUTION_QUEUE_ROUTE = parseExecutionQueueRoute(route.query)
const executionPage = ref(INITIAL_EXECUTION_QUEUE_ROUTE.page)
const executionPageSize = ref(
  INITIAL_EXECUTION_QUEUE_ROUTE.pageSize &&
    EXECUTION_PAGE_SIZE_OPTIONS.includes(INITIAL_EXECUTION_QUEUE_ROUTE.pageSize)
    ? INITIAL_EXECUTION_QUEUE_ROUTE.pageSize
    : readPageSize('taskExecutions.pageSize', 30, EXECUTION_PAGE_SIZE_OPTIONS),
)
const latestPerCase = ref(INITIAL_EXECUTION_QUEUE_ROUTE.query.latest_per_case)
const executionStatus = ref(INITIAL_EXECUTION_QUEUE_ROUTE.query.status)
const executionKeyword = ref(INITIAL_EXECUTION_QUEUE_ROUTE.query.keyword)
const executionMarkStatus = ref<string>(INITIAL_EXECUTION_QUEUE_ROUTE.query.mark_status)
const executionMinScore = ref<number | null>(INITIAL_EXECUTION_QUEUE_ROUTE.query.min_score)
const executionMaxScore = ref<number | null>(INITIAL_EXECUTION_QUEUE_ROUTE.query.max_score)
type ExecutionSort = '' | 'score_desc' | 'score_asc' | 'latency_desc' | 'latency_asc'
const executionSort = ref<ExecutionSort>(INITIAL_EXECUTION_QUEUE_ROUTE.query.sort as ExecutionSort)
const focusExecutionId = ref<number | null>(INITIAL_EXECUTION_QUEUE_ROUTE.focusId)
let focusScrollPending = Boolean(INITIAL_EXECUTION_QUEUE_ROUTE.focusId)
let focusRunTaskId: number | null = INITIAL_EXECUTION_QUEUE_ROUTE.taskId
const live = ref(false)
const showCopy = ref(false)
const showRuntimeConfig = ref(false)
const runtimeModalTask = ref<BatchTask | null>(null)
const showRoundsExport = ref(false)
const loading = ref(true)
const notFound = ref(false)
const exporting = ref(false)

// 周期计划的历次执行
const runs = ref<BatchTask[]>([])
const runsTotal = ref(0)
const runsPage = ref(1)
const RUNS_PAGE_SIZE_OPTIONS = [10, 20, 50]
const runsPageSize = ref(readPageSize('taskRuns.pageSize', 10, RUNS_PAGE_SIZE_OPTIONS))
const runsSummary = ref<TaskRunSummary | null>(null)
const runsLoading = ref(false)
const selectedRunId = ref<number | null>(null)

let socket: WebSocket | null = null
let socketTaskId: number | null = null
let socketGeneration = 0
let reconnectTimer: number | null = null
let reconnectAttempts = 0
let candidateRefreshTimer: number | null = null
let terminalReloadTimer: number | null = null
let pageReloadTimer: number | null = null
let planReloadTimer: number | null = null
let planReloadPreferLatest = false
let lastExecutionLoadAt = 0
let unmounted = false
const detailLatest = useLatestRequest()
const rootLatest = useLatestRequest()
const execLatest = useLatestRequest()
const runsLatest = useLatestRequest()
const actionBusy = ref(false)

const isPeriodicPlan = computed(() => Boolean(plan.value))
const runsPageCount = computed(() => Math.max(1, Math.ceil(runsTotal.value / runsPageSize.value)))
const planActive = computed(
  () => Boolean(plan.value?.schedule_active && plan.value.status === 'SCHEDULED'),
)
/** 计划是否已被手动停止。 */
const planStopped = computed(() => isPlanStopped(plan.value))

function isPeriodic(task: BatchTask): boolean {
  return ['DAILY', 'WEEKLY'].includes(task.schedule_type)
}

/** 需要以「计划 + 历次执行」视角展示：周期计划或连续多轮任务的本体。

 * 计划派生的批次（schedule_source_id 非空）只是链上的一轮，
 * 不应再以「计划 + 历次执行」视角展示。
 */
function isMultiRunRoot(task: BatchTask): boolean {
  return (
    task.schedule_source_id == null &&
    (isPlanTask(task) || (task.repeat_rounds ?? 1) > 1)
  )
}

const isSchedulePlan = computed(
  () => Boolean(plan.value && plan.value.schedule_type !== 'IMMEDIATE'),
)
/** 计划是否仍有可停止的内容：等待触发、执行中，或轮次链继续。 */
const planStoppable = computed(() => canStopPlanTask(plan.value))
const planHeading = computed(() => {
  const current = plan.value
  if (!current) return '批量任务'
  if (isPeriodic(current)) return '周期计划'
  if (current.schedule_type === 'SCHEDULED') return '定时计划'
  return '连续多轮任务'
})
const planRounds = computed(() => Math.max(1, plan.value?.repeat_rounds ?? 1))
/** 链根展示状态：不能直接拿根行 status（第 1 轮结束根行会是 COMPLETED）。 */
const planDisplayStatus = computed(
  () => plan.value?.chain_status ?? plan.value?.active_run_status ?? plan.value?.status ?? '',
)
const planHint = computed(() => {
  const current = plan.value
  if (!current) return ''
  if (planStopped.value) {
    return '计划已停止，后续触发已取消，当前批次已终止；已生成的执行记录保留。'
  }
  if (!isSchedulePlan.value) {
    return planRounds.value > 1
      ? `连续 ${planRounds.value} 轮执行：每轮跑完后立即自动开始下一轮，各轮独立保留结果。`
      : '创建后立即开始执行。'
  }
  if (planActive.value) {
    if (planRounds.value > 1) {
      return isPeriodic(current)
        ? `计划生效中，到点会连续执行 ${planRounds.value} 轮：上一轮结束后立即开始下一轮。`
        : `计划生效中，到点后自动连续执行 ${planRounds.value} 轮：上一轮结束后立即开始下一轮。`
    }
    return isPeriodic(current)
      ? '计划生效中，按周期到点自动触发执行。'
      : '计划生效中，到点后自动触发执行一次。'
  }
  if (current.last_run_at) {
    return `计划已触发${planRounds.value > 1 ? `，连续执行 ${planRounds.value} 轮` : ''}；历史执行见下方列表，可查看每一轮结果。`
  }
  return '计划已停止，不再自动触发；启用后可手动立即执行，已生成的历史执行不受影响。'
})

function planTypeLabel(type: BatchTask['schedule_type']): string {
  if (type === 'DAILY') return '每天定时'
  if (type === 'WEEKLY') return '每周定时'
  if (type === 'SCHEDULED') return '指定时间'
  return '立即执行'
}

function reportError(exc: unknown): void {
  // 主动取消 / 被新请求打断不是业务错误，静默忽略。
  if (isAbortError(exc)) return
  toast.error(errorMessage(exc))
}

function executionQuery() {
  return {
    page: executionPage.value,
    page_size: executionPageSize.value,
    latest_per_case: latestPerCase.value,
    status: executionStatus.value || undefined,
    keyword: executionKeyword.value.trim() || undefined,
    mark_status: (executionMarkStatus.value || undefined) as
      | 'MARKED'
      | 'UNMARKED'
      | undefined,
    min_score: executionMinScore.value ?? undefined,
    max_score: executionMaxScore.value ?? undefined,
    sort: executionSort.value || undefined,
  }
}

function currentExecutionQueueQuery(): ExecutionQueueQuery {
  return {
    latest_per_case: latestPerCase.value,
    status: executionStatus.value,
    keyword: executionKeyword.value.trim(),
    mark_status: (executionMarkStatus.value || '') as ExecutionQueueQuery['mark_status'],
    min_score: executionMinScore.value,
    max_score: executionMaxScore.value,
    sort: executionSort.value,
  }
}

/** 从执行详情返回时按 URL 恢复页码、筛选与待高亮的执行行。 */
function hydrateExecutionQueueFromRoute(): void {
  const parsed = parseExecutionQueueRoute(route.query)
  executionPage.value = parsed.page
  if (parsed.pageSize && EXECUTION_PAGE_SIZE_OPTIONS.includes(parsed.pageSize)) {
    executionPageSize.value = parsed.pageSize
  }
  latestPerCase.value = parsed.query.latest_per_case
  executionStatus.value = parsed.query.status
  executionKeyword.value = parsed.query.keyword
  executionMarkStatus.value = parsed.query.mark_status
  executionMinScore.value = parsed.query.min_score
  executionMaxScore.value = parsed.query.max_score
  executionSort.value = parsed.query.sort as ExecutionSort
  focusExecutionId.value = parsed.focusId
  focusScrollPending = Boolean(parsed.focusId)
  focusRunTaskId = parsed.taskId
}

/** 把当前执行列表上下文同步到 URL；其余非 eq_ 参数保持不变。 */
async function syncExecutionQueryUrl(focusId: number | null = null): Promise<void> {
  const next: Record<string, string> = {}
  Object.entries(route.query).forEach(([key, value]) => {
    if (key.startsWith('eq_') || key === 'focus') return
    if (typeof value === 'string') next[key] = value
  })
  Object.assign(
    next,
    buildExecutionQueueRouteQuery({
      taskId: task.value?.id ?? null,
      page: executionPage.value,
      pageSize: executionPageSize.value,
      query: currentExecutionQueueQuery(),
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

function captureExecutionQueue(executionId: number): void {
  if (!task.value) return
  const index = executions.value.findIndex((item) => item.id === executionId)
  if (index < 0) return
  const query = currentExecutionQueueQuery()
  const snapshot = createExecutionQueueSnapshot({
    projectId: workspace.currentProject?.id ?? 0,
    taskId: task.value.id,
    taskCode: task.value.code,
    query,
    page: executionPage.value,
    pageSize: executionPageSize.value,
    total: executionTotal.value,
    rows: executions.value,
    focusId: executionId,
    failedTotal: isDefaultExecutionQueueQuery(query) ? failedTotalFromTask(task.value) : null,
  })
  saveExecutionQueueSnapshot(snapshot)
}

async function scrollToFocusedExecution(): Promise<void> {
  if (!focusExecutionId.value || !focusScrollPending) return
  await nextTick()
  const row = document.querySelector<HTMLElement>(
    `tr[data-execution-id="${focusExecutionId.value}"]`,
  )
  if (!row) return
  focusScrollPending = false
  row.scrollIntoView({ block: 'center', behavior: 'smooth' })
}

function matchesExecutionFilters(item: CaseExecutionItem): boolean {
  if (executionStatus.value && item.status !== executionStatus.value) return false
  const score = item.total_score
  if (executionMinScore.value !== null) {
    if (score === null || score === undefined || score < executionMinScore.value) return false
  }
  if (executionMaxScore.value !== null) {
    if (score === null || score === undefined || score > executionMaxScore.value) return false
  }
  const marked = Boolean(item.manual_issue_type || item.manual_root_cause || item.marked_at)
  if (executionMarkStatus.value === 'MARKED' && !marked) return false
  if (executionMarkStatus.value === 'UNMARKED' && marked) return false
  if (!executionKeyword.value.trim()) return true
  return matchesAnyKeyword(executionKeyword.value, [
    item.case_code,
    item.case_name,
    item.case_description,
    item.owner,
    ...(item.case_tags ?? []),
  ])
}

function sortExecutions(): void {
  const sort = executionSort.value
  if (!sort) return
  const byLatency = sort === 'latency_desc' || sort === 'latency_asc'
  const direction = sort.endsWith('_asc') ? 1 : -1
  executions.value = [...executions.value].sort((left, right) => {
    const leftValue = byLatency ? left.latency_ms : left.total_score
    const rightValue = byLatency ? right.latency_ms : right.total_score
    // 空值与后端 nulls_last 口径一致：升序降序都排在最后。
    if (leftValue === null || leftValue === undefined) {
      return rightValue === null || rightValue === undefined ? right.id - left.id : 1
    }
    if (rightValue === null || rightValue === undefined) return -1
    return (leftValue - rightValue) * direction || right.id - left.id
  })
}

function runProgress(run: BatchTask): number {
  if (!run.total_cases) return 0
  return Math.min(100, Math.round((run.finished_cases / run.total_cases) * 100))
}

function runPassRate(run: BatchTask): string {
  if (!run.finished_cases) return '—'
  return formatPercent((run.pass_count / run.finished_cases) * 100, 1)
}

// ---------------------------------------------------------- 数据加载
async function loadRuns(preferLatest = false): Promise<boolean> {
  const current = plan.value
  if (!current) return false
  const intendedRootId = rootId.value
  const isCurrentPlan = () =>
    rootId.value === intendedRootId && plan.value?.id === current.id
  const run = runsLatest.begin()
  runsLoading.value = true
  try {
    const data = await api.tasks.runs(current.id, {
      page: runsPage.value,
      page_size: runsPageSize.value,
    })
    if (!run.isLatest() || !isCurrentPlan()) return false
    runs.value = data.items
    runsTotal.value = data.total
    runsSummary.value = data.summary
    const hasActiveOnPage = data.items.some((item) =>
      ['RUNNING', 'PENDING'].includes(item.status),
    )
    if (preferLatest && !hasActiveOnPage && runsPage.value !== 1) {
      // 当前页没有活动轮次：回到第一页再找一次，避免新轮次开始后页面不跟随。
      runsPage.value = 1
      runsLoading.value = false
      return await loadRuns(true)
    }
    const onPage = data.items.some((item) => item.id === selectedRunId.value)
    if (preferLatest || !onPage) {
      const preferred =
        data.items.find((item) => ['RUNNING', 'PENDING'].includes(item.status)) ??
        data.items[0]
      if (preferred) {
        if (!run.isLatest() || !isCurrentPlan()) return false
        const needsForce =
          selectedRunId.value === preferred.id &&
          (task.value?.status !== preferred.status ||
            (['RUNNING', 'PENDING'].includes(preferred.status) && !socket))
        await selectRun(preferred.id, false, needsForce)
        return true
      }
      if (!run.isLatest() || !isCurrentPlan()) return false
      selectedRunId.value = null
      task.value = null
      metrics.value = null
      executions.value = []
      executionTotal.value = 0
    }
    return true
  } catch (exc) {
    if (!run.isLatest() || isAbortError(exc)) return false
    if (!isCurrentPlan()) return false
    reportError(exc)
    return false
  } finally {
    if (run.isLatest()) runsLoading.value = false
  }
}

async function loadTaskDetail(id: number, prefetched?: BatchTask): Promise<void> {
  const intendedRootId = rootId.value
  const run = detailLatest.begin()
  try {
    const [detail, taskMetrics, executionPageData, candidates] = await Promise.all([
      // loadRoot 已为普通任务取过详情时直接复用，避免同一 id 请求两次。
      prefetched ?? api.tasks.get(id, run.signal),
      api.tasks.metrics(id),
      api.tasks.executions(id, executionQuery()),
      // 可重试候选仅用于批量勾选；老版本后端没有该接口时不阻塞详情加载。
      api.tasks.retryCandidates(id).catch(() => null),
    ])
    if (!run.isLatest() || rootId.value !== intendedRootId) return
    task.value = detail
    metrics.value = taskMetrics
    executions.value = executionPageData.items
    executionTotal.value = executionPageData.total
    retryCandidates.value = candidates
    if (!run.isLatest() || rootId.value !== intendedRootId) return
    lastExecutionLoadAt = Date.now()
    patchRun(detail)
    syncLive(detail)
    void scrollToFocusedExecution()
  } catch (exc) {
    // 被更新的请求打断属于正常竞态，不弹错误；其余异常继续交给调用方处理。
    if (
      isAbortError(exc) ||
      !run.isLatest() ||
      rootId.value !== intendedRootId
    ) {
      return
    }
    throw exc
  }
}

async function loadRoot(): Promise<void> {
  const id = rootId.value
  if (!Number.isFinite(id) || id <= 0) {
    notFound.value = true
    loading.value = false
    return
  }
  const run = rootLatest.begin()
  loading.value = true
  notFound.value = false
  try {
    const detail = await api.tasks.get(id, run.signal)
    if (!run.isLatest() || rootId.value !== id) return
    if (isMultiRunRoot(detail)) {
      detailLatest.cancel()
      execLatest.cancel()
      plan.value = detail
      runsPage.value = 1
      selectedRunId.value = null
      await loadRuns(true)
    } else {
      plan.value = null
      runs.value = []
      runsSummary.value = null
      runsTotal.value = 0
      selectedRunId.value = null
      await loadTaskDetail(id, detail)
    }
  } catch (exc) {
    if (!run.isLatest() || isAbortError(exc) || rootId.value !== id) return
    plan.value = null
    task.value = null
    metrics.value = null
    executions.value = []
    runs.value = []
    runsSummary.value = null
    runsTotal.value = 0
    notFound.value = true
    reportError(exc)
  } finally {
    if (run.isLatest()) loading.value = false
  }
}

function patchRun(next: BatchTask): void {
  const index = runs.value.findIndex((item) => item.id === next.id)
  if (index >= 0) runs.value.splice(index, 1, next)
}

function syncLive(detail: BatchTask): void {
  if (['RUNNING', 'PENDING'].includes(detail.status)) {
    connectSocket(detail.id)
  } else {
    disconnectSocket()
  }
}

function schedulePageReload(taskId: number): void {
  if (pageReloadTimer !== null) return
  pageReloadTimer = window.setTimeout(() => {
    pageReloadTimer = null
    if (!unmounted && task.value?.id === taskId) {
      void loadExecutions(taskId)
    }
  }, 500)
}

function patchExecutionAnnotation(next: CaseExecutionItem): void {
  const idx = executions.value.findIndex((item) => item.id === next.id)
  if (idx < 0) return
  const prev = executions.value[idx]
  executions.value.splice(idx, 1, {
    ...prev,
    ...next,
    attempt_count: Math.max(prev.attempt_count ?? 1, next.attempt_count ?? next.attempt_no ?? 1),
  })
}

function trimExecutionPage(): void {
  if (executions.value.length <= executionPageSize.value) return
  if (!executionSort.value) {
    const active = executions.value.filter((item) => ['RUNNING', 'PENDING', 'QUEUED'].includes(item.status))
    const settled = executions.value.filter((item) => !['RUNNING', 'PENDING', 'QUEUED'].includes(item.status))
    executions.value = [...active, ...settled].slice(0, executionPageSize.value)
    return
  }
  executions.value = executions.value.slice(0, executionPageSize.value)
}

function applyEvent(event: TaskProgressEvent): void {
  if (event.type === 'ping') return
  // 入口统一校验 task_id，彻底杜绝切换轮次瞬间旧连接残余帧污染新轮次
  if (!task.value || event.task_id !== task.value.id) return
  // 人工标记事件仅更新对应执行记录行，绝不污染任务状态或触发断连/切轮
  if (event.type === 'execution_annotation') {
    if (event.execution) patchExecutionAnnotation(event.execution)
    return
  }
  const currentTaskId = task.value.id
  if (event.metrics) metrics.value = event.metrics
  if (event.status) task.value.status = event.status
  if (event.control_state) task.value.control_state = event.control_state
  if (typeof event.finished_cases === 'number') task.value.finished_cases = event.finished_cases
  if (typeof event.total_cases === 'number') task.value.total_cases = event.total_cases
  if (typeof event.finished_cases === 'number' || typeof event.total_cases === 'number') {
    task.value.unfinished_cases = Math.max(
      0,
      task.value.total_cases - task.value.finished_cases,
    )
  }
  if (typeof event.pass_count === 'number') task.value.pass_count = event.pass_count
  if (typeof event.fail_count === 'number') task.value.fail_count = event.fail_count
  if (typeof event.error_count === 'number') task.value.error_count = event.error_count
  if (typeof event.max_turns_count === 'number') task.value.max_turns_count = event.max_turns_count
  if (event.retrying_cases) task.value.retrying_cases = event.retrying_cases
  patchRun({ ...task.value })

  if (event.execution) {
    const next = event.execution
    const executionFinished = !['RUNNING', 'PENDING', 'QUEUED'].includes(next.status)
    // 单用例重试完成时后端会推送该用例的最新执行结果，同步移除「重试中」
    // 标记；开始执行的 RUNNING 事件不能提前移除，否则按钮会误判为可再次重试。
    if (next.source === 'RETRY' && executionFinished && task.value?.retrying_cases?.length) {
      task.value.retrying_cases = task.value.retrying_cases.filter(
        (id) => id !== next.case_id,
      )
      patchRun({ ...task.value })
    }
    // 用例重试结束后更新「按状态勾选」的候选清单（合并短时间内的多次完成事件）。
    if (next.source === 'RETRY' && executionFinished) scheduleCandidateRefresh()
    const visible = matchesExecutionFilters(next)
    if (executionPage.value > 1) {
      // 非第 1 页不做头部强插（避免挤掉本页行并虚增 executionTotal），就地更新已在本页的行或节流重拉
      const idx = latestPerCase.value
        ? executions.value.findIndex((item) => item.case_id === next.case_id)
        : executions.value.findIndex((item) => item.id === next.id)
      if (idx >= 0 && visible) {
        const prev = executions.value[idx]
        executions.value.splice(idx, 1, {
          ...next,
          attempt_count: latestPerCase.value
            ? Math.max(prev.attempt_count ?? 1, next.attempt_no)
            : next.attempt_count,
        })
      } else if (idx >= 0 || visible) {
        schedulePageReload(currentTaskId)
      }
    } else if (latestPerCase.value) {
      const index = executions.value.findIndex((item) => item.case_id === next.case_id)
      if (index >= 0) {
        if (visible) {
          const current = executions.value[index]
          executions.value.splice(index, 1, {
            ...next,
            attempt_count: Math.max(current.attempt_count ?? 1, next.attempt_no),
          })
        } else {
          executions.value.splice(index, 1)
          executionTotal.value = Math.max(0, executionTotal.value - 1)
        }
      } else if (visible) {
        executions.value.unshift({ ...next, attempt_count: Math.max(1, next.attempt_no) })
        // 仅在首次尝试或总量未知时增量，避免重试已在其他页的用例导致 executionTotal > total_cases
        if (next.attempt_no <= 1) {
          executionTotal.value = Math.min(task.value.total_cases || executionTotal.value + 1, executionTotal.value + 1)
        } else {
          schedulePageReload(currentTaskId)
        }
      }
      trimExecutionPage()
    } else {
      const index = executions.value.findIndex((item) => item.id === next.id)
      if (index >= 0) {
        if (visible) executions.value.splice(index, 1, next)
        else {
          executions.value.splice(index, 1)
          executionTotal.value = Math.max(0, executionTotal.value - 1)
        }
      } else if (visible) {
        executions.value.unshift(next)
        executionTotal.value += 1
      }
      trimExecutionPage()
    }
    sortExecutions()
  }

  if (event.status && ['COMPLETED', 'ABORTED', 'FAILED'].includes(event.status)) {
    disconnectSocket()
    if (isPeriodicPlan.value) {
      // 多轮/周期计划：切到下一轮（RUNNING/PENDING 优先），不能停在刚结束的这一轮。
      schedulePlanReload(true)
    } else {
      if (terminalReloadTimer !== null) window.clearTimeout(terminalReloadTimer)
      terminalReloadTimer = window.setTimeout(() => {
        terminalReloadTimer = null
        if (unmounted) return
        void loadRoot()
      }, 500)
    }
  }
}

function applyTaskSummary(event: TaskProgressEvent): void {
  const current = task.value
  if (!current || event.task_id !== current.id) return
  if (event.status) current.status = event.status
  if (event.control_state) current.control_state = event.control_state
  if (typeof event.finished_cases === 'number') current.finished_cases = event.finished_cases
  if (typeof event.total_cases === 'number') current.total_cases = event.total_cases
  if (typeof event.pass_count === 'number') current.pass_count = event.pass_count
  if (typeof event.fail_count === 'number') current.fail_count = event.fail_count
  if (typeof event.error_count === 'number') current.error_count = event.error_count
  if (typeof event.max_turns_count === 'number') current.max_turns_count = event.max_turns_count
  if (event.retrying_cases) current.retrying_cases = event.retrying_cases
  if (event.schedule_active !== undefined && event.schedule_active !== null) {
    current.schedule_active = event.schedule_active
  }
  if (event.next_run_at !== undefined) current.next_run_at = event.next_run_at
  if (event.last_run_at !== undefined) current.last_run_at = event.last_run_at
  patchRun({ ...current })
}

async function reloadPlanAndRuns(preferLatest: boolean): Promise<void> {
  const current = plan.value
  if (!current) return
  const intendedRootId = rootId.value
  const isCurrentPlan = () =>
    rootId.value === intendedRootId && plan.value?.id === current.id
  try {
    const nextPlan = await api.tasks.get(current.id)
    if (!isCurrentPlan()) return
    plan.value = nextPlan
  } catch {
    // 计划详情刷新失败不阻塞轮次列表；链状态保持上一次值
  }
  if (!isCurrentPlan()) return
  await loadRuns(preferLatest)
}

function schedulePlanReload(preferLatest = false): void {
  if (unmounted) return
  if (preferLatest) planReloadPreferLatest = true
  if (planReloadTimer !== null) return
  planReloadTimer = window.setTimeout(() => {
    planReloadTimer = null
    const prefer = planReloadPreferLatest
    planReloadPreferLatest = false
    void reloadPlanAndRuns(prefer)
  }, 250)
}

/**
 * 全局任务流：计划详情页常驻订阅，负责发现「新派生出的一轮」并把页面切过去。
 * 单轮任务的明细仍由每任务 WS 推送；这里只做计划级聚合与再挂接。
 */
function applyPlanEvent(event: TaskProgressEvent): void {
  if (!event || event.type === 'ping') return
  // 人工标记事件只就地更新当前展示批次的执行行，不改任务/轮次状态也不触发整页切轮。
  if (event.type === 'execution_annotation') {
    if (event.execution && task.value?.id === event.task_id) {
      patchExecutionAnnotation(event.execution)
    }
    return
  }
  const currentPlan = plan.value
  if (!currentPlan) {
    if (event.task_id !== task.value?.id) return
    applyTaskSummary(event)
    // 完成页没有每任务连接时，任务终态事件（含孤儿执行收口）也补一次详情对账。
    if (
      !socket &&
      event.status &&
      ['COMPLETED', 'ABORTED', 'FAILED'].includes(event.status) &&
      task.value
    ) {
      void loadTaskDetail(task.value.id)
    }
    // 完成页被其他入口重新启动（续做 / 失败重跑 / 立即执行）时重新挂上每任务 WS
    if (event.status && ['RUNNING', 'PENDING'].includes(event.status) && task.value) {
      // 从结束态被重新拉起时，强制让建连后的执行列表对账生效。
      lastExecutionLoadAt = 0
      syncLive({ ...task.value, status: event.status })
    }
    return
  }

  const belongs =
    event.task_id === currentPlan.id || event.schedule_source_id === currentPlan.id
  if (!belongs) return

  const index = runs.value.findIndex((run) => run.id === event.task_id)
  if (index < 0) {
    // 新派生的轮次会先来任务级事件；用例级事件可能来自分页外的轮次，不触发整体重拉。
    if (!event.execution) schedulePlanReload(true)
    return
  }
  const current = runs.value[index]
  const nextStatus = event.status ?? current.status
  const transition = nextStatus !== current.status
  runs.value.splice(index, 1, {
    ...current,
    status: nextStatus,
    control_state: event.control_state ?? current.control_state,
    finished_cases: event.finished_cases ?? current.finished_cases,
    total_cases: event.total_cases ?? current.total_cases,
    pass_count: event.pass_count ?? current.pass_count,
    fail_count: event.fail_count ?? current.fail_count,
    error_count: event.error_count ?? current.error_count,
    max_turns_count: event.max_turns_count ?? current.max_turns_count,
    retrying_cases: event.retrying_cases ?? current.retrying_cases,
  })
  if (transition) schedulePlanReload(true)
}

useTaskEventStream(applyPlanEvent, {
  onOpen: () => {
    if (loading.value) return
    // 连接建立 / 断线恢复后对账一次：期间可能已经派生或完成了轮次，
    // 优先切到当前 RUNNING / PENDING 的轮次。
    if (plan.value) {
      schedulePlanReload(true)
    } else if (
      task.value &&
      !socket &&
      Date.now() - lastExecutionLoadAt > 1500
    ) {
      // 普通任务页若没有每任务连接（已结束 / 被重新拉起），由全局流补一次详情。
      void loadTaskDetail(task.value.id)
    }
  },
})


function connectSocket(id: number): void {
  const wsToken = getToken()
  if (!wsToken) return
  if (socket && socketTaskId === id) return
  if (socket) disconnectSocket()
  const generation = ++socketGeneration
  // P2-11：先申请一次性票据再握手，JWT 不再出现在 URL 中
  void openWebSocket(`/ws/tasks/${id}`)
    .then((ws) => {
      // R2-A45：任务切换/卸载后迟到的握手结果必须丢弃，不得关闭或覆盖新连接。
      if (unmounted || generation !== socketGeneration || task.value?.id !== id) {
        ws.close()
        return
      }
      if (socket && socketTaskId === id) {
        ws.close()
        return
      }
      if (socket) disconnectSocket()
      socket = ws
      socketTaskId = id
      ws.onopen = () => {
        if (socket !== ws) return
        live.value = true
        reconnectAttempts = 0
        // 建连/断线窗口内可能已经开始的新用例：补一次执行列表对账，
        // 避免只看到完成事件、看不到「执行中」。
        if (task.value?.id === id && Date.now() - lastExecutionLoadAt > 1500) {
          void loadExecutions(id)
        }
      }
      ws.onmessage = (message) => {
        if (socket !== ws) return
        try {
          applyEvent(JSON.parse(String(message.data)) as TaskProgressEvent)
        } catch {
          // 忽略非 JSON 帧
        }
      }
      ws.onerror = () => {
        try {
          ws.close()
        } catch {
          // ignore
        }
      }
      ws.onclose = (event) => {
        if (socket === ws) {
          socket = null
          socketTaskId = null
          live.value = false
        }
        if (event.code === 4401) {
          const latest = getToken()
          if (latest && latest !== wsToken) {
            reconnectAttempts = 0
            connectSocket(id)
            return
          }
          notifyAuthExpired(wsToken)
          return
        }
        if (event.code === 4403) return
        if (event.code === 4404) {
          // 任务被清理 / 删除：刷新根详情进入“不存在”态，不再重连。
          void loadRoot()
          return
        }
        scheduleReconnect()
      }
    })
    .catch(() => {
      if (generation !== socketGeneration) return
      live.value = false
      scheduleReconnect()
    })
}

function scheduleReconnect(): void {
  if (unmounted || reconnectTimer !== null || !getToken()) return
  const current = task.value
  if (!current || !['RUNNING', 'PENDING'].includes(current.status)) return
  const delay = Math.min(1_000 * 2 ** reconnectAttempts, 30_000)
  reconnectAttempts += 1
  reconnectTimer = window.setTimeout(() => {
    reconnectTimer = null
    const next = task.value
    if (next && !unmounted) connectSocket(next.id)
  }, delay)
}

function disconnectSocket(): void {
  socketGeneration += 1
  if (reconnectTimer !== null) {
    window.clearTimeout(reconnectTimer)
    reconnectTimer = null
  }
  reconnectAttempts = 0
  if (candidateRefreshTimer !== null) {
    window.clearTimeout(candidateRefreshTimer)
    candidateRefreshTimer = null
  }
  if (terminalReloadTimer !== null) {
    window.clearTimeout(terminalReloadTimer)
    terminalReloadTimer = null
  }
  if (pageReloadTimer !== null) {
    window.clearTimeout(pageReloadTimer)
    pageReloadTimer = null
  }
  if (mtAnalyticsTimer !== null) {
    window.clearTimeout(mtAnalyticsTimer)
    mtAnalyticsTimer = null
  }
  if (socket) {
    socket.onopen = null
    socket.onmessage = null
    socket.onclose = null
    socket.onerror = null
    socket.close()
    socket = null
  }
  socketTaskId = null
  live.value = false
}

async function loadExecutions(id: number): Promise<void> {
  const run = execLatest.begin()
  try {
    const pageData = await api.tasks.executions(id, executionQuery())
    if (!run.isLatest() || task.value?.id !== id) return
    if (executionPage.value > 1 && pageData.items.length === 0 && pageData.total > 0) {
      executionPage.value = Math.max(1, Math.ceil(pageData.total / executionPageSize.value))
      void syncExecutionQueryUrl()
      await loadExecutions(id)
      return
    }
    executions.value = pageData.items
    executionTotal.value = pageData.total
    lastExecutionLoadAt = Date.now()
    void scrollToFocusedExecution()
  } catch (exc) {
    if (run.isLatest() && !isAbortError(exc)) reportError(exc)
  }
}

/** 拉取可重试用例候选，供「按状态勾选」使用；失败时保留原有清单。 */
async function refreshRetryCandidates(id: number): Promise<void> {
  try {
    retryCandidates.value = await api.tasks.retryCandidates(id)
  } catch {
    // 候选清单是增强信息，刷新失败不影响主流程
  }
}

function scheduleCandidateRefresh(): void {
  if (candidateRefreshTimer !== null) window.clearTimeout(candidateRefreshTimer)
  const target = task.value
  if (!target) return
  candidateRefreshTimer = window.setTimeout(() => {
    candidateRefreshTimer = null
    if (!unmounted && task.value?.id === target.id) {
      void refreshRetryCandidates(target.id)
    }
  }, 500)
}

// ---------------------------------------------------------- 交互
function openCopy(): void {
  if (!plan.value && !task.value) return
  showCopy.value = true
}

function onCopied(created: BatchTask): void {
  void router.push({ name: 'task-detail', params: { id: String(created.id) } })
}

function openRuntimeConfig(): void {
  if (!runtimeConfigTarget.value) return
  runtimeModalTask.value = runtimeConfigTarget.value
  showRuntimeConfig.value = true
}

watch(showRuntimeConfig, (open) => {
  if (!open) runtimeModalTask.value = null
})

function onRuntimeUpdated(updated: BatchTask): void {
  if (task.value?.id === updated.id) task.value = updated
  if (plan.value?.id === updated.id) plan.value = updated
  patchRun(updated)
}

async function syncPlanSnapshot(): Promise<void> {
  if (!plan.value) return
  try {
    plan.value = await api.tasks.get(plan.value.id)
  } catch {
    // 忽略计划快照刷新失败
  }
}

async function refresh(): Promise<void> {
  if (plan.value) {
    const prevSelected = selectedRunId.value
    try {
      plan.value = await api.tasks.get(plan.value.id)
    } catch {
      // 计划刷新失败时保留原展示，由 runs 请求给出错误
    }
    if (await loadRuns()) {
      if (selectedRunId.value && selectedRunId.value === prevSelected) {
        await loadTaskDetail(selectedRunId.value).catch(reportError)
      }
      processingRefreshKey.value += 1
      toast.success('刷新成功')
    }
    return
  }
  if (!task.value) return
  try {
    await loadTaskDetail(task.value.id)
    processingRefreshKey.value += 1
    toast.success('刷新成功')
  } catch (exc) {
    reportError(exc)
  }
}

async function selectRun(runId: number, resetPage = true, force = false): Promise<void> {
  if (plan.value && rootId.value !== plan.value.id) return
  if (!force && selectedRunId.value === runId && task.value?.id === runId) return
  disconnectSocket()
  selectedRunId.value = runId
  const keepFocusedRun =
    focusRunTaskId !== null && focusRunTaskId === runId && focusExecutionId.value !== null
  if (!keepFocusedRun) clearFocusedExecution()
  if (resetPage) executionPage.value = 1
  try {
    await loadTaskDetail(runId)
    void syncExecutionQueryUrl(keepFocusedRun ? focusExecutionId.value : null)
  } catch (exc) {
    reportError(exc)
  }
}

function changeRunsPage(next: number): void {
  if (next < 1 || next > runsPageCount.value || next === runsPage.value) return
  runsPage.value = next
  void loadRuns()
}

function changeRunsPageSize(size: number): void {
  runsPageSize.value = size
  savePageSize('taskRuns.pageSize', size)
  runsPage.value = 1
  void loadRuns()
}

function clearFocusedExecution(): void {
  focusExecutionId.value = null
  focusScrollPending = false
}

function changeExecutionPage(next: number): void {
  if (!task.value) return
  clearFocusedExecution()
  executionPage.value = next
  void syncExecutionQueryUrl()
  void loadExecutions(task.value.id)
}

function changeExecutionPageSize(size: number): void {
  executionPageSize.value = size
  savePageSize('taskExecutions.pageSize', size)
  clearFocusedExecution()
  executionPage.value = 1
  void syncExecutionQueryUrl()
  if (task.value) void loadExecutions(task.value.id)
}

function changeMode(next: boolean): void {
  if (latestPerCase.value === next) return
  latestPerCase.value = next
  clearFocusedExecution()
  executionPage.value = 1
  void syncExecutionQueryUrl()
  if (task.value) void loadExecutions(task.value.id)
}

function applyExecutionFilters(next: {
  status: string
  keyword: string
  markStatus: string
  minScore: number | null
  maxScore: number | null
  sort: ExecutionSort
}): void {
  if (next.minScore !== null && next.maxScore !== null && next.minScore > next.maxScore) {
    toast.error('最低分不能大于最高分')
    return
  }
  executionStatus.value = next.status
  executionKeyword.value = next.keyword
  executionMarkStatus.value = next.markStatus
  executionMinScore.value = next.minScore
  executionMaxScore.value = next.maxScore
  executionSort.value = next.sort
  clearFocusedExecution()
  executionPage.value = 1
  void syncExecutionQueryUrl()
  if (task.value) void loadExecutions(task.value.id)
}

async function startTask(): Promise<void> {
  if (!task.value) return
  try {
    await api.tasks.start(task.value.id)
    toast.success('任务已启动')
    await loadTaskDetail(task.value.id)
    if (isPeriodicPlan.value) {
      await syncPlanSnapshot()
      void loadRuns()
    }
  } catch (exc) {
    reportError(exc)
  }
}

async function abortTask(): Promise<void> {
  if (!task.value) return
  const ok = await confirm({
    title: '终止任务',
    message: '确定终止当前任务吗？',
    detail: '已完成的执行记录会保留；未完成用例可通过「继续执行」续做，失败用例可通过「失败重跑」重跑。',
    confirmText: '终止',
    tone: 'warning',
  })
  if (!ok) return
  try {
    await api.tasks.abort(task.value.id)
    toast.success('终止指令已下发')
    await loadTaskDetail(task.value.id)
    if (isPeriodicPlan.value) {
      await syncPlanSnapshot()
      void loadRuns()
    }
  } catch (exc) {
    reportError(exc)
  }
}

const RETRY_BATCH_LIMIT = 500

/** 批量提交勾选用例重试；后端按 FIFO 排队，逐条执行。 */
async function retryCases(caseIds: number[]): Promise<void> {
  const current = task.value
  if (!current || caseIds.length === 0) return
  const ok = await confirm({
    title: '批量重试',
    message: `确定重试选中的 ${caseIds.length} 条用例吗？`,
    detail: '提交后按顺序逐条执行，已有其他用例的结果保持不变；完成后自动刷新指标。',
    confirmText: '开始重试',
  })
  if (!ok) return
  let accepted = 0
  let skipped = 0
  let failed = false
  try {
    for (let index = 0; index < caseIds.length; index += RETRY_BATCH_LIMIT) {
      const chunk = caseIds.slice(index, index + RETRY_BATCH_LIMIT)
      try {
        const result = await api.tasks.retryCases(current.id, chunk)
        accepted += result.accepted.length
        skipped += result.skipped.length
      } catch (exc) {
        failed = true
        reportError(exc)
        break
      }
    }
    if (accepted > 0) {
      toast.success(
        skipped > 0
          ? `已提交 ${accepted} 条用例重试，${skipped} 条不符合条件未受理`
          : `已提交 ${accepted} 条用例重试`,
      )
    }
    await loadTaskDetail(current.id)
    if (isPeriodicPlan.value) void loadRuns()
  } catch (exc) {
    if (!failed) reportError(exc)
  }
}

async function retryFailedTask(): Promise<void> {
  if (!task.value) return
  const ok = await confirm({
    title: '失败重跑',
    message: '确定重跑当前批次中失败/异常/已终止的用例吗？',
    detail: '已通过的结果会保留；重跑完成后按最新结果重新计算指标。',
    confirmText: '开始重跑',
  })
  if (!ok) return
  try {
    const result = await api.tasks.retryFailed(task.value.id)
    toast.success(result.message)
    await loadTaskDetail(task.value.id)
    if (isPeriodicPlan.value) {
      await syncPlanSnapshot()
      void loadRuns()
    }
  } catch (exc) {
    reportError(exc)
  }
}

async function continueRoundsTask(): Promise<void> {
  if (!task.value) return
  const ok = await confirm({
    title: '继续剩余轮次',
    message: '确定跳过当前失败轮，继续执行剩余轮次吗？',
    detail: '失败轮的结果会保留，不会重跑；后续轮次从下一轮开始。',
    confirmText: '继续',
    tone: 'warning',
  })
  if (!ok) return
  try {
    const next = await api.tasks.continueRounds(task.value.id)
    toast.success(`已继续执行：${next.code}`)
    if (plan.value) {
      await syncPlanSnapshot()
      await loadRuns(true)
    } else {
      await loadTaskDetail(next.id)
    }
  } catch (exc) {
    reportError(exc)
  }
}

async function resumeTask(): Promise<void> {
  if (!task.value) return
  const unfinished = task.value.unfinished_cases ?? 0
  const ok = await confirm({
    title: '继续执行',
    message: `确定续做当前批次中未完成的 ${unfinished} 条用例吗？`,
    detail: '已完成或已有最终判定的用例不会被重跑，结果保持不变。',
    confirmText: '继续执行',
  })
  if (!ok) return
  try {
    const result = await api.tasks.resume(task.value.id)
    toast.success(result.message)
    await loadTaskDetail(task.value.id)
    if (isPeriodicPlan.value) {
      await syncPlanSnapshot()
      void loadRuns()
    }
  } catch (exc) {
    reportError(exc)
  }
}

async function retryCase(caseId: number): Promise<void> {
  if (!task.value || !Number.isFinite(caseId)) return
  try {
    const result = await api.tasks.retryCase(task.value.id, caseId)
    toast.success(result.message)
    // 后端已把任务切回 RUNNING，重新拉取后可自动接入 WebSocket 实时进度
    await loadTaskDetail(task.value.id)
    if (isPeriodicPlan.value) void loadRuns()
  } catch (exc) {
    reportError(exc)
  }
}

const refreshingTelemetry = ref(false)

/** 批量重拉：把批次内所有已结束执行的外部调用链重新拉取并覆盖，由后端异步回填。 */
async function refreshTaskTelemetry(): Promise<void> {
  if (!task.value || refreshingTelemetry.value) return
  const ok = await confirm({
    title: '重拉调用链',
    message: `确定重新拉取「${task.value.code}」中所有用例执行的调用链吗？`,
    detail:
      '无论此前是否已拉取，都会重新向底座请求并以最新数据覆盖；仍在执行中的用例会跳过。拉取在后台进行，完成后各用例详情页可查看最新调用链。',
    confirmText: '开始重拉',
  })
  if (!ok) return
  refreshingTelemetry.value = true
  try {
    const result = await api.tasks.refreshTelemetry(task.value.id)
    toast.success(result.message)
  } catch (exc) {
    reportError(exc)
  } finally {
    refreshingTelemetry.value = false
  }
}

async function exportResults(format: 'xlsx' | 'jsonl' = 'xlsx'): Promise<void> {
  if (!task.value || exporting.value) return
  exporting.value = true
  try {
    const stamp = new Date().toISOString().slice(0, 19).replace(/[T:-]/g, '')
    await api.tasks.exportResults(
      task.value.id,
      latestPerCase.value,
      `${task.value.code}_results_${stamp}.${format}`,
      format,
    )
    toast.success(format === 'jsonl' ? '已导出完整结果（JSONL，无长度截断）' : '已导出本次批量执行结果')
  } catch (exc) {
    reportError(exc)
  } finally {
    exporting.value = false
  }
}

async function runPlanNow(): Promise<void> {
  const target = plan.value ?? task.value
  if (!target || actionBusy.value) return
  const active = plan.value
    ? planActive.value
    : Boolean(target.schedule_active && target.status === 'SCHEDULED')
  if (!active) {
    toast.error('计划已停止，请先启用计划再立即执行')
    return
  }
  actionBusy.value = true
  try {
    const run = await api.tasks.runNow(target.id)
    toast.success(`已按计划立即执行一次：${run.code}`)
    if (plan.value) {
      await syncPlanSnapshot()
      runsPage.value = 1
      await loadRuns(true)
    } else {
      await loadTaskDetail(run.id)
    }
  } catch (exc) {
    reportError(exc)
  } finally {
    actionBusy.value = false
  }
}

async function startRootTask(): Promise<void> {
  if (!plan.value || actionBusy.value) return
  actionBusy.value = true
  try {
    await api.tasks.start(plan.value.id)
    toast.success('任务已启动')
    plan.value = await api.tasks.get(plan.value.id)
    runsPage.value = 1
    await loadRuns(true)
  } catch (exc) {
    reportError(exc)
  } finally {
    actionBusy.value = false
  }
}

async function togglePlan(active: boolean): Promise<void> {
  const target = plan.value ?? task.value
  if (!target || actionBusy.value) return
  actionBusy.value = true
  try {
    const updated = await api.tasks.updateSchedule(target.id, { active })
    if (plan.value) plan.value = updated
    else task.value = updated
    toast.success(active ? '计划已启用' : '计划已停用')
  } catch (exc) {
    reportError(exc)
  } finally {
    actionBusy.value = false
  }
}

async function stopPlan(): Promise<void> {
  const target = plan.value ?? task.value
  if (!target || actionBusy.value) return
  const ok = await confirm({
    title: '停止计划',
    message: `确定停止计划「${target.name}」吗？`,
    detail: '停止后将不再触发后续批次，并终止当前正在执行/排队的批次；已生成的执行记录保留。',
    confirmText: '停止',
    tone: 'warning',
  })
  if (!ok) return
  actionBusy.value = true
  try {
    const updated = await api.tasks.stopPlan(target.id)
    if (plan.value) {
      plan.value = updated
      if (isPeriodicPlan.value) {
        await loadRuns()
        if (selectedRunId.value) await loadTaskDetail(selectedRunId.value)
      }
    } else {
      await loadTaskDetail(updated.id)
    }
    toast.success('计划已停止')
  } catch (exc) {
    reportError(exc)
  } finally {
    actionBusy.value = false
  }
}

async function openExecution(executionId: number): Promise<void> {
  if (!task.value) return
  captureExecutionQueue(executionId)
  const queueQuery = buildExecutionQueueRouteQuery({
    taskId: task.value.id,
    page: executionPage.value,
    pageSize: executionPageSize.value,
    query: currentExecutionQueueQuery(),
    focusId: executionId,
  })
  await syncExecutionQueryUrl(executionId)
  void router.push({
    name: 'trace',
    params: { id: String(executionId) },
    query: {
      execution: String(executionId),
      from: 'task',
      ...queueQuery,
    },
  })
}

function openCaseDetail(caseId: number): void {
  if (!Number.isFinite(caseId)) return
  void router.push({ name: 'case-detail', params: { id: String(caseId) } })
}

function backToList(): void {
  void router.push({ name: 'tasks' })
}

watch(
  rootId,
  (id, previous) => {
    if (id === previous) return
    runsLatest.cancel()
    detailLatest.cancel()
    execLatest.cancel()
    runsLoading.value = false
    disconnectSocket()
    if (planReloadTimer !== null) {
      window.clearTimeout(planReloadTimer)
      planReloadTimer = null
    }
    planReloadPreferLatest = false
    notFound.value = false
    runsPage.value = 1
    selectedRunId.value = null
    hydrateExecutionQueueFromRoute()
    void loadRoot()
  },
  { immediate: true },
)

onBeforeUnmount(() => {
  unmounted = true
  disconnectSocket()
  if (planReloadTimer !== null) {
    window.clearTimeout(planReloadTimer)
    planReloadTimer = null
  }
})
</script>

<template>
  <div class="space-y-4">
    <button
      class="inline-flex items-center gap-1 text-xs text-slate-500 transition hover:text-ink"
      @click="backToList"
    >
      <svg class="h-3.5 w-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
        <path stroke-linecap="round" stroke-linejoin="round" d="m15 18-6-6 6-6" />
      </svg>
      返回批量任务列表
    </button>

    <PageHeader
      :eyebrow="
        plan
          ? `Tasks · 周期计划 · ${plan.code}`
          : task
            ? `Tasks · 批量任务详情 · ${task.code}`
            : 'Tasks · 批量任务详情'
      "
      :title="plan?.name || task?.name || '批量任务详情'"
      :description="
        plan?.description ||
        task?.description ||
        '查看任务运行进度、指标与逐用例结果，并执行启动、终止与失败重跑等操作。'
      "
    >
      <template #actions>
        <button class="btn-ghost" :disabled="!plan && !task" @click="refresh">刷新</button>
        <button
          v-if="runtimeConfigTarget && canInProject('task:stop')"
          class="btn-ghost"
          title="运行中调整并发、QPS、重试次数与自检开关"
          @click="openRuntimeConfig"
        >
          调整参数
        </button>
        <button
          v-if="canInProject('task:create')"
          class="btn-ghost"
          :disabled="!plan && !task"
          @click="openCopy"
        >
          复制
        </button>
      </template>
    </PageHeader>

    <nav class="flex items-center gap-1 border-b border-line pb-0" role="tablist" aria-label="批量任务详情视图">
      <button
        id="task-monitor-tab"
        class="tab-btn"
        :class="{ 'tab-btn-active': detailTab === 'monitor' }"
        role="tab"
        :aria-selected="detailTab === 'monitor'"
        aria-controls="task-monitor-panel"
        @click="switchDetailTab('monitor')"
      >
        执行总览
      </button>
      <button
        id="task-processing-tab"
        class="tab-btn"
        :class="{ 'tab-btn-active': detailTab === 'processing' }"
        role="tab"
        :aria-selected="detailTab === 'processing'"
        aria-controls="task-processing-panel"
        :disabled="!task"
        :title="!task ? '请先在执行总览选择一次执行' : '查看失败/异常用例的处理进度'"
        @click="switchDetailTab('processing')"
      >
        任务视图
      </button>
    </nav>

    <div v-if="loading && !plan && !task" class="card px-6 py-16 text-center text-sm text-slate-500">
      正在加载批量任务…
    </div>

    <div v-else-if="notFound && !plan && !task" class="card">
      <EmptyState
        title="批量任务不存在或已删除"
        description="请返回批量任务列表重新选择目标任务。"
      >
        <button class="btn-primary btn-xs mt-2" @click="backToList">返回任务列表</button>
      </EmptyState>
    </div>

    <template v-else-if="detailTab === 'monitor' && plan">
      <!-- 周期计划配置与操作 -->
      <section class="card overflow-hidden">
        <header class="flex flex-wrap items-start justify-between gap-3 border-b border-slate-200 px-5 py-4">
          <div class="min-w-0">
            <div class="flex flex-wrap items-center gap-2">
              <h2 class="text-sm font-semibold text-slate-900">{{ planHeading }}</h2>
              <span
                v-if="isSchedulePlan"
                class="rounded-full border border-sky-200 bg-sky-50 px-2 py-0.5 text-[10px] text-sky-700"
              >
                {{ planTypeLabel(plan.schedule_type) }}
              </span>
              <span
                v-if="planRounds > 1"
                class="rounded-full border border-indigo-200 bg-indigo-50 px-2 py-0.5 text-[10px] text-indigo-700"
              >
                连续 {{ planRounds }} 轮
              </span>
              <span
                v-if="plan.chain_status && planRounds > 1"
                class="rounded-full border border-slate-200 bg-slate-50 px-2 py-0.5 text-[10px] tabular-nums text-slate-600"
              >
                <Transition name="round-value" mode="out-in">
                  <span :key="`${plan.chain_finished_rounds ?? 0}/${planRounds}`">
                    轮次 {{ plan.chain_finished_rounds ?? 0 }}/{{ planRounds }}
                  </span>
                </Transition>
              </span>
              <StatusPill
                :status="planStopped ? 'ABORTED' : planDisplayStatus"
                :label="planStopped ? '已停止' : null"
              />
            </div>
            <p class="mt-1 text-xs text-slate-600">{{ taskScheduleLabel(plan) }}</p>
            <p class="mt-0.5 text-[11px] text-slate-500">
              <SwapText :text="planHint" />
            </p>
          </div>
          <div class="flex flex-wrap items-center gap-2">
            <button
              v-if="canInProject('task:create') && isSchedulePlan && (plan.available_actions ? plan.available_actions.includes('run_now') : planActive)"
              class="btn-primary btn-xs"
              :disabled="actionBusy"
              @click="runPlanNow"
            >
              立即执行
            </button>
            <button
              v-if="canInProject('task:create') && !isSchedulePlan && plan.status === 'PENDING'"
              class="btn-primary btn-xs"
              :disabled="actionBusy"
              @click="startRootTask"
            >
              启动
            </button>
            <button
              v-if="canInProject('task:create') && isSchedulePlan && !planActive && plan.available_actions?.includes('enable_plan')"
              class="btn-ghost btn-xs"
              :disabled="actionBusy"
              @click="togglePlan(true)"
            >
              启用计划
            </button>
            <button
              v-if="canInProject('task:stop') && planStoppable"
              class="btn-danger btn-xs"
              :disabled="actionBusy"
              @click="stopPlan"
            >
              停止计划
            </button>
            <button
              v-if="canInProject('task:export')"
              class="btn-ghost btn-xs"
              :disabled="runsTotal === 0"
              title="聚合本计划各轮次：轮次对比、用例稳定性、跨轮问题清单与多轮明细"
              @click="showRoundsExport = true"
            >
              导出多轮报表
            </button>
          </div>
        </header>
        <div class="grid grid-cols-2 gap-4 px-5 py-4 sm:grid-cols-3 xl:grid-cols-6">
          <div v-if="isSchedulePlan">
            <p class="text-[10px] uppercase tracking-wider text-slate-500">下次触发</p>
            <p class="mt-0.5 text-sm font-medium tabular-nums text-slate-900">
              {{ planActive ? formatDateTime(plan.next_run_at) : '—' }}
            </p>
          </div>
          <div v-if="isSchedulePlan">
            <p class="text-[10px] uppercase tracking-wider text-slate-500">上次触发</p>
            <p class="mt-0.5 text-sm font-medium tabular-nums text-slate-900">
              {{ formatDateTime(plan.last_run_at) }}
            </p>
          </div>
          <div v-else>
            <p class="text-[10px] uppercase tracking-wider text-slate-500">开始时间</p>
            <p class="mt-0.5 text-sm font-medium tabular-nums text-slate-900">
              {{ formatDateTime(plan.started_at) }}
            </p>
          </div>
          <div>
            <p class="text-[10px] uppercase tracking-wider text-slate-500">用例数</p>
            <p class="mt-0.5 text-sm font-medium tabular-nums text-slate-900">{{ plan.total_cases }}</p>
          </div>
          <div>
            <p class="text-[10px] uppercase tracking-wider text-slate-500">执行环境</p>
            <p class="mt-0.5 truncate text-sm font-medium text-slate-900">
              {{ plan.environment_name || '未绑定环境' }}
            </p>
          </div>
          <div>
            <p class="text-[10px] uppercase tracking-wider text-slate-500">并发 / QPS</p>
            <p class="mt-0.5 text-sm font-medium tabular-nums text-slate-900">
              {{ plan.concurrency }} / {{ plan.qps_limit }}
            </p>
          </div>
          <div>
            <p class="text-[10px] uppercase tracking-wider text-slate-500">失败重试</p>
            <p class="mt-0.5 text-sm font-medium text-slate-900">
              {{ plan.retry_on_error ?? plan.retry_on_env_error ? `最多 ${plan.max_error_retries ?? plan.max_env_retries} 次` : '不重试' }}
            </p>
          </div>
        </div>
      </section>

      <!-- 历次执行统计 -->
      <div class="grid grid-cols-2 gap-3 xl:grid-cols-4">
        <MetricCard
          label="已执行次数"
          :value="runsSummary?.total_runs ?? 0"
          :hint="`运行中 ${runsSummary?.running ?? 0} · 等待 ${runsSummary?.pending ?? 0}`"
          accent="indigo"
        />
        <MetricCard
          label="已完成"
          :value="runsSummary?.completed ?? 0"
          hint="正常跑完的批次"
          accent="emerald"
        />
        <MetricCard
          label="失败 / 终止"
          :value="(runsSummary?.failed ?? 0) + (runsSummary?.aborted ?? 0)"
          :hint="`失败 ${runsSummary?.failed ?? 0} · 终止 ${runsSummary?.aborted ?? 0}`"
          accent="rose"
        />
        <MetricCard
          label="聚合通过率"
          :value="runsSummary?.pass_rate ?? null"
          format="percent"
          :hint="`累计完成 ${runsSummary?.finished_cases ?? 0} 条用例执行`"
          accent="sky"
          :progress="runsSummary?.pass_rate ?? null"
        />
      </div>

      <!-- 历次执行列表 -->
      <section class="card overflow-hidden">
        <header class="flex flex-wrap items-center justify-between gap-2 border-b border-slate-200 px-5 py-3">
          <div>
            <h2 class="panel-title">历次执行</h2>
            <p class="mt-0.5 text-[11px] text-slate-500">
              共 <SwapText :text="runsTotal" /> 次执行；选择一次执行查看该批次的逐用例结果
            </p>
          </div>
          <span v-if="runsLoading" class="text-[11px] text-slate-500">加载中…</span>
        </header>
        <div class="overflow-x-auto">
          <table class="table-shell min-w-[700px]">
            <thead>
              <tr>
                <th class="th w-[28%]">执行批次</th>
                <th class="th w-[12%]">状态</th>
                <th class="th w-[16%]">进度</th>
                <th class="th w-[11%]">通过率</th>
                <th class="th w-[16%]">开始时间</th>
                <th class="th w-[17%]">结束时间</th>
              </tr>
            </thead>
            <TransitionGroup tag="tbody" name="run-list">
              <tr
                v-for="run in runs"
                :key="run.id"
                class="cursor-pointer"
                :class="run.id === selectedRunId ? 'bg-indigo-50/70' : ''"
                @click="selectRun(run.id)"
              >
                <td class="td">
                  <div class="flex flex-wrap items-center gap-1.5">
                    <p class="min-w-0 truncate text-sm font-medium text-slate-800">
                      {{ stripRoundSuffix(run.name) }}
                    </p>
                    <span
                      v-if="roundLabel(run)"
                      class="tag border-indigo-200 bg-indigo-50 text-indigo-700"
                    >
                      {{ roundLabel(run) }}
                    </span>
                  </div>
                  <p class="mt-0.5 font-mono text-[11px] text-slate-500">{{ run.code }}</p>
                </td>
                <td class="td">
                  <StatusPill
                    :status="run.control_state === 'ABORTING' && run.status === 'RUNNING' ? 'ABORTING' : run.status"
                    :label="run.control_state === 'ABORTING' && run.status === 'RUNNING' ? '终止中' : null"
                    size="sm"
                  />
                </td>
                <td class="td">
                  <div class="flex items-center gap-2">
                    <div class="h-1.5 w-20 overflow-hidden rounded-full bg-slate-100">
                      <div
                        class="h-full rounded-full bg-indigo-500 transition-[width] duration-300 ease-out"
                        :style="{ width: `${runProgress(run)}%` }"
                      />
                    </div>
                    <span class="text-[11px] tabular-nums text-slate-600">
                      <SwapText :text="`${run.finished_cases}/${run.total_cases}`" />
                    </span>
                  </div>
                </td>
                <td class="td text-xs tabular-nums text-slate-700">
                  <SwapText :text="runPassRate(run)" />
                </td>
                <td class="td text-xs text-slate-500">
                  <SwapText :text="formatDateTime(run.started_at)" />
                </td>
                <td class="td text-xs text-slate-500">
                  <SwapText :text="formatDateTime(run.finished_at)" />
                </td>
              </tr>
            </TransitionGroup>
          </table>
          <EmptyState
            v-if="!runsLoading && runs.length === 0"
            compact
            title="还没有执行过"
            description="到点触发或手动执行后，每次执行（每轮）都会生成一个独立批次。"
          />
        </div>
        <PaginationBar
          v-if="runsTotal > 0"
          :total="runsTotal"
          :page="runsPage"
          :page-size="runsPageSize"
          :page-size-options="RUNS_PAGE_SIZE_OPTIONS"
          :show-summary="false"
          :loading="runsLoading"
          unit="次执行"
          @update:page="changeRunsPage"
          @update:page-size="changeRunsPageSize"
        />
      </section>

      <!-- 选中批次的逐用例结果：切换轮次时轻微淡入 -->
      <Transition name="run-switch" mode="out-in">
        <div v-if="task" :key="task.id" class="space-y-2">
          <p class="text-[11px] text-slate-500">
            当前查看：
            <span class="font-mono text-slate-700">{{ task.code }}</span>
            <span class="ml-1">{{ task.name }}</span>
          </p>
          <MultiTurnAnalyticsPanel
            v-if="mtAnalytics?.has_multi_turn"
            :analytics="mtAnalytics"
            @focus-execution="openExecution($event)"
          />
          <BatchMonitor
            :task="task"
            :metrics="metrics"
            :executions="executions"
            :live="live"
            :execution-total="executionTotal"
            :execution-page="executionPage"
            :execution-page-size="executionPageSize"
            :execution-page-size-options="EXECUTION_PAGE_SIZE_OPTIONS"
            :latest-per-case="latestPerCase"
            :focus-execution-id="focusExecutionId"
            :execution-status="executionStatus"
            :execution-keyword="executionKeyword"
            :execution-mark-status="executionMarkStatus"
            :execution-min-score="executionMinScore"
            :execution-max-score="executionMaxScore"
            :execution-sort="executionSort"
            :exporting="exporting"
            :retry-candidates="retryCandidates"
            :refreshing-telemetry="refreshingTelemetry"
            @start="startTask"
            @abort="abortTask"
            @resume="resumeTask"
            @retry-failed="retryFailedTask"
            @continue-rounds="continueRoundsTask"
            @refresh-telemetry="refreshTaskTelemetry"
            @run-now="runPlanNow"
            @stop-plan="stopPlan"
            @toggle-plan="togglePlan"
            @select-execution="openExecution"
            @open-case="openCaseDetail"
            @retry-case="retryCase"
            @retry-cases="retryCases"
            @page-change="changeExecutionPage"
            @page-size-change="changeExecutionPageSize"
            @mode-change="changeMode"
            @filter-change="applyExecutionFilters"
            @export="exportResults"
          />
        </div>
      </Transition>
    </template>

    <template v-else-if="detailTab === 'monitor' && task">
      <div class="space-y-4">
        <MultiTurnAnalyticsPanel
          v-if="mtAnalytics?.has_multi_turn"
          :analytics="mtAnalytics"
          @focus-execution="openExecution($event)"
        />
        <BatchMonitor
          :task="task"
          :metrics="metrics"
          :executions="executions"
          :live="live"
          :execution-total="executionTotal"
          :execution-page="executionPage"
          :execution-page-size="executionPageSize"
          :execution-page-size-options="EXECUTION_PAGE_SIZE_OPTIONS"
          :latest-per-case="latestPerCase"
          :focus-execution-id="focusExecutionId"
          :execution-status="executionStatus"
          :execution-keyword="executionKeyword"
          :execution-min-score="executionMinScore"
          :execution-max-score="executionMaxScore"
          :execution-sort="executionSort"
          :exporting="exporting"
          :retry-candidates="retryCandidates"
          :refreshing-telemetry="refreshingTelemetry"
          @start="startTask"
          @abort="abortTask"
          @resume="resumeTask"
          @retry-failed="retryFailedTask"
          @continue-rounds="continueRoundsTask"
          @refresh-telemetry="refreshTaskTelemetry"
          @run-now="runPlanNow"
          @stop-plan="stopPlan"
          @toggle-plan="togglePlan"
          @select-execution="openExecution"
          @open-case="openCaseDetail"
          @retry-case="retryCase"
          @retry-cases="retryCases"
          @page-change="changeExecutionPage"
          @page-size-change="changeExecutionPageSize"
          @mode-change="changeMode"
          @filter-change="applyExecutionFilters"
          @export="exportResults"
        />
      </div>
    </template>

    <TaskProcessingView
      v-else-if="detailTab === 'processing' && task"
      :task="task"
      :refresh-key="processingRefreshKey"
    />
    <div v-else-if="detailTab === 'processing'" class="card">
      <EmptyState
        title="请选择一次执行"
        description="任务视图按单次执行管理失败用例；请先在执行总览选择一轮执行。"
      >
        <button class="btn-primary btn-xs mt-2" @click="switchDetailTab('monitor')">返回执行总览</button>
      </EmptyState>
    </div>
  </div>

  <TaskCreateModal v-model="showCopy" :copy-from="plan ?? task" @created="onCopied" />
  <TaskRuntimeConfigModal
    v-model="showRuntimeConfig"
    :task="runtimeModalTask"
    @updated="onRuntimeUpdated"
  />
  <!-- 多轮报表：计划视图用计划根，子批次视图由后端自动解析到所属计划 -->
  <MultiRoundExportModal v-model="showRoundsExport" :task="plan ?? task" />
</template>
