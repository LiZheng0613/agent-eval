<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { api } from '../api'
import { getToken, notifyAuthExpired, openWebSocket } from '../api/client'
import EmptyState from '../components/EmptyState.vue'
import PageHeader from '../components/PageHeader.vue'
import StatusPill from '../components/StatusPill.vue'
import CaseTraceInspector from './components/CaseTraceInspector.vue'
import type {
  BatchTask,
  ExecutionDetail,
  ExecutionPhase,
  ExecutionProgressEvent,
  TurnTrace,
} from '../types'
import { errorMessage } from '../utils/errors'
import { formatDateTime, formatMs } from '../utils/format'
import { useBreadcrumbStore } from '../stores/breadcrumb'
import type { BreadcrumbItem } from '../stores/breadcrumb'
import { useToastStore } from '../stores/toast'
import { canRefreshTelemetry, telemetryStatusLabel } from './components/case-trace/telemetry'

const route = useRoute()
const router = useRouter()
const toast = useToastStore()
const breadcrumb = useBreadcrumbStore()

const detail = ref<ExecutionDetail | null>(null)
const loadingDetail = ref(false)
const relationTask = ref<BatchTask | null>(null)
const loadError = ref('')
/** 当前执行详情长连接是否可用；断线时页面保留最后一份快照并指数退避重连。 */
const live = ref(false)
/** 服务端推送的执行阶段：等待 Agent / 模拟用户 / 裁判 / 自检。 */
const livePhase = ref<{ phase: ExecutionPhase | null; turnIndex: number | null }>({
  phase: null,
  turnIndex: null,
})

let socket: WebSocket | null = null
let reconnectTimer: number | null = null
let reconnectAttempts = 0
let refreshTimer: number | null = null
let telemetryRefreshTimer: number | null = null
let telemetryPollCount = 0
let fallbackTimer: number | null = null
let watchdogTimer: number | null = null
let lastMessageAt = 0
let detailRequestInFlight = false
let detailRefreshQueued = false
let detailLoadSeq = 0
let unmounted = false

const executionId = computed(() => {
  const raw = route.params.id ?? route.query.execution
  const value = Number(Array.isArray(raw) ? raw[0] : raw)
  return Number.isFinite(value) && value > 0 ? value : null
})

/** 执行中的记录才需要持续接收最新轮次与判分结果。 */
const ACTIVE_EXECUTION_STATUSES = new Set(['QUEUED', 'PENDING', 'RUNNING'])
const executionActive = computed(
  () => Boolean(detail.value && ACTIVE_EXECUTION_STATUSES.has(detail.value.status)),
)

/** 实时状态条文案：区分「等待 Agent / 模拟用户 / 裁判 / 自检」，避免执行中像卡住。 */
const livePhaseLabel = computed(() => {
  if (!executionActive.value) return ''
  if (!live.value) return '实时连接恢复中，页面保留最后一次快照'
  const { phase, turnIndex } = livePhase.value
  if (phase === 'SIMULATOR') return `模拟用户生成第 ${turnIndex ?? '?'} 轮提问…`
  if (phase === 'AGENT') {
    return turnIndex ? `等待被测 Agent 回复第 ${turnIndex} 轮…` : '等待被测 Agent 回复…'
  }
  if (phase === 'JUDGING') return '裁判评分中…'
  if (phase === 'SELF_CHECK') return '失败追问自检中…'
  return (detail.value?.turns.length ?? 0) > 0 ? '等待下一步…' : '执行已开始，等待首轮结果…'
})

/** 轮次上限：动态多轮取 max_turns，静态多轮取快照 turns 长度；单轮不展示。 */
const turnLimit = computed(() => {
  const current = detail.value
  if (!current) return null
  if (current.max_turns) return current.max_turns
  const snapshotTurns = current.case_snapshot?.turns
  return Array.isArray(snapshotTurns) && snapshotTurns.length > 1 ? snapshotTurns.length : null
})

