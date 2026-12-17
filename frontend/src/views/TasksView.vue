<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useConfirm } from '../composables/useConfirm'
import { useTaskEventStream } from '../composables/useTaskEventStream'
import { api } from '../api'
import RowActions from '../components/RowActions.vue'
import type { RowActionItem } from '../components/RowActions.vue'
import EmptyState from '../components/EmptyState.vue'
import PageHeader from '../components/PageHeader.vue'
import PaginationBar from '../components/PaginationBar.vue'
import StatusPill from '../components/StatusPill.vue'
import TaskCreateModal from './components/TaskCreateModal.vue'
import type { BatchTask, TaskProgressEvent, TaskScheduleType } from '../types'
import { errorMessage } from '../utils/errors'
import { formatDateTime, formatPercent, statusLabel } from '../utils/format'
import { fetchAllPages, readPageSize, savePageSize } from '../utils/pagination'
import { hasKeyword } from '../utils/search'
import {
  canStopPlanTask,
  isContinuousPlanTask,
  isExecutedOneShotSchedule,
  isPlanStopped,
  isPlanTask,
  isPlanWaitingState,
  taskScheduleLabel,
} from '../utils/schedule'
import { useToastStore } from '../stores/toast'
import SelectButton from '../components/SelectButton.vue'
import { usePermissions } from '../composables/usePermissions'
import { isAbortError, useLatestRequest } from '../composables/useLatestRequest'

const route = useRoute()
const router = useRouter()
const toast = useToastStore()
const { canInProject } = usePermissions()
const confirm = useConfirm()

const PAGE_SIZE_OPTIONS = [20, 50, 100]
const pageSize = ref(readPageSize('tasks.pageSize', 20, PAGE_SIZE_OPTIONS))

const STATUS_OPTIONS = [
  { value: '', label: '全部状态' },
  { value: 'SCHEDULED', label: '计划中' },
  { value: 'PENDING', label: '等待中' },
  { value: 'RUNNING', label: '执行中' },
  { value: 'COMPLETED', label: '已完成' },
  { value: 'ABORTED', label: '已终止' },
  { value: 'FAILED', label: '执行失败' },
]

const SCHEDULE_OPTIONS: Array<{ value: '' | TaskScheduleType; label: string }> = [
  { value: '', label: '全部方式' },
  { value: 'IMMEDIATE', label: '立即执行' },
  { value: 'SCHEDULED', label: '指定时间' },
  { value: 'DAILY', label: '每天定时' },
  { value: 'WEEKLY', label: '每周定时' },
]

const initialKeyword = typeof route.query.keyword === 'string' ? route.query.keyword : ''
const initialStatus = typeof route.query.status === 'string' ? route.query.status : ''
const initialSchedule =
  typeof route.query.schedule_type === 'string' ? route.query.schedule_type : ''

const tasks = ref<BatchTask[]>([])
const total = ref(0)
const page = ref(1)
const loading = ref(false)
const keyword = ref(initialKeyword)
const statusFilter = ref(
  STATUS_OPTIONS.some((item) => item.value && item.value === initialStatus) ? initialStatus : '',
)
const scheduleFilter = ref<'' | TaskScheduleType>(
  SCHEDULE_OPTIONS.some((item) => item.value && item.value === initialSchedule)
    ? (initialSchedule as TaskScheduleType)
    : '',
)
const busyIds = ref<Set<number>>(new Set())
function isBusy(id: number): boolean {
  return busyIds.value.has(id)
}
const showCreate = ref(false)
const copySource = ref<BatchTask | null>(null)

const selectedIds = ref<number[]>([])
const batchDeleting = ref(false)
const pageAllSelected = computed(
  () =>
    tasks.value.length > 0 &&
    tasks.value.every((item) => selectedIds.value.includes(item.id)),
)

const pageCount = computed(() => Math.max(1, Math.ceil(total.value / pageSize.value)))
const hasFilter = computed(() =>
  Boolean(hasKeyword(keyword.value) || statusFilter.value || scheduleFilter.value),
)

// 只有 RUNNING 任务的进度会持续变化；PENDING 任务需要用户手动启动或由计划派发，
// 启动/终止等操作后列表会主动刷新，因此无需定时轮询。
// 列表进度由 WebSocket 推送，不再定时轮询。
let searchTimer: number | null = null
const tasksLatest = useLatestRequest()
let followUpTimer: number | null = null
let liveReloadTimer: number | null = null
let lastLoadAt = 0

