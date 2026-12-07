<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import ActionMenu from '../../components/ActionMenu.vue'
import type { ActionMenuItem } from '../../components/ActionMenu.vue'
import StatusPill from '../../components/StatusPill.vue'
import EmptyState from '../../components/EmptyState.vue'
import PaginationBar from '../../components/PaginationBar.vue'
import RollingNumber from '../../components/RollingNumber.vue'
import MetricValue from '../../components/MetricValue.vue'
import SwapText from '../../components/SwapText.vue'
import { useProgressTween } from '../../composables/useProgressTween'
import type { BatchTask, CaseExecutionItem, TaskAnalysisProgress, TaskMetrics, TaskRetryCandidates } from '../../types'
import {
  formatDateTime,
  formatMs,
  formatNumber,
  formatPercent,
  formatSeconds,
  formatScore,
  statusLabel,
} from '../../utils/format'
import { canStopPlanTask, isPlanRootTask, isPlanStopped, isPlanTask, taskScheduleLabel } from '../../utils/schedule'
import { hasKeyword } from '../../utils/search'
import SelectButton from '../../components/SelectButton.vue'
import { usePermissions } from '../../composables/usePermissions'

const { canInProject } = usePermissions()

const reduceMotionQuery =
  typeof window !== 'undefined'
    ? window.matchMedia('(prefers-reduced-motion: reduce)')
    : null

type ExecutionSort = '' | 'score_desc' | 'score_asc' | 'latency_desc' | 'latency_asc'

const props = withDefaults(
  defineProps<{
    task: BatchTask | null
    metrics: TaskMetrics | null
    executions: CaseExecutionItem[]
    live?: boolean
    executionTotal?: number
    executionPage?: number
    executionPageSize?: number
    executionPageSizeOptions?: number[]
    latestPerCase?: boolean
    executionStatus?: string
    executionKeyword?: string
    executionMinScore?: number | null
    executionMaxScore?: number | null
    executionSort?: ExecutionSort
    exporting?: boolean
    retryCandidates?: TaskRetryCandidates | null
    analysisProgress?: TaskAnalysisProgress | null
  }>(),
  { live: false, executionTotal: 0, executionPage: 1, executionPageSize: 30, executionPageSizeOptions: () => [10, 20, 30, 50], latestPerCase: true, executionStatus: '', executionKeyword: '', executionMinScore: null, executionMaxScore: null, executionSort: '', exporting: false, retryCandidates: null, analysisProgress: null },
)

const emit = defineEmits<{
  (e: 'start'): void
  (e: 'abort'): void
  (e: 'resume'): void
  (e: 'retry-failed'): void
  (e: 'continue-rounds'): void
  (e: 'run-now'): void
  (e: 'stop-plan'): void
  (e: 'toggle-plan', active: boolean): void
  (e: 'select-execution', executionId: number): void
  (e: 'open-case', caseId: number): void
  (e: 'retry-case', caseId: number): void
  (e: 'retry-cases', caseIds: number[]): void
  (e: 'mark-analyzed', executionId: number): void
  (e: 'clear-analyzed', executionId: number): void
  (e: 'page-change', page: number): void
  (e: 'page-size-change', size: number): void
  (e: 'mode-change', latestPerCase: boolean): void
  (
    e: 'filter-change',
    filters: {
      status: string
      keyword: string
      minScore: number | null
      maxScore: number | null
      sort: ExecutionSort
    },
  ): void
  (e: 'export', format: 'xlsx' | 'jsonl'): void
}>()

/**
 * 单表「执行中优先」排序：
 * - 运行中 / 等待中在前，已完成在后；同组按执行 id 倒序。
 * - 完成行的布局状态延迟 620ms 更新：先让 StatusPill 翻转完成，
 *   再让行在 TransitionGroup 中下沉到结果位置，避免边翻边被推走。
 * - 手动排序（得分 / 时延）时保持服务端顺序，不做自动归档。
 */
const layoutStatuses = ref(new Map<number, string>())
const layoutTimers = new Map<number, number>()

function statusPriority(status?: string | null): number {
  const value = (status ?? '').toUpperCase()
  if (value === 'RUNNING' || value === 'SANDBOX') return 0
  if (value === 'PENDING') return 1
  return 2
}

function layoutStatus(item: CaseExecutionItem): string {
  return layoutStatuses.value.get(item.id) ?? item.status
}

const sortedExecutions = computed(() => {
  if (props.executionSort) return props.executions
  return [...props.executions].sort((left, right) => {
    const priorityDiff = statusPriority(layoutStatus(left)) - statusPriority(layoutStatus(right))
    if (priorityDiff !== 0) return priorityDiff
    return right.id - left.id
  })
})

const layoutPendingTargets = new Map<number, string>()

function clearLayoutTimers(): void {
  layoutTimers.forEach((timer) => window.clearTimeout(timer))
  layoutTimers.clear()
  layoutPendingTargets.clear()
}

watch(
  () => props.executions.map((item) => `${item.id}:${item.status}`).join('|'),
  () => {
    const presentIds = new Set(props.executions.map((item) => item.id))
    layoutTimers.forEach((timer, id) => {
      if (!presentIds.has(id)) {
        window.clearTimeout(timer)
        layoutTimers.delete(id)
        layoutPendingTargets.delete(id)
      }
    })
    layoutStatuses.value.forEach((_, id) => {
      if (!presentIds.has(id)) layoutStatuses.value.delete(id)
    })

    for (const item of props.executions) {
      const current = layoutStatuses.value.get(item.id)
      if (current === undefined) {
        layoutStatuses.value.set(item.id, item.status)
        continue
      }
      if (current === item.status) continue

      // 已有同一目标终态的下沉计时器在途时不要重置，避免高并发下其他行事件饿死当前行下沉
      if (layoutTimers.has(item.id) && layoutPendingTargets.get(item.id) === item.status) {
        continue
      }

      const wasRunning = statusPriority(current) < 2
      const isTerminal = statusPriority(item.status) >= 2
      const existing = layoutTimers.get(item.id)
      if (existing !== undefined) {
        window.clearTimeout(existing)
        layoutTimers.delete(item.id)
        layoutPendingTargets.delete(item.id)
      }

      if (!props.executionSort && !reduceMotionQuery?.matches && wasRunning && isTerminal) {
        layoutPendingTargets.set(item.id, item.status)
        const timer = window.setTimeout(() => {
          layoutStatuses.value.set(item.id, item.status)
          layoutStatuses.value = new Map(layoutStatuses.value)
          layoutTimers.delete(item.id)
          layoutPendingTargets.delete(item.id)
        }, 620)
        layoutTimers.set(item.id, timer)
      } else {
        layoutStatuses.value.set(item.id, item.status)
      }
    }
    layoutStatuses.value = new Map(layoutStatuses.value)
  },
  { immediate: true, flush: 'post' },
)

watch(
  () => props.task?.id,
  () => {
    clearLayoutTimers()
    layoutStatuses.value = new Map()
  },
)

onBeforeUnmount(clearLayoutTimers)