/** 页头副标题：与原型一致展示执行号 / 时间 / 模型 / 耗时 / 会话。 */
/** 被测模型只可能出现在请求体里；取不到时退回裁判模型，并明确标注「裁判模型」。 */
const headerAgentModel = computed(() => {
  for (const turn of detail.value?.turns ?? []) {
    const payload = turn.request_payload
    if (!payload || typeof payload !== 'object') continue
    const body = (payload as Record<string, unknown>).body
    const source = body && typeof body === 'object' ? (body as Record<string, unknown>) : (payload as Record<string, unknown>)
    const name = source.model ?? source.model_name ?? source.modelName
    if (typeof name === 'string' && name) return name
  }
  return ''
})
const headerJudgeModel = computed(
  () => detail.value?.judges.map((judge) => judge.model_name).filter(Boolean)[0] ?? '',
)
const headerModel = computed(() => headerAgentModel.value || headerJudgeModel.value)
const headerModelLabel = computed(() => (headerAgentModel.value ? '模型' : '裁判模型'))
const headerSession = computed(() => detail.value?.turns[0]?.session_id ?? '')

// 从用例详情 / 调试工作台进入时优先展示用例路径，否则按批量任务路径展示。
const origin = computed<'task' | 'case' | 'workbench'>(() => {
  if (route.query.from === 'workbench') return 'workbench'
  if (route.query.from === 'case') return 'case'
  return 'task'
})

// 调试完成跳转可带 tab=selfcheck，让执行详情直接落在「追问自检」页签。
const initialTab = computed(() => {
  const value = route.query.tab
  return typeof value === 'string' && value ? value : null
})

function syncBreadcrumb(data: ExecutionDetail | null): void {
  if (!data) {
    breadcrumb.clear()
    return
  }
  const trail: BreadcrumbItem[] = []
  if ((origin.value === 'case' || origin.value === 'workbench') && data.case_id) {
    trail.push({ label: '用例资产', to: '/cases' })
    trail.push({ label: '用例详情', to: `/cases/${data.case_id}` })
    if (origin.value === 'workbench') {
      trail.push({ label: '调试工作台', to: `/cases/${data.case_id}/debug` })
    }
  } else if (data.task_id) {
    trail.push({ label: '批量任务', to: '/tasks' })
    trail.push({ label: '任务详情', to: `/tasks/${data.task_id}` })
  } else if (data.case_id) {
    trail.push({ label: '用例资产', to: '/cases' })
    trail.push({ label: '用例详情', to: `/cases/${data.case_id}` })
  }
  trail.push({ label: '单笔执行结果' })
  breadcrumb.set(trail)
}

async function loadDetail(id: number, options: { silent?: boolean } = {}): Promise<boolean> {
  const { silent = false } = options
  // 快速切换执行 / 事件刷新叠加时，只允许最后一次请求落地，避免旧快照覆盖新执行。
  const seq = ++detailLoadSeq
  if (!silent) {
    loadingDetail.value = true
    loadError.value = ''
  }
  try {
    const data = await api.executions.get(id)
    if (seq !== detailLoadSeq) return false
    detail.value = data
    scheduleTelemetryRefresh()
    if (!silent || !relationTask.value || relationTask.value.id !== data.task_id) {
      const nextTask = data.task_id
        ? await api.tasks.get(data.task_id).catch(() => null)
        : null
      if (seq !== detailLoadSeq) return false
      relationTask.value = nextTask
    }
    if (!silent) syncBreadcrumb(data)
    return true
  } catch (exc) {
    if (seq !== detailLoadSeq) return false
    // 自动刷新失败时保留上一次成功的数据，避免界面被清空
    if (!silent) {
      detail.value = null
      relationTask.value = null
      loadError.value = errorMessage(exc)
      syncBreadcrumb(null)
      toast.error(loadError.value)
    }
    return false
  } finally {
    if (!silent && seq === detailLoadSeq) loadingDetail.value = false
  }
}

function openTask(): void {
  if (detail.value?.task_id) {
    void router.push({ name: 'task-detail', params: { id: String(detail.value.task_id) } })
  }
}