async function load(silent = false): Promise<boolean> {
  // R3 M-05：静默刷新不得打断在途的手动加载。否则手动请求被 begin() abort，
  // 它的 finally 因 isLatest()=false 跳过 loading=false，而 silent 请求又不改
  // loading，最终 loading 永久卡在 true。
  if (silent && loading.value) return false
  // R2 FINAL-38：既有请求序号守卫平滑统一到 useLatestRequest（同时取消上一次在途请求）
  const run = tasksLatest.begin()
  lastLoadAt = Date.now()
  if (!silent) loading.value = true
  try {
    const data = await api.tasks.list(
      {
        page: page.value,
        page_size: pageSize.value,
        keyword: keyword.value.trim() || undefined,
        status: statusFilter.value || undefined,
        schedule_type: scheduleFilter.value || undefined,
      },
      run.signal,
    )
    if (!run.isLatest()) return false
    tasks.value = data.items
    total.value = data.total
    if (page.value > 1 && data.items.length === 0 && data.total > 0) {
      page.value = Math.max(1, Math.ceil(data.total / pageSize.value))
      return await load(silent)
    }
    return true
  } catch (exc) {
    if (run.isLatest() && !silent && !isAbortError(exc)) toast.error(errorMessage(exc))
    return false
  } finally {
    // 只由最新请求复位 loading：静默请求成为最新时也必须兜底复位，
    // 避免任何“新请求 silent 不改 loading、旧请求被取消跳过复位”的死锁。
    if (run.isLatest()) loading.value = false
  }
}

async function refreshList(): Promise<void> {
  if (await load()) toast.success('刷新成功')
}

/** 动作接口返回后，后端的运行状态可能还没落库；补一次延迟刷新避免列表停在旧状态。 */
function scheduleFollowUpReload(): void {
  if (followUpTimer !== null) window.clearTimeout(followUpTimer)
  followUpTimer = window.setTimeout(() => {
    followUpTimer = null
    void load(true)
  }, 900)
}

function scheduleListReload(): void {
  if (liveReloadTimer !== null) return
  liveReloadTimer = window.setTimeout(() => {
    liveReloadTimer = null
    void load(true)
  }, 500)
}

function applyProgress(event: TaskProgressEvent): void {
  if (!event || event.type === 'ping' || event.type === 'execution_annotation') return
  const terminal = Boolean(
    event.status && ['COMPLETED', 'ABORTED', 'FAILED'].includes(event.status),
  )
  const index = tasks.value.findIndex((item) => item.id === event.task_id)
  if (index < 0) {
    // 只有任务级事件（新任务/新轮次/状态变化或终态收口）需要补列表；
    // 用例开始/完成属于执行明细，不触发列表整体重拉。
    if (!event.execution && (event.type === 'status' || terminal)) {
      scheduleListReload()
    }
    return
  }
  const current = tasks.value[index]
  const previousStatus = current.status
  const totalCases = event.total_cases ?? current.total_cases
  const finishedCases = event.finished_cases ?? current.finished_cases
  tasks.value.splice(index, 1, {
    ...current,
    status: event.status ?? current.status,
    control_state: event.control_state ?? current.control_state,
    finished_cases: finishedCases,
    total_cases: totalCases,
    unfinished_cases: Math.max(0, totalCases - finishedCases),
    pass_count: event.pass_count ?? current.pass_count,
    fail_count: event.fail_count ?? current.fail_count,
    error_count: event.error_count ?? current.error_count,
    max_turns_count: event.max_turns_count ?? current.max_turns_count,
    error_message: event.message ?? current.error_message,
    schedule_active: event.schedule_active ?? current.schedule_active,
    next_run_at: event.next_run_at !== undefined ? event.next_run_at : current.next_run_at,
    last_run_at: event.last_run_at !== undefined ? event.last_run_at : current.last_run_at,
  })
  // 任务级状态变化或终态到达后补一次列表，刷新链状态聚合与精确字段。
  if (terminal || (event.status && event.status !== previousStatus)) {
    scheduleListReload()
  }
}

// 列表更新完全由 WebSocket 事件驱动；连接建立后补一次对账。
// onMounted 刚 load 过的 1.2s 内不重复拉取（防止挂载 + 连接建立双重加载）。
useTaskEventStream(applyProgress, {
  onOpen: () => {
    if (Date.now() - lastLoadAt > 1200) void load(true)
  },
})