const segmented = computed(() => {
  const dist = props.metrics?.status_distribution
  if (!dist) return []
  return [
    { key: 'PASS', label: '通过', count: dist.PASS, color: 'bg-emerald-500' },
    { key: 'FAIL', label: '失败', count: dist.FAIL, color: 'bg-rose-500' },
    { key: 'ERROR', label: '异常', count: dist.ERROR, color: 'bg-amber-500' },
    { key: 'MAX_TURNS_EXCEEDED', label: '轮次超限', count: dist.MAX_TURNS_EXCEEDED, color: 'bg-orange-500' },
    { key: 'REPETITION_ABORT', label: '复读熔断', count: dist.REPETITION_ABORT, color: 'bg-fuchsia-500' },
    { key: 'ABORTED', label: '已终止', count: dist.ABORTED, color: 'bg-slate-500' },
    { key: 'RUNNING', label: '执行中', count: dist.RUNNING, color: 'bg-indigo-500' },
    { key: 'PENDING', label: '等待中', count: dist.PENDING, color: 'bg-slate-700' },
  ].filter((item) => item.count > 0)
})

const distributionTotal = computed(() =>
  segmented.value.reduce((sum, item) => sum + item.count, 0),
)

// 定时计划行：只保留配置与下次触发时间，历史执行都在克隆出的批量任务里
const isPlan = computed(() => isPlanTask(props.task))
const isPlanRoot = computed(() => isPlanRootTask(props.task))
const actionSet = computed(() =>
  props.task?.available_actions ? new Set(props.task.available_actions) : null,
)
function hasAction(action: string, fallback: boolean): boolean {
  return actionSet.value ? actionSet.value.has(action) : fallback
}
const planWaiting = computed(() =>
  Boolean(props.task && isPlan.value && ['SCHEDULED', 'ABORTED'].includes(props.task.status)),
)
const canStart = computed(
  () =>
    hasAction(
      'start',
      !planWaiting.value && props.task?.status === 'PENDING',
    ),
)
const canStopPlan = computed(() => canStopPlanTask(props.task))
const canAbort = computed(
  () =>
    hasAction(
      'abort',
      !planWaiting.value &&
        !isPlanRoot.value &&
        Boolean(props.task && ['RUNNING', 'PENDING'].includes(props.task.status)),
    ),
)
// 续做：非计划批次已终止/异常结束，且仍有未完成用例。
const canResume = computed(
  () =>
    hasAction(
      'resume',
      !planWaiting.value &&
        !isPlan.value &&
        Boolean(
          props.task &&
            ['ABORTED', 'FAILED'].includes(props.task.status) &&
            (props.task.unfinished_cases ?? 0) > 0,
        ),
    ),
)
const canRetryFailed = computed(() => hasAction('retry_failed', false))
const canContinueRounds = computed(() => hasAction('continue_rounds', false))

// 单用例重试：仅「用例最新」视图下展示，避免对历史尝试行误操作；
// 整批执行期间禁止单用例重试，避免与批次执行并发写入同一用例结果。
const SINGLE_RETRYABLE_STATUSES = new Set([
  'FAIL',
  'ERROR',
  'MAX_TURNS_EXCEEDED',
  'REPETITION_ABORT',
  'ABORTED',
])
const taskRunning = computed(
  () => Boolean(props.task && ['RUNNING', 'PENDING'].includes(props.task.status)),
)
// 单用例重试会让任务短暂回到 RUNNING，但此时其他用例仍可继续提交重试；
// 只有整批执行期间才应隐藏所有重试入口。
const retryingCaseIds = computed(() => new Set(props.task?.retrying_cases ?? []))
const singleRetryActive = computed(() => retryingCaseIds.value.size > 0)
function isCaseRetrying(item: CaseExecutionItem): boolean {
  return (
    item.case_id !== null &&
    item.case_id !== undefined &&
    retryingCaseIds.value.has(item.case_id)
  )
}
function canRetryCase(item: CaseExecutionItem): boolean {
  return (
    props.latestPerCase &&
    (!taskRunning.value || singleRetryActive.value) &&
    item.case_id !== null &&
    item.case_id !== undefined &&
    !isCaseRetrying(item) &&
    SINGLE_RETRYABLE_STATUSES.has(item.status)
  )
}

function isAnalyzed(item: CaseExecutionItem): boolean {
  return Boolean(item.manual_issue_type || item.manual_root_cause || item.marked_at)
}

function analysisBadgeTitle(item: CaseExecutionItem): string {
  if (!isAnalyzed(item)) return '尚未分析，可快捷标记为已分析'
  return item.manual_root_cause || item.manual_issue_type || '已完成分析标记'
}

function executionMenuItems(item: CaseExecutionItem): ActionMenuItem[] {
  const items: ActionMenuItem[] = []
  if (canInProject('execution:annotate')) {
    if (isAnalyzed(item)) {
      items.push({
        key: 'clear-analyzed',
        label: '撤销分析标记',
        title: '清除该执行记录的人工标记，分析进度会同步回退',
        onSelect: () => emit('clear-analyzed', item.id),
      })
    } else {
      items.push({
        key: 'mark-analyzed',
        label: '标记已分析',
        title: '快捷标记该执行结果已完成分析（写入一条标记说明）',
        onSelect: () => emit('mark-analyzed', item.id),
      })
    }
  }
  if (canInProject('execution:retry')) {
    if (isCaseRetrying(item)) {
      items.push({
        key: 'retry',
        label: '重试中',
        disabled: true,
        title: '该用例正在重试，完成后可再次提交',
        onSelect: () => undefined,
      })
    } else if (canRetryCase(item)) {
      items.push({
        key: 'retry',
        label: '重试',
        title: '在当前批次内重跑该用例，作为最新一次执行结果',
        onSelect: () => emit('retry-case', item.case_id as number),
      })
    }
  }
  return items
}

// 批量勾选重试：仅在「用例最新」视图开放，整批执行期间不可选，
// 但单用例重试队列运行期间仍可继续勾选其他可重试用例（已执行的一次性定时任务也允许）。
const selectionAvailable = computed(
  () =>
    props.latestPerCase &&
    !planWaiting.value &&
    !isPlan.value &&
    canInProject('execution:retry') &&
    (!taskRunning.value || singleRetryActive.value),
)
const selectedCaseIds = ref<number[]>([])
const selectedIdSet = computed(() => new Set(selectedCaseIds.value))
const pageSelectableIds = computed(() =>
  props.executions
    .filter(canRetryCase)
    .map((item) => item.case_id as number),
)
const pageAllSelected = computed(
  () =>
    pageSelectableIds.value.length > 0 &&
    pageSelectableIds.value.every((id) => selectedIdSet.value.has(id)),
)
const pageSomeSelected = computed(
  () =>
    !pageAllSelected.value &&
    pageSelectableIds.value.some((id) => selectedIdSet.value.has(id)),
)
// 后端按最新执行状态汇总的可重试用例，排除已提交的（实时刷新有延迟时兜底）。
const candidateGroups = computed(() =>
  (props.retryCandidates?.groups ?? [])
    .map((group) => ({
      status: group.status,
      caseIds: group.case_ids.filter((id) => !retryingCaseIds.value.has(id)),
    }))
    .filter((group) => group.caseIds.length > 0),
)
const candidateIdSet = computed(
  () => new Set(candidateGroups.value.flatMap((group) => group.caseIds)),
)
const selectableCandidateTotal = computed(() =>
  candidateGroups.value.reduce((sum, group) => sum + group.caseIds.length, 0),
)
const allCandidatesSelected = computed(
  () =>
    selectableCandidateTotal.value > 0 &&
    candidateGroups.value.every((group) =>
      group.caseIds.every((id) => selectedIdSet.value.has(id)),
    ),
)