function openCase(): void {
  if (detail.value?.case_id) {
    void router.push({ name: 'case-detail', params: { id: String(detail.value.case_id) } })
  }
}

function openWorkbench(): void {
  if (detail.value?.case_id) {
    void router.push({ name: 'case-debug', params: { id: String(detail.value.case_id) } })
  }
}

function back(): void {
  if (window.history.length > 1) router.back()
  else void router.push({ name: 'dashboard' })
}

// 顶部左上角只保留一个返回入口：按进入来源回到用例详情或所属批量任务详情。
const backLabel = computed(() => {
  if (origin.value === 'workbench') return '返回调试工作台'
  if (origin.value === 'case') return '返回用例详情'
  if (detail.value?.task_id) return '返回批量任务详情'
  if (detail.value?.case_id) return '返回用例详情'
  return '返回'
})

function goBack(): void {
  if (origin.value === 'workbench' && detail.value?.case_id) openWorkbench()
  else if (origin.value === 'case' && detail.value?.case_id) openCase()
  else if (detail.value?.task_id) openTask()
  else if (detail.value?.case_id) openCase()
  else back()
}

async function refreshDetail(): Promise<void> {
  if (!executionId.value) return
  if (await loadDetail(executionId.value)) toast.success('刷新成功')
}

const telemetryRefreshing = ref(false)
const telemetryStatus = computed(() => detail.value?.telemetry_status ?? 'NONE')
const telemetryLabel = computed(() => telemetryStatusLabel(telemetryStatus.value))
const telemetryRefreshable = computed(() =>
  canRefreshTelemetry(Boolean(detail.value), telemetryStatus.value),
)

/** 轻量自动刷新：PENDING/PARTIAL 时隔 4s 静默拉取一次，最多 5 轮。 */
function scheduleTelemetryRefresh(): void {
  if (unmounted || telemetryRefreshTimer !== null) return
  const status = String(detail.value?.telemetry_status ?? 'NONE').toUpperCase()
  if (!['PENDING', 'PARTIAL'].includes(status)) {
    telemetryPollCount = 0
    return
  }
  if (telemetryPollCount >= 5) return
  telemetryPollCount += 1
  telemetryRefreshTimer = window.setTimeout(() => {
    telemetryRefreshTimer = null
    void refreshDetailSilently()
  }, 4000)
}

async function refreshTelemetry(): Promise<void> {
  if (!executionId.value || telemetryRefreshing.value) return
  telemetryRefreshing.value = true
  try {
    const result = await api.executions.refreshTelemetry(executionId.value)
    toast.success(result.message)
    telemetryPollCount = 0
    await loadDetail(executionId.value, { silent: true })
    scheduleTelemetryRefresh()
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    telemetryRefreshing.value = false
  }
}

/** 人工标记保存后后端会返回整份执行详情，直接替换当前快照即可。 */
function onDetailUpdated(next: ExecutionDetail): void {
  if (detail.value?.id && detail.value.id !== next.id) return
  // 标记写入后让在途的静默刷新失效，避免旧快照把刚保存的标记覆盖掉。
  detailLoadSeq += 1
  detail.value = next
}

async function refreshDetailSilently(): Promise<void> {
  if (!executionId.value) return
  // 事件可能成串到达（轮次落库 + 终态），同一时间只允许一个详情请求，
  // 后到的刷新合并到当前请求结束后再跑一次。
  if (detailRequestInFlight) {
    detailRefreshQueued = true
    return
  }
  detailRequestInFlight = true
  try {
    await loadDetail(executionId.value, { silent: true })
  } finally {
    detailRequestInFlight = false
    if (detailRefreshQueued) {
      detailRefreshQueued = false
      scheduleRefresh()
    }
  }
}

function scheduleRefresh(): void {
  if (unmounted || refreshTimer !== null) return
  refreshTimer = window.setTimeout(() => {
    refreshTimer = null
    void refreshDetailSilently()
  }, 250)
}