function syncQuery(): void {
  const query: Record<string, string> = {}
  if (keyword.value.trim()) query.keyword = keyword.value.trim()
  if (statusFilter.value) query.status = statusFilter.value
  if (scheduleFilter.value) query.schedule_type = scheduleFilter.value
  void router.replace({ name: 'tasks', query })
}

function applyFilters(): void {
  if (searchTimer !== null) {
    window.clearTimeout(searchTimer)
    searchTimer = null
  }
  clearSelection()
  page.value = 1
  syncQuery()
  void load()
}

function onKeywordInput(): void {
  if (searchTimer !== null) window.clearTimeout(searchTimer)
  searchTimer = window.setTimeout(() => {
    clearSelection()
    page.value = 1
    syncQuery()
    void load()
  }, 350)
}

function resetFilters(): void {
  if (searchTimer !== null) {
    window.clearTimeout(searchTimer)
    searchTimer = null
  }
  keyword.value = ''
  statusFilter.value = ''
  scheduleFilter.value = ''
  clearSelection()
  page.value = 1
  syncQuery()
  void load()
}

function goPage(next: number): void {
  if (next < 1 || next > pageCount.value || next === page.value) return
  page.value = next
  void load()
}

function changePageSize(size: number): void {
  pageSize.value = size
  savePageSize('tasks.pageSize', size)
  page.value = 1
  void load()
}

// ------------------------------------------------------------------ 行内判断
function planWaiting(task: BatchTask): boolean {
  return isPlanWaitingState(task)
}

function canEnablePlanRow(task: BatchTask): boolean {
  return planWaiting(task) && !planActive(task) && isRecurring(task)
}

function planActive(task: BatchTask): boolean {
  return Boolean(task.schedule_active && task.status === 'SCHEDULED')
}

function isRecurring(task: BatchTask): boolean {
  return task.schedule_type === 'DAILY' || task.schedule_type === 'WEEKLY'
}

/** 是否会派生独立执行批次：计划类任务（含单次指定时间计划），或连续多轮任务。 */
function hasDerivedRuns(task: BatchTask): boolean {
  return isPlanTask(task) || (task.repeat_rounds ?? 1) > 1
}

/** 已执行批次数量：立即执行的多轮任务，首轮即任务自身，需要额外 +1。 */
function executedRunCount(task: BatchTask): number {
  const derived = task.run_count ?? 0
  if (
    (task.repeat_rounds ?? 1) > 1 &&
    task.schedule_type === 'IMMEDIATE' &&
    task.started_at
  ) {
    return derived + 1
  }
  return derived
}

function progressOf(task: BatchTask): number {
  // 连续多轮链：进度按「已收口轮次 / 计划轮数」展示，避免第 1 轮完成就显示 100%。
  if (task.chain_status && (task.repeat_rounds ?? 1) > 1) {
    return Math.min(
      100,
      Math.round(((task.chain_finished_rounds ?? 0) / (task.repeat_rounds ?? 1)) * 100),
    )
  }
  if (!task.total_cases) return 0
  return Math.min(100, Math.round((task.finished_cases / task.total_cases) * 100))
}

function displayStatus(task: BatchTask): string {
  return task.chain_status ?? task.active_run_status ?? task.status
}

function passRateOf(task: BatchTask): number {
  if (!task.finished_cases) return 0
  return (task.pass_count / task.finished_cases) * 100
}

function canRetry(task: BatchTask): boolean {
  if (task.available_actions) return task.available_actions.includes('retry_failed')
  return (
    !planWaiting(task) &&
    !isPlanTask(task) &&
    !isContinuousPlanTask(task) &&
    ['COMPLETED', 'ABORTED', 'FAILED'].includes(task.status)
  )
}

/** 可续做：非计划批次已终止/异常结束，且仍有未完成用例。 */
function canResume(task: BatchTask): boolean {
  if (task.available_actions) return task.available_actions.includes('resume')
  return (
    !planWaiting(task) &&
    !isPlanTask(task) &&
    !isContinuousPlanTask(task) &&
    ['ABORTED', 'FAILED'].includes(task.status) &&
    (task.unfinished_cases ?? 0) > 0
  )
}

// ------------------------------------------------------------------ 行内操作
async function withAction(
  task: BatchTask,
  action: () => Promise<void>,
  options: { refresh?: boolean } = {},
): Promise<void> {
  if (busyIds.value.has(task.id)) return
  busyIds.value = new Set([...busyIds.value, task.id])
  try {
    await action()
  } catch (exc) {
    // 动作失败（例如任务已被其它入口启动导致 409）时也要同步一次，避免列表停在旧状态。
    toast.error(errorMessage(exc))
  } finally {
    const next = new Set(busyIds.value)
    next.delete(task.id)
    busyIds.value = next
    if (options.refresh !== false) {
      await load(true)
      scheduleFollowUpReload()
    }
  }
}