function isCaseSelected(item: CaseExecutionItem): boolean {
  return (
    item.case_id !== null &&
    item.case_id !== undefined &&
    selectedIdSet.value.has(item.case_id)
  )
}

function toggleCaseSelection(item: CaseExecutionItem): void {
  if (!canRetryCase(item) || item.case_id === null || item.case_id === undefined) return
  const caseId = item.case_id
  selectedCaseIds.value = selectedIdSet.value.has(caseId)
    ? selectedCaseIds.value.filter((id) => id !== caseId)
    : [...selectedCaseIds.value, caseId]
}

function togglePageSelection(): void {
  if (pageAllSelected.value) {
    const pageIds = new Set(pageSelectableIds.value)
    selectedCaseIds.value = selectedCaseIds.value.filter((id) => !pageIds.has(id))
    return
  }
  selectedCaseIds.value = Array.from(
    new Set([...selectedCaseIds.value, ...pageSelectableIds.value]),
  )
}

function isStatusGroupSelected(group: { caseIds: number[] }): boolean {
  return group.caseIds.every((id) => selectedIdSet.value.has(id))
}

/** 按状态整组勾选/取消：覆盖当前批次所有页，不只当前页。 */
function toggleStatusSelection(group: { caseIds: number[] }): void {
  const caseIds = new Set(group.caseIds)
  if (isStatusGroupSelected(group)) {
    selectedCaseIds.value = selectedCaseIds.value.filter((id) => !caseIds.has(id))
    return
  }
  selectedCaseIds.value = Array.from(
    new Set([...selectedCaseIds.value, ...group.caseIds]),
  )
}

function selectAllCandidates(): void {
  selectedCaseIds.value = Array.from(candidateIdSet.value)
}

function clearSelection(): void {
  selectedCaseIds.value = []
}

function submitBatchRetry(): void {
  if (!selectionAvailable.value || selectedCaseIds.value.length === 0) return
  emit('retry-cases', [...selectedCaseIds.value])
  // 不清空勾选：确认框取消或接口失败时保留选择；提交成功后由
  // retrying_cases / 候选清单变化自动把已进入队列的用例移出。
}

// 只保留仍可重试的勾选项：进入执行的用例、状态已变为 PASS 的用例自动移出。
watch(
  [() => props.executions, retryingCaseIds, candidateIdSet, pageSelectableIds],
  () => {
    const pageIds = new Set(pageSelectableIds.value)
    const next = selectedCaseIds.value.filter(
      (id) =>
        !retryingCaseIds.value.has(id) &&
        (pageIds.has(id) || candidateIdSet.value.has(id)),
    )
    if (next.length !== selectedCaseIds.value.length) selectedCaseIds.value = next
  },
)

watch(
  () => props.latestPerCase,
  (value) => {
    if (!value) selectedCaseIds.value = []
  },
)

watch(
  () => props.task?.id,
  () => {
    selectedCaseIds.value = []
  },
)
const canRunNow = computed(() => hasAction('run_now', planWaiting.value && planActive.value))
const canEnablePlan = computed(() =>
  hasAction('enable_plan', planWaiting.value && !planActive.value),
)
const planActive = computed(
  () => Boolean(props.task?.schedule_active && props.task.status === 'SCHEDULED'),
)

const totalCases = computed(() => props.metrics?.total_cases ?? props.task?.total_cases ?? 0)
const targetFinished = computed(() => {
  const finished = props.metrics?.finished_cases ?? props.task?.finished_cases ?? 0
  const value = Number.isFinite(finished) ? finished : 0
  const total = totalCases.value
  return total > 0 ? Math.max(0, Math.min(total, value)) : Math.max(0, value)
})

const { shown: shownFinished, reset: resetProgressTween } = useProgressTween(targetFinished, {
  tau: 220,
  regressionGrace: 900,
  regressionTau: 420,
  snapDrop: 12,
})

watch([() => props.task?.id, () => props.metrics?.task_id], () => {
  resetProgressTween(targetFinished.value)
})

watch(
  () => props.task?.status,
  (next, prev) => {
    // 终态重新进入 RUNNING（失败重跑/续做）时立即对齐，避免小任务进度条滞留 900ms 倒退
    if (next === 'RUNNING' && prev && ['COMPLETED', 'ABORTED', 'FAILED'].includes(prev)) {
      resetProgressTween(targetFinished.value)
    }
  },
)

const displayCount = computed(() => {
  const total = totalCases.value
  const count = Math.floor(shownFinished.value + 1e-6)
  return total > 0 ? Math.max(0, Math.min(total, count)) : Math.max(0, count)
})

const shownPercent = computed(() => {
  const total = totalCases.value
  if (!total) return 0
  return Math.min(100, Math.max(0, (shownFinished.value / total) * 100))
})

/** 只有真正完成全部用例才显示 100.0，避免四舍五入提前满格。 */
const displayPercent = computed(() => {
  const total = totalCases.value
  if (!total) return 0
  if (displayCount.value >= total) return 100
  return Math.min(99.9, Number(shownPercent.value.toFixed(1)))
})

const percentInteger = computed(() => Math.floor(displayPercent.value))
const percentTenths = computed(() => Math.round(displayPercent.value * 10) % 10)
const countDigits = computed(() => String(Math.max(1, totalCases.value)).length)
const progress = computed(() => shownPercent.value)

interface StatItem {
  label: string
  hint?: string
  /** 纯文本项（已经由进度插值驱动，不再二次补间）。 */
  text?: string
  /** 需要做数值补间的项。 */
  value?: number | null
  format?: 'percent' | 'score' | 'ms' | 'number' | 'seconds'
}