function mergeTurn(turn: TurnTrace, turnsUsed?: number | null): void {
  const current = detail.value
  if (!current) return
  const turns = current.turns.filter((item) => item.turn_index !== turn.turn_index)
  turns.push(turn)
  turns.sort((left, right) => left.turn_index - right.turn_index)
  const raw = (current.raw_request_response ?? []).filter(
    (item) => Number(item.turn) !== turn.turn_index,
  )
  raw.push({
    turn: turn.turn_index,
    request: turn.request_payload,
    response: turn.response_raw,
  })
  raw.sort((left, right) => Number(left.turn) - Number(right.turn))
  detail.value = {
    ...current,
    turns,
    turns_used: Math.max(current.turns_used ?? 0, turnsUsed ?? 0, turn.turn_index),
    raw_request_response: raw,
  }
}

function applyExecutionEvent(event: ExecutionProgressEvent): void {
  if (!event || event.type === 'ping') return
  if (event.execution_id !== executionId.value) return

  if (event.type === 'annotation') {
    // 同一条执行被其他人标记 / 清除标记：拉一次最新详情
    scheduleRefresh()
    return
  }

  if (event.type === 'snapshot') {
    if (!detail.value) {
      scheduleRefresh()
      return
    }
    const snapshotTurns = event.turn_count ?? 0
    const statusChanged = Boolean(event.status && event.status !== detail.value.status)
    // 先合并状态：若建连时执行已经结束，立即停止重连，最终数据交给静默对账。
    if (statusChanged && event.status) {
      detail.value = { ...detail.value, status: event.status }
    }
    // 只有断线期间漏了轮次或状态变化时才补拉整份详情。
    if (statusChanged || snapshotTurns > detail.value.turns.length) scheduleRefresh()
    return
  }

  if (event.type === 'phase') {
    livePhase.value = {
      phase: event.phase ?? null,
      turnIndex: event.turn_index ?? null,
    }
    return
  }

  if (event.type === 'turn') {
    if (event.turn && detail.value) {
      mergeTurn(event.turn, event.turns_used)
      livePhase.value = { phase: null, turnIndex: null }
    } else {
      // 兼容旧后端 / 首帧竞态：没有轮次载荷时退回一次对账。
      scheduleRefresh()
    }
    return
  }

  if (event.type === 'status') {
    if (detail.value) {
      detail.value = {
        ...detail.value,
        status: event.status ?? detail.value.status,
        ...(event.pass_flag !== undefined && event.pass_flag !== null
          ? { pass_flag: event.pass_flag }
          : {}),
        ...(event.total_score !== undefined && event.total_score !== null
          ? { total_score: event.total_score }
          : {}),
        ...(event.turns_used !== undefined && event.turns_used !== null
          ? { turns_used: event.turns_used }
          : {}),
        ...(event.termination_status !== undefined
          ? { termination_status: event.termination_status }
          : {}),
        ...(event.error_message !== undefined ? { error_message: event.error_message } : {}),
      }
    }
    livePhase.value = { phase: null, turnIndex: null }
    // 终态只做一次最终对账，补齐裁判 / 自检 / 契约等大字段。
    scheduleRefresh()
  }
}

function clearFallback(): void {
  if (fallbackTimer !== null) {
    window.clearTimeout(fallbackTimer)
    fallbackTimer = null
  }
}

function clearWatchdog(): void {
  if (watchdogTimer !== null) {
    window.clearInterval(watchdogTimer)
    watchdogTimer = null
  }
}

function startWatchdog(): void {
  clearWatchdog()
  lastMessageAt = Date.now()
  // 服务端每 20 秒发一次 ping；45 秒没有任何帧视为半开连接，主动重连。
  watchdogTimer = window.setInterval(() => {
    if (unmounted || !socket || !executionActive.value) return
    if (Date.now() - lastMessageAt < 45_000) return
    disconnectSocket()
    scheduleReconnect()
    scheduleFallback()
  }, 15_000)
}