function openDetail(task: BatchTask): void {
  void router.push({ name: 'task-detail', params: { id: String(task.id) } })
}

function openCreate(): void {
  copySource.value = null
  showCreate.value = true
}

async function openCopy(task: BatchTask): Promise<void> {
  // R2 FINAL-20：列表接口默认不再返回完整 case_ids（载荷瘦身），复制任务前拉取详情
  try {
    copySource.value = await api.tasks.get(task.id)
  } catch (exc) {
    toast.error(errorMessage(exc))
    return
  }
  showCreate.value = true
}

watch(showCreate, (open) => {
  if (!open) copySource.value = null
})

async function onCreated(task: BatchTask): Promise<void> {
  await load()
  void router.push({ name: 'task-detail', params: { id: String(task.id) } })
}

async function runNow(task: BatchTask): Promise<void> {
  await withAction(
    task,
    async () => {
      const run = await api.tasks.runNow(task.id)
      toast.success(`已启动任务 ${run.code}`)
      void router.push({ name: 'task-detail', params: { id: String(run.id) } })
    },
    { refresh: false },
  )
}

async function startTask(task: BatchTask): Promise<void> {
  await withAction(task, async () => {
    await api.tasks.start(task.id)
    toast.success('任务已启动')
  })
}

async function abortTask(task: BatchTask): Promise<void> {
  const ok = await confirm({
    title: '终止任务',
    message: `确定终止任务「${task.name}」吗？`,
    detail: '已完成的执行记录会保留；未完成用例可通过「继续执行」续做，失败用例可通过「失败重跑」重跑。',
    confirmText: '终止',
    tone: 'warning',
  })
  if (!ok) return
  await withAction(task, async () => {
    await api.tasks.abort(task.id)
    toast.success('终止指令已下发')
  })
}

async function stopPlan(task: BatchTask): Promise<void> {
  const ok = await confirm({
    title: '停止计划',
    message: `确定停止计划「${task.name}」吗？`,
    detail: '停止后将不再触发后续批次，并终止当前正在执行/排队的批次；已生成的执行记录保留。',
    confirmText: '停止',
    tone: 'warning',
  })
  if (!ok) return
  await withAction(task, async () => {
    await api.tasks.stopPlan(task.id)
    toast.success('计划已停止')
  })
}

async function enablePlan(task: BatchTask): Promise<void> {
  await withAction(task, async () => {
    await api.tasks.updateSchedule(task.id, { active: true })
    toast.success('定时计划已启用')
  })
}

async function retryFailed(task: BatchTask): Promise<void> {
  await withAction(task, async () => {
    await api.tasks.retryFailed(task.id)
    toast.success('失败重跑已提交')
  })
}

async function resumeTask(task: BatchTask): Promise<void> {
  const unfinished = task.unfinished_cases ?? 0
  const ok = await confirm({
    title: '继续执行',
    message: `确定续做任务「${task.name}」中未完成的 ${unfinished} 条用例吗？`,
    detail: '已完成或已有最终判定的用例不会被重跑，结果保持不变。',
    confirmText: '继续执行',
  })
  if (!ok) return
  await withAction(task, async () => {
    const result = await api.tasks.resume(task.id)
    toast.success(result.message)
  })
}

/** 删除前置校验：与后端 409 口径保持一致，避免给出无意义的删除入口。 */
function deleteBlockedReason(task: BatchTask): string | null {
  if (task.status === 'RUNNING') return '任务正在执行，请先终止后再删除'
  if (task.status === 'PENDING') return '任务等待启动，请先终止后再删除'
  if (task.control_state === 'ABORTING') return '任务正在终止，请稍后再删除'
  if (task.active_run_id) return '仍有派生批次在执行，请先停止后再删除'
  return null
}