const stats = computed<StatItem[]>(() => [
  {
    label: '进度',
    text: formatPercent(displayPercent.value, 1),
    hint: (props.metrics?.retry_count ?? props.metrics?.env_retry_count)
      ? `已自动重试 ${props.metrics?.retry_count ?? props.metrics?.env_retry_count} 条用例`
      : '',
  },
  {
    label: '通过率',
    value: props.metrics?.pass_rate ?? null,
    format: 'percent',
  },
  {
    label: '本批次平均分',
    value: props.metrics?.avg_score ?? null,
    format: 'score',
  },
  { label: '平均 TTFT', value: props.metrics?.avg_ttft_ms ?? null, format: 'ms' },
  { label: 'P95 时延', value: props.metrics?.p95_latency_ms ?? null, format: 'ms' },
  {
    label: 'Tokens',
    value: props.metrics?.total_tokens ?? null,
    format: 'number',
    hint: props.metrics
      ? `模拟 ${formatNumber(props.metrics.simulator_tokens)} / 裁判 ${formatNumber(props.metrics.judge_tokens)}`
      : '',
  },
  {
    label: '预计剩余',
    value: props.metrics?.eta_seconds ?? null,
    format: 'seconds',
    hint: props.metrics
      ? `已耗时 ${formatSeconds(props.metrics.elapsed_seconds)} · ${props.metrics.throughput_per_minute.toFixed(1)} 条/分`
      : '',
  },
])

// ---------------------------------------------------------- 用例执行结果筛选
const STATUS_FILTERS = [
  'PASS',
  'FAIL',
  'ERROR',
  'MAX_TURNS_EXCEEDED',
  'REPETITION_ABORT',
  'ABORTED',
  'RUNNING',
  'PENDING',
] as const

const statusFilterOptions = computed(() =>
  STATUS_FILTERS.map((value) => ({
    value,
    label: statusLabel(value),
    count: props.metrics?.status_distribution?.[value] ?? 0,
  })),
)

const filterStatus = ref(props.executionStatus)
const filterKeyword = ref(props.executionKeyword)

type ScorePreset = '' | 'gte90' | 'gte60' | '80-89' | '60-79' | 'lt60' | 'custom'

function presetFromRange(min: number | null, max: number | null): ScorePreset {
  if (min === null && max === null) return ''
  if (min === 90 && (max === null || max === 100)) return 'gte90'
  if (min === 60 && (max === null || max === 100)) return 'gte60'
  if (min === 80 && max !== null && Math.abs(max - 89.99) < 0.011) return '80-89'
  if (min === 60 && max !== null && Math.abs(max - 79.99) < 0.011) return '60-79'
  if ((min === null || min === 0) && max !== null && Math.abs(max - 59.99) < 0.011) {
    return 'lt60'
  }
  return 'custom'
}

const filterMinScore = ref<string | number>(
  props.executionMinScore === null ? '' : String(props.executionMinScore),
)
const filterMaxScore = ref<string | number>(
  props.executionMaxScore === null ? '' : String(props.executionMaxScore),
)
const filterScorePreset = ref<ScorePreset>(
  presetFromRange(props.executionMinScore, props.executionMaxScore),
)
const filterSort = ref<ExecutionSort>(props.executionSort)

/** 数字输入框配合 v-model 时可能返回 number，统一转成字符串后再判断。 */
function hasScoreInput(value: string | number): boolean {
  return String(value).trim() !== ''
}

const hasFilter = computed(
  () =>
    Boolean(filterStatus.value) ||
    hasKeyword(filterKeyword.value) ||
    hasScoreInput(filterMinScore.value) ||
    hasScoreInput(filterMaxScore.value) ||
    Boolean(filterSort.value),
)

let filterTimer: number | null = null

watch(
  () => props.executionStatus,
  (value) => {
    filterStatus.value = value
  },
)

watch(
  () => props.executionKeyword,
  (value) => {
    filterKeyword.value = value
  },
)

watch(
  [() => props.executionMinScore, () => props.executionMaxScore],
  ([min, max]) => {
    filterMinScore.value = min === null ? '' : String(min)
    filterMaxScore.value = max === null ? '' : String(max)
    // 全部清空或不在自定义态时，跟随区间推导档位；自定义态下不把用户输入吸附成预设。
    if (min === null && max === null) filterScorePreset.value = ''
    else if (filterScorePreset.value !== 'custom') {
      filterScorePreset.value = presetFromRange(min, max)
    }
  },
)

watch(
  () => props.executionSort,
  (value) => {
    filterSort.value = value
  },
)

function clearFilterTimer(): void {
  if (filterTimer !== null) {
    window.clearTimeout(filterTimer)
    filterTimer = null
  }
}

function parseScore(text: string | number): number | null {
  const trimmed = String(text).trim()
  if (!trimmed) return null
  const value = Number(trimmed)
  if (!Number.isFinite(value)) return null
  return Math.min(100, Math.max(0, value))
}

function emitFilters(): void {
  clearFilterTimer()
  emit('filter-change', {
    status: filterStatus.value,
    keyword: filterKeyword.value.trim(),
    minScore: parseScore(filterMinScore.value),
    maxScore: parseScore(filterMaxScore.value),
    sort: filterSort.value,
  })
}

function scheduleFilters(): void {
  clearFilterTimer()
  filterTimer = window.setTimeout(() => {
    filterTimer = null
    emitFilters()
  }, 350)
}

function applyScorePreset(preset: ScorePreset): void {
  filterScorePreset.value = preset
  switch (preset) {
    case 'gte90':
      filterMinScore.value = '90'
      filterMaxScore.value = ''
      break
    case 'gte60':
      filterMinScore.value = '60'
      filterMaxScore.value = ''
      break
    case '80-89':
      filterMinScore.value = '80'
      filterMaxScore.value = '89.99'
      break
    case '60-79':
      filterMinScore.value = '60'
      filterMaxScore.value = '79.99'
      break
    case 'lt60':
      filterMinScore.value = ''
      filterMaxScore.value = '59.99'
      break
    case 'custom':
      if (!hasScoreInput(filterMinScore.value) && !hasScoreInput(filterMaxScore.value)) {
        filterMinScore.value = '0'
        filterMaxScore.value = '100'
      }
      break
    default:
      filterMinScore.value = ''
      filterMaxScore.value = ''
  }
  emitFilters()
}

function onScorePresetChange(): void {
  applyScorePreset(filterScorePreset.value)
}

function onCustomScoreInput(): void {
  filterScorePreset.value = 'custom'
  scheduleFilters()
}

function resetFilters(): void {
  filterStatus.value = ''
  filterKeyword.value = ''
  filterMinScore.value = ''
  filterMaxScore.value = ''
  filterScorePreset.value = ''
  filterSort.value = ''
  emitFilters()
}

function toggleScoreSort(): void {
  if (filterSort.value === 'score_desc') filterSort.value = 'score_asc'
  else if (filterSort.value === 'score_asc') filterSort.value = ''
  else filterSort.value = 'score_desc'
  emitFilters()
}

function toggleLatencySort(): void {
  if (filterSort.value === 'latency_desc') filterSort.value = 'latency_asc'
  else if (filterSort.value === 'latency_asc') filterSort.value = ''
  else filterSort.value = 'latency_desc'
  emitFilters()
}

function scorePercent(score?: number | null): number {
  if (score === null || score === undefined || Number.isNaN(score)) return 0
  return Math.min(100, Math.max(0, score))
}

function scoreBarClass(score?: number | null): string {
  if (score === null || score === undefined || Number.isNaN(score)) return 'bg-slate-300'
  if (score >= 80) return 'bg-emerald-500'
  if (score >= 60) return 'bg-amber-500'
  return 'bg-rose-500'
}