function scheduleFallback(): void {
  if (fallbackTimer !== null || unmounted || live.value || !executionActive.value) return
  // 只在长连接不可用时降级：15 秒一次，避免把轮询重新变成常态。
  fallbackTimer = window.setTimeout(() => {
    fallbackTimer = null
    if (unmounted || live.value || !executionActive.value) return
    // 后台标签页不做降级刷新，回到前台时由 visibilitychange 立即补一次。
    if (document.visibilityState === 'visible') void refreshDetailSilently()
    scheduleFallback()
  }, 15_000)
}

function onVisibilityChange(): void {
  if (document.visibilityState !== 'visible') return
  if (executionActive.value && !live.value) void refreshDetailSilently()
}

function connectSocket(id: number): void {
  const wsToken = getToken()
  if (socket || unmounted || !wsToken) return
  // P2-11：先申请一次性票据再握手，JWT 不再出现在 URL 中
  void openWebSocket(`/ws/executions/${id}`)
    .then((ws) => {
      if (unmounted) {
        ws.close()
        return
      }
      socket = ws
      ws.onopen = () => {
        if (socket !== ws) return
        live.value = true
        reconnectAttempts = 0
        livePhase.value = { phase: null, turnIndex: null }
        clearFallback()
        startWatchdog()
        // 服务端会立即发送 snapshot；按快照差异决定是否补拉，正常情况省一次全量请求。
      }
      ws.onmessage = (message) => {
        if (socket !== ws) return
        lastMessageAt = Date.now()
        try {
          const event = JSON.parse(String(message.data)) as ExecutionProgressEvent
          applyExecutionEvent(event)
        } catch {
          // 忽略非 JSON 帧
        }
      }
      ws.onerror = () => {
        if (socket !== ws) return
        try {
          ws.close()
        } catch {
          // ignore
        }
      }
      ws.onclose = (event) => {
        if (socket !== ws) return
        clearWatchdog()
        socket = null
        live.value = false
        // 鉴权失败 / 无权限 / 执行不存在时重连也不会成功，交给页面手动刷新或重新登录。
        if (event.code === 4401) {
          const latest = getToken()
          if (latest && latest !== wsToken) {
            reconnectAttempts = 0
            connectSocket(id)
            return
          }
          notifyAuthExpired(wsToken)
          clearFallback()
          return
        }
        if (event.code === 4403 || event.code === 4404) {
          clearFallback()
          return
        }
        scheduleReconnect()
        scheduleFallback()
      }
    })
    .catch(() => {
      live.value = false
      scheduleReconnect()
      scheduleFallback()
    })
}

function scheduleReconnect(): void {
  if (unmounted || reconnectTimer !== null || !getToken()) return
  if (!executionActive.value) return
  // 与任务详情同口径的指数退避，避免后端重启期间固定频率重连。
  const delay = Math.min(1_000 * 2 ** reconnectAttempts, 30_000)
  reconnectAttempts += 1
  reconnectTimer = window.setTimeout(() => {
    reconnectTimer = null
    if (executionId.value && executionActive.value) connectSocket(executionId.value)
  }, delay)
}

function disconnectSocket(): void {
  clearFallback()
  clearWatchdog()
  if (reconnectTimer !== null) {
    window.clearTimeout(reconnectTimer)
    reconnectTimer = null
  }
  reconnectAttempts = 0
  if (socket) {
    socket.onopen = null
    socket.onmessage = null
    socket.onclose = null
    socket.onerror = null
    socket.close()
    socket = null
  }
  live.value = false
}

watch(
  executionId,
  async (id) => {
    disconnectSocket()
    livePhase.value = { phase: null, turnIndex: null }
    // 切换执行时让仍然在途的旧请求失效，避免迟到的快照覆盖新页面。
    detailLoadSeq += 1
    // P2-10：切换 execution 必须重置遥测轮询计数与定时器，避免旧执行的剩余额度污染新执行。
    telemetryPollCount = 0
    if (telemetryRefreshTimer !== null) {
      window.clearTimeout(telemetryRefreshTimer)
      telemetryRefreshTimer = null
    }
    if (id === null) {
      detail.value = null
      relationTask.value = null
      loadError.value = ''
      syncBreadcrumb(null)
      return
    }
    if (detail.value?.id !== id) await loadDetail(id)
    // 等待期间用户可能已切到别的执行，避免给旧执行建立长连接。
    if (executionId.value !== id) return
    // 已完成的历史执行不建立长连接；执行中的记录接入实时推送。
    if (executionActive.value) connectSocket(id)
  },
  { immediate: true },
)