async function deleteTask(task: BatchTask): Promise<void> {
  const blocked = deleteBlockedReason(task)
  if (blocked) {
    toast.error(blocked)
    return
  }
  const ok = await confirm({
    title: '删除批量任务',
    message: `确定删除任务「${task.name}」吗？`,
    detail:
      task.task_role === 'PLAN'
        ? '删除后计划不再触发；已派生的执行批次会保留在任务列表中。'
        : '该任务的执行记录、轨迹与裁决结果会一并删除，且不可恢复。',
    confirmText: '删除',
    icon: 'trash',
  })
  if (!ok) return
  await withAction(task, async () => {
    await api.tasks.remove(task.id)
    selectedIds.value = selectedIds.value.filter((id) => id !== task.id)
    toast.success('任务已删除')
  })
}

// ------------------------------------------------------------------ 批量选择 / 删除
function toggleSelect(task: BatchTask): void {
  const index = selectedIds.value.indexOf(task.id)
  if (index >= 0) selectedIds.value.splice(index, 1)
  else selectedIds.value.push(task.id)
}

const selectingAll = ref(false)

async function selectAllFiltered(): Promise<void> {
  if (selectingAll.value) return
  selectingAll.value = true
  try {
    const batchSize = 200
    const query = {
      keyword: keyword.value.trim() || undefined,
      status: statusFilter.value || undefined,
      schedule_type: scheduleFilter.value || undefined,
    }
    const all = await fetchAllPages(
      (page) => api.tasks.list({ page, page_size: batchSize, ...query }),
      batchSize,
    )
    const ids = all.map((item) => item.id)
    selectedIds.value = Array.from(new Set([...selectedIds.value, ...ids]))
    toast.success(`已选中 ${ids.length} 个筛选结果`)
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    selectingAll.value = false
  }
}

async function togglePageSelection(): Promise<void> {
  // 标题栏复选框代表“当前筛选结果”：勾选即跨分页全选，取消则清空全部选择。
  if (pageAllSelected.value) {
    clearSelection()
    return
  }
  await selectAllFiltered()
}

function clearSelection(): void {
  selectedIds.value = []
}

async function batchDeleteTasks(): Promise<void> {
  const ids = [...selectedIds.value]
  if (!ids.length) return
  const ok = await confirm({
    title: '批量删除任务',
    message: `确定删除选中的 ${ids.length} 个任务吗？`,
    detail:
      '执行记录、轨迹与裁决结果会一并删除且不可恢复；执行中/等待启动的任务会自动跳过并提示原因。',
    confirmText: '删除',
    icon: 'trash',
  })
  if (!ok) return
  batchDeleting.value = true
  try {
    // 后端单次最多接收 500 个任务，筛选结果更多时按批提交并汇总结果。
    let deleted = 0
    const skipped: Array<{ task_id: number; reason: string }> = []
    const missing: number[] = []
    for (let start = 0; start < ids.length; start += 500) {
      const result = await api.tasks.batchDelete(ids.slice(start, start + 500))
      deleted += result.deleted
      skipped.push(...result.skipped)
      missing.push(...result.missing)
    }
    let message = `已删除 ${deleted} 个任务`
    if (skipped.length) message += `，${skipped.length} 个跳过`
    if (missing.length) message += `，${missing.length} 个不存在`
    toast.success(message)
    if (skipped.length) {
      const detail = skipped
        .slice(0, 3)
        .map((item) => `#${item.task_id}：${item.reason}`)
        .join('；')
      toast.error(
        `${skipped.length} 个任务未删除${
          skipped.length > 3 ? '（仅列前 3 个）' : ''
        }。${detail}`,
      )
    }
    clearSelection()
    await load()
    scheduleFollowUpReload()
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    batchDeleting.value = false
  }
}