function isLowScore(score?: number | null): boolean {
  return score !== null && score !== undefined && score < 60
}

onBeforeUnmount(clearFilterTimer)
</script>

<template>
  <section class="card overflow-hidden">
    <header class="flex flex-wrap items-start justify-between gap-3 border-b border-slate-200 px-5 py-4">
      <div class="min-w-0">
        <div class="flex flex-wrap items-center gap-2">
          <h2 class="text-sm font-semibold text-slate-900">批量任务详情</h2>
          <span class="rounded-full border border-indigo-200 bg-indigo-50 px-2 py-0.5 text-[10px] text-indigo-600">
            批量
          </span>
          <span
            v-if="live"
            class="inline-flex items-center gap-1 rounded-full border border-emerald-200 bg-emerald-50 px-2 py-0.5 text-[10px] text-emerald-700"
          >
            <span class="h-1.5 w-1.5 animate-pulse rounded-full bg-emerald-400" />
            WebSocket 实时
          </span>
        </div>
        <p v-if="task" class="mt-1 flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-slate-500">
          <span class="font-mono text-slate-600">{{ task.code }}</span>
          <span>·</span>
          <span class="truncate">{{ task.name }}</span>
          <span>·</span>
          <span>{{ task.total_cases }} 条用例</span>
          <span>·</span>
          <span>{{ task.environment_name || '未绑定环境' }}</span>
          <span>·</span>
          <span>并发 {{ task.concurrency }} / QPS {{ task.qps_limit }}</span>
          <span>·</span>
          <span>
            {{ (task.retry_on_error ?? task.retry_on_env_error) ? `异常失败自动重试 ${task.max_error_retries ?? task.max_env_retries} 次` : '异常失败不重试' }}
          </span>
          <template v-if="task.enable_self_check">
            <span>·</span>
            <span class="text-violet-700">失败追问自检</span>
          </template>
          <template v-if="canInProject('execution:retry') && canResume">
            <span>·</span>
            <span class="text-amber-700">未完成 {{ task.unfinished_cases }} 条，可继续执行</span>
          </template>
          <template v-if="isPlan">
            <span>·</span>
            <span class="text-sky-700">{{ taskScheduleLabel(task) }}</span>
            <template v-if="planWaiting">
              <span>·</span>
              <span>{{ planActive ? `下次触发 ${formatDateTime(task.next_run_at)}` : '计划已停止' }}</span>
            </template>
          </template>
        </p>
      </div>
      <div class="flex flex-wrap items-center gap-2">
        <StatusPill
          v-if="task"
          :status="
            (planWaiting && !planActive) || isPlanStopped(task)
              ? 'ABORTED'
              : task.control_state === 'ABORTING' && task.status === 'RUNNING'
                ? 'ABORTING'
                : task.status
          "
          :label="
            (planWaiting && !planActive) || isPlanStopped(task)
              ? '已停止'
              : task.control_state === 'ABORTING' && task.status === 'RUNNING'
                ? '终止中'
                : null
          "
        />
        <button
          v-if="canInProject('task:export')"
          class="btn-ghost btn-xs"
          :disabled="!task || exporting"
          title="人读视图，超长字段按 Excel 上限截断"
          @click="emit('export', 'xlsx')"
        >
          {{ exporting ? '导出中…' : '导出 Excel' }}
        </button>
        <button
          v-if="canInProject('task:export')"
          class="btn-ghost btn-xs"
          :disabled="!task || exporting"
          title="完整数据（JSONL），超长字段不截断，适合程序消费"
          @click="emit('export', 'jsonl')"
        >
          {{ exporting ? '导出中…' : '导出 JSONL' }}
        </button>
        <button v-if="canInProject('task:create') && canRunNow" class="btn-primary btn-xs" @click="emit('run-now')">
          立即执行
        </button>
        <button
          v-if="canInProject('task:create') && canEnablePlan"
          class="btn-ghost btn-xs"
          @click="emit('toggle-plan', true)"
        >
          启用计划
        </button>
        <button v-if="canInProject('task:stop') && canStopPlan" class="btn-danger btn-xs" @click="emit('stop-plan')">
          停止计划
        </button>
        <button v-if="canInProject('task:create') && canStart" class="btn-primary btn-xs" @click="emit('start')">启动</button>
        <button v-if="canInProject('task:stop') && canAbort" class="btn-danger btn-xs" @click="emit('abort')">终止</button>
        <button
          v-if="canInProject('execution:retry') && canResume"
          class="btn-primary btn-xs"
          title="只补跑未完成的用例，已有结果保持不动"
          @click="emit('resume')"
        >
          继续执行
        </button>
        <button
          v-if="canInProject('execution:retry') && canRetryFailed"
          class="btn-ghost btn-xs"
          title="重跑失败/异常/已终止的用例，已通过结果保留"
          @click="emit('retry-failed')"
        >
          失败重跑
        </button>
        <button
          v-if="canInProject('execution:retry') && canContinueRounds"
          class="btn-ghost btn-xs"
          title="保留失败轮结果，从下一轮继续执行"
          @click="emit('continue-rounds')"
        >
          继续剩余轮次
        </button>
      </div>
    </header>

    <div v-if="!task" class="px-5">
      <EmptyState title="还没有批量任务" description="在右上角新建批量任务，选择一个或多个用例开始回归。" />
    </div>

    <template v-else>
      <div v-if="planWaiting" class="space-y-4 px-5 py-5">
        <div class="rounded-xl border border-sky-200 bg-sky-50/70 p-4">
          <div class="flex flex-wrap items-start justify-between gap-3">
            <div class="min-w-0">
              <p class="text-xs font-medium text-sky-800">定时计划</p>
              <p class="mt-1 text-sm font-semibold text-slate-900">{{ taskScheduleLabel(task) }}</p>
              <p class="mt-1 text-[11px] text-slate-600">
                {{
                  planActive
                    ? '计划生效中，到点会自动生成新的批量任务执行。'
                    : '计划已停止，不再自动触发；启用后可立即执行，已生成的历史任务不受影响。'
                }}
              </p>
            </div>
            <button v-if="canInProject('task:create') && canRunNow" class="btn-primary btn-xs" @click="emit('run-now')">
              立即执行
            </button>
          </div>
          <div class="mt-4 grid grid-cols-2 gap-3 sm:grid-cols-4">
            <div>
              <p class="text-[10px] uppercase tracking-wider text-slate-500">下次触发</p>
              <p class="mt-0.5 text-sm font-medium tabular-nums text-slate-900">
                {{ planActive ? formatDateTime(task.next_run_at) : '—' }}
              </p>
            </div>
            <div>
              <p class="text-[10px] uppercase tracking-wider text-slate-500">上次触发</p>
              <p class="mt-0.5 text-sm font-medium tabular-nums text-slate-900">
                {{ formatDateTime(task.last_run_at) }}
              </p>
            </div>
            <div>
              <p class="text-[10px] uppercase tracking-wider text-slate-500">用例数</p>
              <p class="mt-0.5 text-sm font-medium tabular-nums text-slate-900">
                {{ task.total_cases }}
              </p>
            </div>
            <div>
              <p class="text-[10px] uppercase tracking-wider text-slate-500">触发后</p>
              <p class="mt-0.5 text-sm font-medium text-slate-900">克隆新任务执行</p>
            </div>
          </div>
        </div>
        <p class="text-[11px] text-slate-500">
          每次触发都会生成一条独立批量任务，进度、指标与失败重跑互不影响；可在左侧任务列表中查看历史执行。
        </p>
      </div>

      <template v-else>
      <div class="border-b border-slate-200 px-5 py-4">
        <div class="flex items-center justify-between gap-3 text-xs text-slate-600">
          <span class="flex min-w-0 items-center gap-1.5">
            <RollingNumber :value="displayCount" :max-digits="countDigits" class="task-progress-count" />
            <span class="text-[11px] text-slate-500">/ {{ totalCases }} 条已完成</span>
          </span>
          <span class="task-progress-percent">
            <RollingNumber :value="percentInteger" :max-digits="3" />
            <span class="task-progress-pct-dot">.</span>
            <span class="task-progress-pct-tenths">{{ percentTenths }}</span>
            <span class="task-progress-pct-sign">%</span>
          </span>
        </div>
        <div class="task-progress-track mt-2" :class="{ 'is-running': taskRunning }">
          <div
            class="task-progress-fill"
            :style="{ width: `${Math.min(100, Math.max(0, progress))}%` }"
          />
          <span
            v-if="taskRunning && progress > 0"
            class="task-progress-head"
            :style="{ left: `${Math.min(100, Math.max(0, progress))}%` }"
          />
        </div>
        <div v-if="segmented.length" class="mt-3 flex h-2 overflow-hidden rounded-full bg-slate-100">
          <div
            v-for="segment in segmented"
            :key="segment.key"
            class="h-full transition-all duration-500"
            :class="segment.color"
            :style="{ width: `${(segment.count / distributionTotal) * 100}%` }"
            :title="`${segment.label}: ${segment.count}`"
          />
        </div>
        <div class="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-[11px] text-slate-500">
          <span v-for="segment in segmented" :key="segment.key" class="inline-flex items-center gap-1.5">
            <span class="h-1.5 w-1.5 rounded-full" :class="segment.color" />
            {{ segment.label }}
            <MetricValue :value="segment.count" format="number" :duration="320" />
          </span>
        </div>
      </div>

      <div class="grid grid-cols-2 gap-3 border-b border-slate-200 px-5 py-4 sm:grid-cols-3 xl:grid-cols-7">
        <div v-for="item in stats" :key="item.label">
          <p class="text-[10px] uppercase tracking-wider text-slate-500">
            {{ item.label }}
          </p>
          <div
            class="mt-0.5 flex flex-wrap items-baseline gap-x-1.5 gap-y-0.5 text-xl font-semibold leading-tight tracking-[-0.02em] tabular-nums text-slate-900"
          >
            <MetricValue
              v-if="!item.text"
              :value="item.value ?? null"
              :format="item.format ?? 'number'"
            />
            <span v-else>{{ item.text }}</span>
          </div>
          <p v-if="item.hint" class="mt-0.5 text-[10px] text-slate-500">
            <SwapText :text="item.hint" />
          </p>
        </div>
      </div>

      <div v-if="analysisProgress" class="border-b border-slate-200 px-5 py-4">
        <div class="flex flex-wrap items-start justify-between gap-3">
          <div class="min-w-0">
            <h3 class="panel-title">责任人分析进度</h3>
            <p class="mt-0.5 text-[11px] text-slate-500">
              已分析 {{ analysisProgress.analyzed }} / {{ analysisProgress.total }} 条执行用例 ·
              待分析 {{ analysisProgress.pending }} 条；按用例责任人汇总，同用例只取最新一次执行。
            </p>
          </div>
          <div class="text-right">
            <p class="text-xl font-semibold tabular-nums text-slate-900">
              {{ formatPercent(analysisProgress.analyzed_rate, 1) }}
            </p>
            <p class="text-[10px] uppercase tracking-wider text-slate-500">分析完成度</p>
          </div>
        </div>
        <div class="mt-2 h-1.5 overflow-hidden rounded-full bg-slate-100">
          <div
            class="h-full rounded-full bg-emerald-500 transition-[width] duration-300 ease-out"
            :style="{
              width: `${Math.min(100, Math.max(0, analysisProgress.analyzed_rate ?? 0))}%`,
            }"
          />
        </div>
        <div
          v-if="analysisProgress.owners.length"
          class="mt-3 grid gap-2 sm:grid-cols-2 xl:grid-cols-3"
        >
          <div
            v-for="bucket in analysisProgress.owners"
            :key="bucket.owner"
            class="rounded-xl border border-slate-200 bg-slate-50/60 px-3 py-2.5"
          >
            <div class="flex items-center justify-between gap-2">
              <span class="min-w-0 truncate text-xs font-medium text-slate-800" :title="bucket.owner">
                {{ bucket.owner }}
              </span>
              <span class="flex-none text-[11px] tabular-nums text-slate-600">
                {{ bucket.analyzed }}/{{ bucket.total }}
              </span>
            </div>
            <div class="mt-1.5 h-1 overflow-hidden rounded-full bg-slate-200/80">
              <div
                class="h-full rounded-full transition-[width] duration-300 ease-out"
                :class="bucket.pending ? 'bg-amber-500' : 'bg-emerald-500'"
                :style="{
                  width: `${Math.min(100, Math.max(0, bucket.analyzed_rate ?? 0))}%`,
                }"
              />
            </div>
            <p class="mt-1 text-[10px] text-slate-500">
              <span :class="bucket.pending ? 'text-amber-700' : 'text-emerald-700'">
                {{ bucket.pending ? `待分析 ${bucket.pending} 条` : '已全部完成' }}
              </span>
              · 完成度 {{ formatPercent(bucket.analyzed_rate, 1) }}
            </p>
          </div>
        </div>
        <p v-else class="mt-3 text-[11px] text-slate-500">
          本批次还没有可统计的执行结果。
        </p>
      </div>

      <div>
        <div class="flex flex-wrap items-center justify-between gap-2 px-5 pt-4">
          <div>
            <h3 class="panel-title">用例执行结果</h3>
            <p class="mt-0.5 text-[11px] text-slate-500">
              {{ latestPerCase ? '按用例只保留最新一次尝试' : '展示每次尝试（含失败重跑）' }}；点击行进入该用例的单笔执行结果页。
            </p>
          </div>
          <div class="flex flex-wrap items-center gap-2">
            <div class="inline-flex rounded-lg border border-slate-200 bg-slate-50 p-0.5 text-[11px]">
              <button
                class="rounded-md px-2.5 py-1 transition"
                :class="
                  latestPerCase
                    ? 'bg-white font-medium text-slate-900 shadow-xs'
                    : 'text-slate-500 hover:text-slate-800'
                "
                @click="emit('mode-change', true)"
              >
                用例最新
              </button>
              <button
                class="rounded-md px-2.5 py-1 transition"
                :class="
                  !latestPerCase
                    ? 'bg-white font-medium text-slate-900 shadow-xs'
                    : 'text-slate-500 hover:text-slate-800'
                "
                @click="emit('mode-change', false)"
              >
                全部尝试
              </button>
            </div>
            <span class="text-[11px] text-slate-500">
              共 <MetricValue :value="executionTotal" format="number" :duration="320" /> {{ latestPerCase ? '条用例' : '次执行' }}
            </span>
          </div>
        </div>
        <div class="flex flex-wrap items-end gap-3 px-5 pt-3">
          <div class="w-40">
            <label class="label">执行状态</label>
            <select v-model="filterStatus" class="input !py-1.5 text-xs" @change="emitFilters">
              <SelectButton />
              <option value="">全部状态</option>
              <option v-for="option in statusFilterOptions" :key="option.value" :value="option.value">
                {{ option.label }}{{ latestPerCase ? `（${option.count}）` : '' }}
              </option>
            </select>
          </div>
          <div class="w-64">
            <label class="label">用例搜索</label>
            <div class="relative">
              <svg
                class="pointer-events-none absolute left-3 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-slate-400"
                viewBox="0 0 24 24"
                fill="none"
                stroke="currentColor"
                stroke-width="1.8"
                aria-hidden="true"
              >
                <circle cx="11" cy="11" r="7" />
                <path stroke-linecap="round" d="m20 20-3.5-3.5" />
              </svg>
              <input
                v-model="filterKeyword"
                class="input !py-1.5 !pl-9 text-xs"
                type="search"
                placeholder="搜索用例编号 / 名称，输入即筛（分号分隔多词）"
                @input="scheduleFilters"
                @keyup.enter="emitFilters"
              />
            </div>
          </div>
          <div class="flex items-end gap-1.5">
            <div class="w-36">
              <label class="label">得分</label>
              <select
                v-model="filterScorePreset"
                class="input !py-1.5 text-xs"
                @change="onScorePresetChange"
              >
                <SelectButton />
                <option value="">全部得分</option>
                <option value="gte90">≥ 90</option>
                <option value="gte60">≥ 60</option>
                <option value="80-89">80 – 89</option>
                <option value="60-79">60 – 79</option>
                <option value="lt60">&lt; 60</option>
                <option value="custom">自定义区间…</option>
              </select>
            </div>
            <div v-if="filterScorePreset === 'custom'" class="flex items-center gap-1.5">
              <input
                v-model="filterMinScore"
                class="input !w-[68px] !py-1.5 !px-2 text-center text-xs tabular-nums"
                type="number"
                min="0"
                max="100"
                placeholder="最低分"
                @input="onCustomScoreInput"
                @keyup.enter="emitFilters"
              />
              <span class="text-xs text-slate-400">—</span>
              <input
                v-model="filterMaxScore"
                class="input !w-[68px] !py-1.5 !px-2 text-center text-xs tabular-nums"
                type="number"
                min="0"
                max="100"
                placeholder="最高分"
                @input="onCustomScoreInput"
                @keyup.enter="emitFilters"
              />
            </div>
          </div>
          <div class="w-40">
            <label class="label">排序方式</label>
            <select v-model="filterSort" class="input !py-1.5 text-xs" @change="emitFilters">
              <SelectButton />
              <option value="">默认排序</option>
              <option value="score_desc">得分从高到低</option>
              <option value="score_asc">得分从低到高</option>
              <option value="latency_desc">时延从高到低</option>
              <option value="latency_asc">时延从低到高</option>
            </select>
          </div>
          <button v-if="hasFilter" class="btn-ghost btn-xs" @click="resetFilters">
            重置筛选
          </button>
        </div>
        <div
          v-if="selectionAvailable"
          class="mx-5 mt-3 flex flex-wrap items-center gap-2 rounded-xl border border-indigo-100 bg-indigo-50/50 px-3 py-2 text-xs text-slate-600"
        >
          <span class="font-medium text-slate-800">批量重试</span>
          <span class="text-slate-500">已选 {{ selectedCaseIds.length }} 条</span>
          <span class="h-3 w-px bg-slate-300" />
          <span class="text-[11px] text-slate-500">按状态勾选</span>
          <button
            v-for="group in candidateGroups"
            :key="group.status"
            type="button"
            class="rounded-full border px-2 py-0.5 text-[11px] transition"
            :class="
              isStatusGroupSelected(group)
                ? 'border-indigo-300 bg-indigo-100 text-indigo-700'
                : 'border-slate-200 bg-white text-slate-600 hover:border-indigo-200 hover:text-indigo-600'
            "
            :title="`${isStatusGroupSelected(group) ? '取消勾选' : '勾选'}全部「${statusLabel(group.status)}」用例（${group.caseIds.length} 条，含其他页）`"
            @click="toggleStatusSelection(group)"
          >
            {{ statusLabel(group.status) }} {{ group.caseIds.length }}
          </button>
          <span v-if="retryCandidates && candidateGroups.length === 0" class="text-[11px] text-slate-400">
            暂无可重试用例
          </span>
          <button
            v-if="retryCandidates && selectableCandidateTotal > 0 && !allCandidatesSelected"
            type="button"
            class="text-[11px] text-indigo-600 hover:underline"
            @click="selectAllCandidates"
          >
            全选可重试
          </button>
          <button
            v-if="selectedCaseIds.length"
            type="button"
            class="text-[11px] text-slate-500 hover:text-slate-700 hover:underline"
            @click="clearSelection"
          >
            清空
          </button>
          <div class="ml-auto flex items-center gap-2">
            <span class="hidden text-[11px] text-slate-500 sm:inline">
              勾选后可一次提交，按顺序逐条执行
            </span>
            <button
              class="btn-primary btn-xs"
              :disabled="selectedCaseIds.length === 0"
              @click="submitBatchRetry"
            >
              重试选中（{{ selectedCaseIds.length }}）
            </button>
          </div>
        </div>
        <div class="mt-2 overflow-x-auto">
          <table class="table-shell">
          <thead>
            <tr>
              <th v-if="selectionAvailable" class="th w-8">
                <input
                  type="checkbox"
                  class="h-3.5 w-3.5 rounded-sm border-slate-300 text-indigo-600 focus:ring-indigo-500"
                  :checked="pageAllSelected"
                  :indeterminate="pageSomeSelected"
                  :disabled="pageSelectableIds.length === 0"
                  title="勾选 / 取消本页全部可重试用例"
                  @change="togglePageSelection"
                />
              </th>
              <th class="th">执行号</th>
              <th class="th">用例</th>
              <th class="th">责任人</th>
              <th class="th">分析</th>
              <th class="th">
                状态
                <span
                  v-if="!executionSort"
                  class="ml-1 rounded-sm bg-indigo-50 px-1 py-0.5 text-[9px] font-medium normal-case tracking-normal text-indigo-600"
                  title="默认按执行中优先排序：运行中/等待中在前，已完成在后"
                >
                  执行中优先
                </span>
              </th>
              <th class="th">
                <button
                  class="inline-flex items-center gap-1 transition"
                  :class="
                    filterSort === 'score_desc' || filterSort === 'score_asc'
                      ? 'text-indigo-600'
                      : 'hover:text-slate-700'
                  "
                  title="点击切换得分排序"
                  @click="toggleScoreSort"
                >
                  得分
                  <span class="text-[9px] leading-none">
                    {{ filterSort === 'score_asc' ? '▲' : filterSort === 'score_desc' ? '▼' : '↕' }}
                  </span>
                </button>
              </th>
              <th class="th">轮次</th>
              <th class="th">尝试</th>
              <th class="th">
                <button
                  class="inline-flex items-center gap-1 transition"
                  :class="
                    filterSort === 'latency_desc' || filterSort === 'latency_asc'
                      ? 'text-indigo-600'
                      : 'hover:text-slate-700'
                  "
                  title="点击切换时延排序"
                  @click="toggleLatencySort"
                >
                  时延
                  <span class="text-[9px] leading-none">
                    {{
                      filterSort === 'latency_asc'
                        ? '▲'
                        : filterSort === 'latency_desc'
                          ? '▼'
                          : '↕'
                    }}
                  </span>
                </button>
              </th>
              <th class="th">开始时间</th>
              <th class="th text-right">操作</th>
            </tr>
          </thead>
          <TransitionGroup tag="tbody" name="exec-list">
            <tr
              v-for="item in sortedExecutions"
              :key="item.id"
              class="cursor-pointer"
              @click="emit('select-execution', item.id)"
            >
              <td v-if="selectionAvailable" class="td">
                <input
                  type="checkbox"
                  class="h-3.5 w-3.5 rounded-sm border-slate-300 text-indigo-600 focus:ring-indigo-500"
                  :checked="isCaseSelected(item)"
                  :disabled="!canRetryCase(item)"
                  :title="canRetryCase(item) ? '勾选该用例' : '该用例当前不可重试'"
                  @click.stop
                  @change="toggleCaseSelection(item)"
                />
              </td>
              <td class="td font-mono text-xs text-slate-500">#{{ item.id }}</td>
              <td class="td">
                <button
                  v-if="item.case_id !== null && item.case_id !== undefined"
                  type="button"
                  class="max-w-[240px] truncate font-mono text-xs text-slate-800 underline decoration-dotted underline-offset-2 transition hover:text-indigo-600"
                  :title="`查看用例详情：${item.case_code || `用例 #${item.case_id}`}`"
                  @click.stop="emit('open-case', item.case_id)"
                >
                  {{ item.case_code || `用例 #${item.case_id}` }}
                </button>
                <p v-else class="max-w-[240px] truncate font-mono text-xs text-slate-800">
                  {{ item.case_code || '—' }}
                </p>
                <p class="mt-0.5 flex max-w-[240px] items-center gap-1 truncate text-[11px] text-slate-500">
                  <span class="truncate">{{ item.case_name || '—' }} · v{{ item.case_version }}</span>
                  <span
                    v-if="item.manual_issue_type || item.manual_root_cause || item.marked_at"
                    class="flex-none rounded-sm border border-amber-200 bg-amber-50 px-1 text-[9px] font-medium text-amber-700"
                    :title="item.manual_root_cause || '已人工标记'"
                  >
                    已标记
                  </span>
                  <span v-if="item.attempt_no > 1" class="flex-none text-amber-700">· 第 <SwapText :text="item.attempt_no" /> 次尝试</span>
                </p>
              </td>
              <td class="td max-w-[120px] text-xs">
                <span v-if="item.owner" class="block truncate text-slate-700" :title="item.owner">
                  {{ item.owner }}
                </span>
                <span v-else class="text-slate-400">未分配</span>
              </td>
              <td class="td">
                <span
                  v-if="isAnalyzed(item)"
                  class="inline-flex rounded-sm border border-emerald-200 bg-emerald-50 px-1.5 py-0.5 text-[10px] font-medium text-emerald-700"
                  :title="analysisBadgeTitle(item)"
                >
                  已分析
                </span>
                <button
                  v-else-if="canInProject('execution:annotate')"
                  type="button"
                  class="inline-flex rounded-sm border border-slate-200 bg-white px-1.5 py-0.5 text-[10px] text-slate-500 transition hover:border-indigo-200 hover:text-indigo-600"
                  title="快捷标记该执行结果已完成分析"
                  @click.stop="emit('mark-analyzed', item.id)"
                >
                  待分析
                </button>
                <span v-else class="text-[10px] text-slate-400">待分析</span>
              </td>
              <td class="td"><StatusPill :status="item.status" size="sm" /></td>
              <td class="td">
                <div class="flex items-center gap-2">
                  <div class="h-1 w-14 overflow-hidden rounded-full bg-slate-100">
                    <div
                      class="h-full rounded-full transition-all"
                      :class="scoreBarClass(item.total_score)"
                      :style="{ width: `${scorePercent(item.total_score)}%` }"
                    />
                  </div>
                  <span
                    class="tabular-nums"
                    :class="isLowScore(item.total_score) ? 'font-medium text-rose-600' : ''"
                  >
                    <SwapText :text="formatScore(item.total_score)" />
                  </span>
                </div>
              </td>
              <td class="td tabular-nums"><SwapText :text="item.turns_used" /></td>
              <td class="td tabular-nums"><SwapText :text="item.attempt_no" /></td>
              <td class="td tabular-nums"><SwapText :text="formatMs(item.latency_ms)" /></td>
              <td class="td text-xs text-slate-500">
                <SwapText :text="formatDateTime(item.started_at)" />
              </td>
              <td class="td text-right" @click.stop>
                <ActionMenu :items="executionMenuItems(item)" />
              </td>
            </tr>
          </TransitionGroup>
          </table>
        </div>
        <EmptyState
          v-if="executions.length === 0"
          compact
          :title="hasFilter ? '没有符合筛选条件的执行记录' : '暂无执行记录'"
          :description="
            hasFilter
              ? '可调整执行状态、得分区间或搜索关键词后重试。'
              : '任务启动后，每条用例的结果会实时出现在这里。'
          "
        >
          <button v-if="hasFilter" class="btn-ghost btn-xs mt-1" @click="resetFilters">
            重置筛选
          </button>
        </EmptyState>
        <PaginationBar
          v-if="executionTotal > 0"
          :total="executionTotal"
          :page="executionPage"
          :page-size="executionPageSize"
          :page-size-options="executionPageSizeOptions"
          :show-summary="false"
          unit="次执行"
          @update:page="(next) => emit('page-change', next)"
          @update:page-size="(size) => emit('page-size-change', size)"
        />
      </div>
      </template>
    </template>
  </section>
</template>