// 进入终态后立即断开：页面不再产生任何无效请求。
watch(executionActive, (active) => {
  if (!active) {
    disconnectSocket()
  } else if (executionId.value) {
    connectSocket(executionId.value)
  }
})

onMounted(() => {
  document.addEventListener('visibilitychange', onVisibilityChange)
})

onBeforeUnmount(() => {
  unmounted = true
  document.removeEventListener('visibilitychange', onVisibilityChange)
  // 让在途请求的响应失效，避免组件卸载后再写回状态。
  detailLoadSeq += 1
  disconnectSocket()
  if (refreshTimer !== null) {
    window.clearTimeout(refreshTimer)
    refreshTimer = null
  }
  if (telemetryRefreshTimer !== null) {
    window.clearTimeout(telemetryRefreshTimer)
    telemetryRefreshTimer = null
  }
  breadcrumb.clear()
})
</script>

<template>
  <div class="space-y-4">
    <template v-if="executionId">
      <button
        class="inline-flex items-center gap-1 text-xs text-slate-500 transition hover:text-ink"
        @click="goBack"
      >
        <svg class="h-3.5 w-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
          <path stroke-linecap="round" stroke-linejoin="round" d="m15 18-6-6 6-6" />
        </svg>
        {{ backLabel }}
      </button>

      <PageHeader eyebrow="Case execution · 单笔执行结果">
        <template #title>
          <h1 class="mt-2 flex flex-wrap items-center gap-2 text-[26px] font-semibold leading-tight tracking-[-0.02em] text-ink">
            {{ detail?.case_name || `执行 #${detail?.id ?? executionId}` }}
            <button
              v-if="detail?.case_id"
              type="button"
              class="font-mono text-sm font-medium text-slate-600 underline decoration-dotted underline-offset-2 transition hover:text-indigo-600"
              title="查看用例详情"
              @click="openCase"
            >
              {{ detail.case_code || `用例 #${detail.case_id}` }}
            </button>
            <StatusPill v-if="detail" :status="detail.status" size="sm" />
            <span
              v-if="detail?.source === 'SANDBOX'"
              class="rounded-full border border-indigo-200 bg-indigo-50 px-2 py-0.5 text-[10px] font-medium text-indigo-700"
            >
              草稿试跑
            </span>
          </h1>
        </template>
        <template #sub>
          <p class="mt-2 flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-slate-600">
            <span>执行 #{{ detail?.id ?? executionId }}</span>
            <template v-if="detail?.started_at">
              <span class="text-slate-300">·</span>
              <span>{{ formatDateTime(detail.started_at) }}</span>
            </template>
            <template v-if="headerModel">
              <span class="text-slate-300">·</span>
              <span>{{ headerModelLabel }} <span class="font-mono text-slate-700">{{ headerModel }}</span></span>
            </template>
            <template v-if="detail?.latency_ms !== null && detail?.latency_ms !== undefined">
              <span class="text-slate-300">·</span>
              <span>总耗时 {{ formatMs(detail.latency_ms) }}</span>
            </template>
            <template v-if="headerSession">
              <span class="text-slate-300">·</span>
              <span>会话 <span class="font-mono text-slate-700">{{ headerSession }}</span></span>
            </template>
          </p>
          <p class="mt-1.5 flex flex-wrap items-center gap-2 text-xs text-slate-600">
            <span v-if="detail?.environment_name">
              实际执行环境
              <span class="rounded-md border border-indigo-100 bg-indigo-50 px-1.5 py-0.5 text-[10px] text-indigo-700">
                {{ detail.environment_name }}
              </span>
            </span>
            <span v-if="relationTask">
              所属批量任务
              <button class="font-mono text-indigo-600 underline decoration-dotted" @click="openTask">
                {{ relationTask.code }}
              </button>
              {{ relationTask.name ? `· ${relationTask.name}` : '' }}
            </span>
            <span v-else-if="detail">
              {{ detail.source === 'SANDBOX' ? '草稿试跑记录（不进入趋势统计）' : '单笔调试 / 重跑记录' }}
            </span>
          </p>
        </template>
        <template #actions>
          <span
            v-if="detail && telemetryStatus !== 'NONE'"
            class="rounded-full border px-2 py-0.5 text-[10px] font-medium"
            :class="{
              'border-amber-200 bg-amber-50 text-amber-700': telemetryStatus === 'PENDING' || telemetryStatus === 'PARTIAL',
              'border-emerald-200 bg-emerald-50 text-emerald-700': telemetryStatus === 'ENRICHED',
              'border-rose-200 bg-rose-50 text-rose-700': telemetryStatus === 'FAILED',
            }"
          >
            {{ telemetryLabel }}
          </span>
          <button
            v-if="telemetryRefreshable"
            class="btn-ghost"
            :disabled="telemetryRefreshing"
            @click="refreshTelemetry"
          >
            {{ telemetryRefreshing ? '重拉中…' : '重拉调用链' }}
          </button>
          <button class="btn-ghost" @click="refreshDetail">刷新</button>
        </template>
      </PageHeader>

      <div
        v-if="detail?.trace_expired"
        class="rounded-xl border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-700"
      >
        原始调用链已按本团队留存策略归档清理，当前展示核心执行摘要与用例快照。
      </div>

      <div
        v-if="executionActive && detail"
        class="card flex flex-wrap items-center gap-x-3 gap-y-1.5 px-4 py-3 text-xs text-slate-600"
      >
        <span class="relative flex h-2 w-2" aria-hidden="true">
          <span
            class="absolute inline-flex h-full w-full animate-ping rounded-full opacity-70"
            :class="live ? 'bg-emerald-400' : 'bg-amber-400'"
          />
          <span
            class="relative inline-flex h-2 w-2 rounded-full"
            :class="live ? 'bg-emerald-500' : 'bg-amber-500'"
          />
        </span>
        <span class="font-medium text-slate-800">{{ livePhaseLabel }}</span>
        <span v-if="detail.turns.length" class="text-slate-500">
          已完成 {{ detail.turns.length }} 轮
        </span>
        <span v-if="turnLimit" class="text-slate-400">/ 上限 {{ turnLimit }} 轮</span>
        <span
          class="ml-auto text-[11px]"
          :class="live ? 'text-emerald-600' : 'text-amber-600'"
        >
          {{ live ? 'WebSocket 实时同步' : '连接恢复中 · 将降级刷新' }}
        </span>
      </div>

      <div v-if="loadError && !detail" class="card">
        <EmptyState title="执行记录不存在或已删除" :description="loadError">
          <button class="btn-primary btn-xs mt-2" @click="router.push({ name: 'dashboard' })">
            返回测试大盘
          </button>
        </EmptyState>
      </div>

      <CaseTraceInspector
        v-else
        :detail="detail"
        :loading="loadingDetail"
        :running="executionActive"
        :initial-tab="initialTab"
        @updated="onDetailUpdated"
      />
    </template>

    <div v-else class="card">
      <EmptyState
        title="请选择一条执行记录"
        description="执行记录入口在批量任务详情与用例详情；在任务详情的用例结果或用例详情的执行记录中点击即可查看单笔结果。"
      >
        <div class="mt-3 flex flex-wrap items-center justify-center gap-2">
          <button class="btn-primary btn-xs" @click="router.push({ name: 'tasks' })">前往批量任务</button>
          <button class="btn-ghost btn-xs" @click="router.push({ name: 'cases' })">前往用例资产</button>
        </div>
      </EmptyState>
    </div>
  </div>
</template>