// ------------------------------------------------------------------ 行内与更多操作
function taskRowActions(task: BatchTask): RowActionItem[] {
  const items: RowActionItem[] = []
  const busy = isBusy(task.id)
  const canCreate = canInProject('task:create')
  const canStop = canInProject('task:stop')
  const canRetryPerm = canInProject('execution:retry')
  const canDeletePerm = canInProject('task:delete')

  const canRunNow = task.available_actions
    ? task.available_actions.includes('run_now')
    : planWaiting(task) && planActive(task)
  const canStart = task.available_actions
    ? task.available_actions.includes('start')
    : task.status === 'PENDING' && !isPlanTask(task)
  const canEnablePlan = task.available_actions
    ? task.available_actions.includes('enable_plan')
    : canEnablePlanRow(task)
  const canRetryFlag = canRetryPerm && canRetry(task)
  const canResumeFlag = canRetryPerm && canResume(task)
  const canStopPlan = task.available_actions
    ? task.available_actions.includes('stop_plan')
    : canStopPlanTask(task) && !isExecutedOneShotSchedule(task)
  const canAbort = task.available_actions
    ? task.available_actions.includes('abort')
    : ['RUNNING', 'PENDING'].includes(task.status) &&
      (!isPlanTask(task) || isExecutedOneShotSchedule(task)) &&
      !isContinuousPlanTask(task)

  // 1) 最核心主状态动作放首位
  if (canCreate && canRunNow) {
    items.push({
      key: 'run_now',
      label: '立即执行',
      tone: 'primary',
      disabled: busy,
      onSelect: () => void runNow(task),
    })
  } else if (canCreate && canStart) {
    items.push({
      key: 'start',
      label: '启动',
      tone: 'primary',
      disabled: busy,
      onSelect: () => void startTask(task),
    })
  } else if (canCreate && canEnablePlan) {
    items.push({
      key: 'enable_plan',
      label: '启用计划',
      tone: 'primary',
      disabled: busy,
      onSelect: () => void enablePlan(task),
    })
  } else if (canRetryFlag) {
    items.push({
      key: 'retry_failed',
      label: '失败重跑',
      tone: 'primary',
      disabled: busy,
      onSelect: () => void retryFailed(task),
    })
  } else if (canResumeFlag) {
    items.push({
      key: 'resume',
      label: '继续执行',
      tone: 'primary',
      title: '只补跑未完成的用例，已有结果保持不动',
      disabled: busy,
      onSelect: () => void resumeTask(task),
    })
  } else if (canStop && canAbort) {
    items.push({
      key: 'abort',
      label: '终止',
      tone: 'danger',
      danger: true,
      disabled: busy,
      onSelect: () => void abortTask(task),
    })
  }

  // 2) 高频复制操作
  if (canCreate) {
    items.push({
      key: 'copy',
      label: '复制',
      onSelect: () => openCopy(task),
    })
  }

  // 3) 次级生命周期操作（如与主动作并存时收纳在更多中）
  if (canRetryFlag && canResumeFlag) {
    items.push({
      key: 'resume',
      label: '继续执行',
      title: '只补跑未完成的用例，已有结果保持不动',
      disabled: busy,
      onSelect: () => void resumeTask(task),
    })
  }
  if (canStop && canStopPlan) {
    items.push({
      key: 'stop_plan',
      label: '停止计划',
      dividerBefore: items.length > 0,
      disabled: busy,
      onSelect: () => void stopPlan(task),
    })
  }
  if (canStop && canAbort && !items.some((i) => i.key === 'abort')) {
    items.push({
      key: 'abort',
      label: '终止',
      tone: 'danger',
      danger: true,
      dividerBefore: items.length > 0,
      disabled: busy,
      onSelect: () => void abortTask(task),
    })
  }

  // 4) 删除
  if (canDeletePerm) {
    const blocked = deleteBlockedReason(task)
    items.push({
      key: 'delete',
      label: '删除',
      tone: 'danger',
      danger: true,
      dividerBefore: items.length > 0,
      disabled: busy || Boolean(blocked),
      title: blocked ?? undefined,
      onSelect: () => void deleteTask(task),
    })
  }

  return items
}

onMounted(() => {
  void load()
  if (route.query.create === '1') {
    showCreate.value = true
    const query = { ...route.query }
    delete query.create
    void router.replace({ name: 'tasks', query })
  }
})

onBeforeUnmount(() => {
  if (searchTimer !== null) window.clearTimeout(searchTimer)
  if (followUpTimer !== null) {
    window.clearTimeout(followUpTimer)
    followUpTimer = null
  }
  if (liveReloadTimer !== null) {
    window.clearTimeout(liveReloadTimer)
    liveReloadTimer = null
  }
})
</script>

<template>
  <div class="space-y-4">
    <PageHeader
      eyebrow="Tasks · 批量任务"
      title="批量任务管理"
      description="按名称或编号搜索，按状态与执行方式筛选；在这里查看进度、调整定时计划，并执行启动、终止与失败重跑。"
    >
      <template #actions>
        <button class="btn-ghost" @click="refreshList">刷新</button>
        <button v-if="canInProject('task:create')" class="btn-primary" @click="openCreate">
          <svg class="h-4 w-4" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
            <path stroke-linecap="round" d="M12 5v14M5 12h14" />
          </svg>
          新建批量任务
        </button>
      </template>
    </PageHeader>

    <div class="card flex flex-wrap items-end gap-3 px-4 py-3">
      <div class="min-w-[240px] flex-1">
        <label class="label">搜索</label>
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
            v-model="keyword"
            class="input !pl-9"
            type="search"
            placeholder="搜索任务名称 / 编号，输入即搜（分号分隔多词）"
            @input="onKeywordInput"
            @keyup.enter="applyFilters"
          />
        </div>
      </div>
      <div class="w-36">
        <label class="label">任务状态</label>
        <select v-model="statusFilter" class="input" @change="applyFilters">
          <SelectButton />
          <option v-for="item in STATUS_OPTIONS" :key="item.value" :value="item.value">
            {{ item.label }}
          </option>
        </select>
      </div>
      <div class="w-36">
        <label class="label">执行方式</label>
        <select v-model="scheduleFilter" class="input" @change="applyFilters">
          <SelectButton />
          <option v-for="item in SCHEDULE_OPTIONS" :key="item.value" :value="item.value">
            {{ item.label }}
          </option>
        </select>
      </div>
      <button class="btn-primary" @click="applyFilters">查询</button>
      <button class="btn-ghost" :disabled="!hasFilter" @click="resetFilters">重置</button>
    </div>

    <section class="card overflow-hidden">
      <header class="flex flex-wrap items-center justify-between gap-2 border-b border-slate-200 px-4 py-3">
        <div class="flex flex-wrap items-center gap-3">
          <span class="panel-title">任务列表</span>
          <span class="text-[11px] text-slate-500">
            周期计划只保留一条记录，每次触发的执行在计划详情的「历次执行」中查看
          </span>
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <span v-if="selectedIds.length" class="text-[11px] text-indigo-600">
            已选 {{ selectedIds.length }} 条
          </span>
          <button
            v-if="selectedIds.length && canInProject('task:delete')"
            class="btn-danger btn-xs"
            :disabled="batchDeleting"
            @click="batchDeleteTasks"
          >
            {{ batchDeleting ? '删除中…' : '批量删除' }}
          </button>
          <button
            v-if="selectedIds.length"
            class="btn-ghost btn-xs"
            @click="clearSelection"
          >
            清空选择
          </button>
        </div>
      </header>
      <div class="overflow-x-auto">
        <table class="table-shell min-w-[760px]">
          <thead>
            <tr>
              <th class="th w-[4%]">
                <input
                  type="checkbox"
                  class="h-4 w-4 rounded-sm border-slate-300 bg-white"
                  :checked="pageAllSelected"
                  :disabled="tasks.length === 0"
                  title="全选当前筛选结果"
                  @change="togglePageSelection"
                />
              </th>
              <th class="th w-[20%]">任务</th>
              <th class="th w-[12%]">执行方式</th>
              <th class="th w-[13%]">状态</th>
              <th class="th w-[14%]">进度</th>
              <th class="th w-[15%]">触发 / 执行时间</th>
              <th class="th w-[11%]">创建时间</th>
              <th class="th w-[11%] text-right">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="item in tasks" :key="item.id" class="cursor-pointer" @click="openDetail(item)">
              <td class="td" @click.stop>
                <input
                  type="checkbox"
                  class="h-4 w-4 rounded-sm border-slate-300 bg-white"
                  :checked="selectedIds.includes(item.id)"
                  title="选择该任务"
                  @change="toggleSelect(item)"
                />
              </td>
              <td class="td">
                <p class="truncate text-sm font-medium text-slate-800">
                  {{ item.name }}
                </p>
                <p class="mt-0.5 truncate font-mono text-[11px] text-slate-500">{{ item.code }}</p>
                <p class="mt-0.5 truncate text-[10px] text-slate-500">
                  {{ item.environment_name || '未绑定环境' }} · {{ item.total_cases }} 条用例
                </p>
              </td>
              <td class="td">
                <span
                  class="inline-flex items-center whitespace-nowrap rounded-full border px-2 py-0.5 text-[10px]"
                  :class="
                    !isPlanTask(item)
                      ? 'border-slate-200 bg-slate-50 text-slate-600'
                      : 'border-sky-200 bg-sky-50 text-sky-700'
                  "
                >
                  {{ statusLabel(isPlanTask(item) ? item.schedule_type : 'IMMEDIATE') }}
                </span>
                <p
                  v-if="isPlanTask(item)"
                  class="mt-1 truncate text-[10px] text-slate-500"
                >
                  {{ taskScheduleLabel(item) }}
                </p>
                <p v-if="(item.repeat_rounds ?? 1) > 1" class="mt-0.5 text-[10px] text-indigo-600">
                  连续 {{ item.repeat_rounds }} 轮
                </p>
              </td>
              <td class="td">
                <StatusPill
                  :status="
                    (planWaiting(item) && !planActive(item)) || isPlanStopped(item)
                      ? 'ABORTED'
                      : item.control_state === 'ABORTING' && item.status === 'RUNNING'
                        ? 'ABORTING'
                        : displayStatus(item)
                  "
                  size="sm"
                  :label="
                    (planWaiting(item) && !planActive(item)) || isPlanStopped(item)
                      ? '已停止'
                      : item.control_state === 'ABORTING' && item.status === 'RUNNING'
                        ? '终止中'
                        : null
                  "
                />
                <p v-if="item.error_message" class="mt-1 truncate text-[10px] text-rose-600">
                  {{ item.error_message }}
                </p>
              </td>
              <td class="td">
                <template v-if="hasDerivedRuns(item) && executedRunCount(item) > 0">
                  <p class="text-[11px] font-medium text-slate-700">
                    已执行 {{ executedRunCount(item) }} 次
                  </p>
                  <p
                    class="mt-0.5 text-[10px]"
                    :class="planActive(item) ? 'text-sky-700' : 'text-slate-500'"
                  >
                    {{ planActive(item) ? '计划生效中' : '详情查看历次执行' }}
                  </p>
                </template>
                <template v-else-if="planWaiting(item)">
                  <span
                    class="text-[11px]"
                    :class="planActive(item) ? 'text-sky-700' : 'text-slate-500'"
                  >
                    {{ planActive(item) ? '等待触发，尚未执行' : '计划已停止' }}
                  </span>
                </template>
                <template v-else>
                  <div class="flex items-center gap-2">
                    <div class="h-1.5 min-w-[36px] max-w-[80px] flex-1 overflow-hidden rounded-full bg-slate-100">
                      <div
                        class="h-full rounded-full bg-indigo-500"
                        :style="{ width: `${progressOf(item)}%` }"
                      />
                    </div>
                    <span class="shrink-0 text-[11px] tabular-nums text-slate-600">
                      {{ item.finished_cases }}/{{ item.total_cases }}
                    </span>
                  </div>
                  <p class="mt-1 text-[10px] text-slate-500">
                    通过率 {{ formatPercent(passRateOf(item), 1) }} · 失败
                    {{ item.fail_count }} · 异常 {{ item.error_count }}
                  </p>
                </template>
              </td>
              <td class="td text-[11px] text-slate-500">
                <template v-if="isPlanTask(item)">
                  <p>
                    下次
                    <span class="tabular-nums text-slate-700">
                      {{ planActive(item) ? formatDateTime(item.next_run_at) : '—' }}
                    </span>
                  </p>
                  <p class="mt-0.5">
                    上次
                    <span class="tabular-nums text-slate-700">
                      {{ formatDateTime(item.last_run_at) }}
                    </span>
                  </p>
                </template>
                <template v-else>
                  <p>开始 {{ formatDateTime(item.started_at) }}</p>
                  <p class="mt-0.5">结束 {{ formatDateTime(item.finished_at) }}</p>
                </template>
              </td>
              <td class="td text-xs tabular-nums text-slate-500">
                {{ formatDateTime(item.created_at) }}
              </td>
              <td class="td whitespace-nowrap text-right" @click.stop>
                <RowActions :items="taskRowActions(item)" :inline-keys="['copy']" />
              </td>
            </tr>
          </tbody>
        </table>
        <EmptyState
          v-if="tasks.length === 0 && !loading"
          compact
          :title="hasFilter ? '没有匹配的批量任务' : '还没有批量任务'"
          :description="
            hasFilter
              ? '试试更换关键词、状态或执行方式；也可以清空筛选查看全部任务。'
              : '点击右上角新建批量任务，选择用例与执行方式开始回归。'
          "
        />
        <div v-if="loading && tasks.length === 0" class="px-4 py-10 text-center text-xs text-slate-500">
          正在加载任务…
        </div>
      </div>
      <PaginationBar
        :total="total"
        :page="page"
        :page-size="pageSize"
        :page-size-options="PAGE_SIZE_OPTIONS"
        :loading="loading"
        unit="条任务"
        @update:page="goPage"
        @update:page-size="changePageSize"
      />
    </section>

    <TaskCreateModal v-model="showCreate" :copy-from="copySource" @created="onCreated" />
  </div>
</template>
