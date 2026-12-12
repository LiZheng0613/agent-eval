<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { api } from '../../api'
import type {
  BatchFailureAnalytics,
  BatchFailureCluster,
  BatchFailureOwner,
  BatchFailureTaskItem,
} from '../../types'
import { usePermissions } from '../../composables/usePermissions'
import { useToastStore } from '../../stores/toast'
import { errorMessage } from '../../utils/errors'
import { formatDateTime } from '../../utils/format'
import { FAILURE_ISSUES, failureIssueMeta } from '../../utils/failureCategories'
import FailureTrendChart from './FailureTrendChart.vue'

const props = defineProps<{ refreshToken?: number }>()

const router = useRouter()
const toast = useToastStore()
const { canInProject } = usePermissions()

const canTask = computed(() => canInProject('task:read'))
const canTriage = computed(
  () => canInProject('task:triage') || canInProject('execution:annotate'),
)

const RANGE_OPTIONS = [
  ['24h', '近 24h'],
  ['7d', '近 7 天'],
  ['30d', '近 30 天'],
] as const

const range = ref<'24h' | '7d' | '30d'>('24h')
const metric = ref<'count' | 'rate'>('count')
const visibleIssues = ref<Set<string>>(new Set(FAILURE_ISSUES.map((item) => item.key)))
const keyword = ref('')
const environmentId = ref<number | null>(null)
const onlyOpen = ref(false)
const ownerFilter = ref<string | null>(null)
const taskFilter = ref<'all' | 'failed'>('all')
const analytics = ref<BatchFailureAnalytics | null>(null)
const loading = ref(false)
const error = ref(false)
const drawerCluster = ref<BatchFailureCluster | null>(null)
const knownEnvs = ref<Array<{ id: number; name: string }>>([])
const drawerRef = ref<HTMLElement | null>(null)
const drawerCloseRef = ref<HTMLButtonElement | null>(null)
let lastFocused: HTMLElement | null = null
let requestSeq = 0
let keywordTimer: number | null = null
let refreshTimer: number | null = null

const num = (value: number | null | undefined) => Number(value || 0).toLocaleString('zh-CN')
const pct = (value: number | null | undefined, digits = 1) => `${Number(value || 0).toFixed(digits)}%`

const visibleMetas = computed(() =>
  FAILURE_ISSUES.filter((item) => visibleIssues.value.has(item.key)),
)

const composition = computed(() => {
  const rows = analytics.value?.composition ?? []
  return rows
    .filter((item) => visibleIssues.value.has(item.issue_type))
    .map((item) => ({ ...item, meta: failureIssueMeta(item.issue_type) }))
    .sort((a, b) => b.count - a.count)
})

const compositionTotal = computed(() =>
  composition.value.reduce((sum, item) => sum + item.count, 0),
)

const donutStyle = computed(() => {
  if (!compositionTotal.value) {
    return { background: '#e5e7eb' }
  }
  let cursor = 0
  const stops = composition.value.map((item) => {
    const start = cursor
    cursor += (item.count / compositionTotal.value) * 100
    return `${item.meta.color} ${start.toFixed(2)}% ${cursor.toFixed(2)}%`
  })
  return { background: `conic-gradient(${stops.join(', ')})` }
})

const filteredClusters = computed(() => {
  const rows = analytics.value?.clusters ?? []
  return rows
    .filter((item) => (onlyOpen.value ? item.open > 0 : true))
    .filter((item) => (ownerFilter.value ? item.owners.includes(ownerFilter.value) : true))
})

const filteredTasks = computed(() => {
  const rows = analytics.value?.tasks ?? []
  return rows
    .filter((item) => (taskFilter.value === 'failed' ? item.status === 'FAILED' : true))
    .filter((item) => (ownerFilter.value ? item.owner === ownerFilter.value : true))
})

const owners = computed<BatchFailureOwner[]>(() => analytics.value?.owners ?? [])
const displayedOwners = computed(() => owners.value.slice(0, 5))

interface KpiCard {
  label: string
  value: string
  delta: number
  sub: string
  tone: string
  color: string
  deltaSuffix?: '%' | 'pp' | '个'
  action?: string
}

const kpis = computed<KpiCard[]>(() => {
  const data = analytics.value
  if (!data) return []
  const summary = data.summary
  return [
    {
      label: '失败执行',
      value: num(summary.failures),
      delta: summary.deltas.failures,
      sub: '较上期',
      tone: 'text-rose-600',
      color: failureIssueMeta('SYSTEM').color,
    },
    {
      label: '影响用例',
      value: num(summary.cases),
      delta: summary.deltas.cases,
      sub: `覆盖 ${num(summary.tasks)} 个失败任务`,
      tone: 'text-brand',
      color: failureIssueMeta('CASE').color,
    },
    {
      label: '失败任务',
      value: num(summary.tasks),
      delta: summary.deltas.tasks,
      deltaSuffix: '个',
      sub: '跨批量任务',
      tone: 'text-amber-600',
      color: failureIssueMeta('ENVIRONMENT').color,
    },
    {
      label: '整体失败率',
      value: pct(summary.failure_rate),
      delta: summary.deltas.failure_rate,
      deltaSuffix: 'pp',
      sub: summary.mttr_hours ? `平均修复 ${summary.mttr_hours.toFixed(1)}h` : '目标 ≤ 8%',
      tone: 'text-rose-600',
      color: failureIssueMeta('DATA').color,
    },
    {
      label: '待处理',
      value: num(summary.pending),
      delta: summary.deltas.pending,
      deltaSuffix: '个',
      sub: `未分派 ${num(summary.unassigned)}`,
      tone: 'text-amber-600',
      color: failureIssueMeta('PROMPT').color,
      action: 'openOnly',
    },
    {
      label: '复发用例',
      value: num(summary.recurring),
      delta: summary.deltas.recurring,
      deltaSuffix: '个',
      sub: `占影响用例 ${pct(summary.cases ? (summary.recurring / summary.cases) * 100 : 0)}`,
      tone: 'text-rose-600',
      color: failureIssueMeta('UNKNOWN').color,
    },
  ]
})

const taskTotal = computed(() => filteredTasks.value.length)
const clusterCoverage = computed(() => {
  const total = compositionTotal.value || 1
  return Math.round(
    (filteredClusters.value.reduce((sum, item) => sum + item.failures, 0) / total) * 100,
  )
})

function deltaClass(value: number, suffix = '%'): string {
  if (!value) return 'text-slate-500 bg-slate-100'
  if (suffix === 'pp') {
    return value > 0 ? 'text-rose-600 bg-rose-50' : 'text-emerald-600 bg-emerald-50'
  }
  return value > 0 ? 'text-rose-600 bg-rose-50' : 'text-emerald-600 bg-emerald-50'
}

function deltaText(value: number, suffix = '%'): string {
  if (!value) return '持平'
  const digits = suffix === '个' ? 0 : 1
  return `${value > 0 ? '+' : ''}${value.toFixed(digits)}${suffix}`
}

async function load(): Promise<void> {
  const seq = ++requestSeq
  loading.value = true
  error.value = false
  try {
    const result = await api.stats.batchFailures({
      range: range.value,
      environment_id: environmentId.value ?? undefined,
      issue_type:
        visibleIssues.value.size === FAILURE_ISSUES.length
          ? undefined
          : [...visibleIssues.value].join(','),
      keyword: keyword.value.trim() || undefined,
    })
    if (seq !== requestSeq) return
    analytics.value = result
    const envs = new Map(knownEnvs.value.map((item) => [item.id, item]))
    for (const task of result.tasks) {
      if (task.environment_id && task.environment_name) {
        envs.set(task.environment_id, { id: task.environment_id, name: task.environment_name })
      }
    }
    knownEnvs.value = [...envs.values()]
  } catch (exc) {
    if (seq !== requestSeq) return
    error.value = true
    toast.error(errorMessage(exc, '失败聚合加载失败'))
  } finally {
    if (seq === requestSeq) loading.value = false
  }
}

function scheduleLoad(): void {
  if (keywordTimer) window.clearTimeout(keywordTimer)
  keywordTimer = window.setTimeout(() => {
    keywordTimer = null
    void load()
  }, 280)
}

function onRange(next: '24h' | '7d' | '30d'): void {
  if (range.value === next) return
  range.value = next
  ownerFilter.value = null
  void load()
}

function toggleIssue(key: string): void {
  const all = visibleIssues.value.size === FAILURE_ISSUES.length
  if (all) {
    visibleIssues.value = new Set([key])
  } else if (visibleIssues.value.size === 1 && visibleIssues.value.has(key)) {
    visibleIssues.value = new Set(FAILURE_ISSUES.map((item) => item.key))
  } else {
    const next = new Set(visibleIssues.value)
    if (next.has(key)) next.delete(key)
    else next.add(key)
    visibleIssues.value = next.size
      ? next
      : new Set(FAILURE_ISSUES.map((item) => item.key))
  }
  ownerFilter.value = null
  void load()
}

function resetFilters(): void {
  visibleIssues.value = new Set(FAILURE_ISSUES.map((item) => item.key))
  keyword.value = ''
  environmentId.value = null
  onlyOpen.value = false
  ownerFilter.value = null
  taskFilter.value = 'all'
  void load()
}

function openTask(task: BatchFailureTaskItem, triage = false): void {
  if (!canTask.value) return
  if (triage && !canTriage.value) {
    toast.info('没有处理权限，仅可查看任务详情')
    triage = false
  }
  void router.push({
    name: 'task-detail',
    params: { id: String(task.id) },
    query: triage ? { tab: 'processing' } : undefined,
  })
}

function openDrawer(cluster: BatchFailureCluster): void {
  lastFocused = document.activeElement instanceof HTMLElement ? document.activeElement : null
  drawerCluster.value = cluster
  window.setTimeout(() => drawerCloseRef.value?.focus(), 0)
}

function closeDrawer(): void {
  drawerCluster.value = null
  window.setTimeout(() => lastFocused?.focus(), 0)
}

function trapFocus(event: KeyboardEvent): void {
  if (!drawerCluster.value || event.key !== 'Tab' || !drawerRef.value) return
  const nodes = Array.from(
    drawerRef.value.querySelectorAll<HTMLElement>(
      'button:not([disabled]), a[href], input, select, textarea, [tabindex]:not([tabindex="-1"])',
    ),
  ).filter((element) => element.offsetParent !== null)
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

function onKeydown(event: KeyboardEvent): void {
  if (event.key === 'Escape' && drawerCluster.value) closeDrawer()
  trapFocus(event)
}

async function copySignature(): Promise<void> {
  const text = drawerCluster.value?.signature || ''
  try {
    await navigator.clipboard.writeText(text)
    toast.success('失败签名已复制')
  } catch {
    toast.info(`失败签名：${text}`)
  }
}

function goTriage(cluster: BatchFailureCluster | null): void {
  if (!cluster) return
  if (!canTriage.value) {
    toast.info('没有处理权限，仅可查看任务详情')
    return
  }
  const sample = cluster.samples.find((item) => item.task_id)
  if (!sample?.task_id) {
    toast.info('该聚类暂无可跳转的任务')
    return
  }
  void router.push({
    name: 'task-detail',
    params: { id: String(sample.task_id) },
    query: {
      tab: 'processing',
      issue_type: cluster.issue_type,
      ...(cluster.tag ? { tag: cluster.tag } : {}),
      ...(cluster.error_code ? { keyword: cluster.error_code } : {}),
    },
  })
}

function exportCsv(): void {
  const rows = [
    ['聚类', '问题归属', '标签', '错误码', '失败执行', '影响用例', '涉及任务', '未闭环', '负责人'],
    ...filteredClusters.value.map((item) => [
      item.title,
      failureIssueMeta(item.issue_type).label,
      item.tag || '',
      item.error_code || '',
      String(item.failures),
      String(item.cases),
      String(item.tasks),
      String(item.open),
      item.owners.join(' / '),
    ]),
  ]
  const csv = rows
    .map((row) => row.map((cell) => `"${String(cell).replaceAll('"', '""')}"`).join(','))
    .join('\n')
  const blob = new Blob([`\ufeff${csv}`], { type: 'text/csv;charset=utf-8' })
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.href = url
  link.download = `批量任务失败聚合-${range.value}-${new Date().toISOString().slice(0, 10)}.csv`
  link.click()
  URL.revokeObjectURL(url)
  toast.success('失败聚类已导出')
}

watch(keyword, scheduleLoad)
watch(environmentId, () => {
  ownerFilter.value = null
  void load()
})
watch(
  () => props.refreshToken,
  () => void load(),
)

onMounted(() => {
  void load()
  document.addEventListener('keydown', onKeydown)
  refreshTimer = window.setInterval(() => {
    if (document.visibilityState === 'visible') void load()
  }, 30_000)
})

onBeforeUnmount(() => {
  document.removeEventListener('keydown', onKeydown)
  if (keywordTimer) window.clearTimeout(keywordTimer)
  if (refreshTimer) window.clearInterval(refreshTimer)
  requestSeq += 1
})
</script>

<template>
  <div class="space-y-3">
    <section class="rounded-tile border border-line bg-white px-4 py-3 shadow-tile">
      <div class="flex flex-wrap items-center gap-2">
        <div class="inline-flex rounded-lg border border-slate-200 bg-slate-50 p-0.5 text-[11px]" role="group" aria-label="失败聚合时间范围">
          <button
            v-for="item in RANGE_OPTIONS"
            :key="item[0]"
            class="rounded-md px-2.5 py-1"
            :class="range === item[0] ? 'bg-white font-semibold text-brand shadow-sm' : 'text-slate-500 hover:text-slate-700'"
            :aria-pressed="range === item[0]"
            @click="onRange(item[0])"
          >
            {{ item[1] }}
          </button>
        </div>
        <select v-model="environmentId" class="input w-[150px]" aria-label="按环境筛选">
          <option :value="null">全部环境</option>
          <option v-for="env in knownEnvs" :key="env.id" :value="env.id">{{ env.name }}</option>
        </select>
        <select v-model="taskFilter" class="input w-[120px]" aria-label="按任务状态筛选">
          <option value="all">全部任务</option>
          <option value="failed">仅失败任务</option>
        </select>
        <input v-model="keyword" class="input max-w-[240px]" placeholder="搜索失败特征 / 用例 / 任务" aria-label="搜索失败特征、用例或任务" />
        <button
          class="btn-ghost px-3 py-2 text-sm"
          :class="{ 'border-amber-200 bg-amber-50 text-amber-700': onlyOpen }"
          :aria-pressed="onlyOpen"
          @click="onlyOpen = !onlyOpen"
        >
          只看未闭环
        </button>
        <button class="btn-ghost px-3 py-2 text-sm" @click="resetFilters">重置</button>
        <span class="flex-1" />
        <span class="text-[10px] text-slate-500">
          {{ analytics ? `数据截止 ${formatDateTime(analytics.generated_at)}` : '加载中…' }}
        </span>
        <button class="btn-ghost btn-xs" @click="exportCsv">导出</button>
        <button class="btn-primary btn-xs" :disabled="loading" @click="load">{{ loading ? '刷新中…' : '刷新' }}</button>
      </div>
      <div class="mt-2 flex flex-wrap items-center gap-1.5" aria-label="问题归属筛选">
        <button
          v-for="item in FAILURE_ISSUES"
          :key="item.key"
          class="inline-flex items-center gap-1.5 rounded-md border px-2 py-1 text-[10px] transition"
          :class="
            visibleIssues.has(item.key)
              ? `${item.badge} font-semibold`
              : 'border-line bg-white text-slate-500'
          "
          :aria-pressed="visibleIssues.has(item.key)"
          @click="toggleIssue(item.key)"
        >
          <span class="h-1.5 w-1.5 rounded-full" :style="{ background: item.color }" />
          {{ item.label }}
          <b class="tabular-nums">{{ num(analytics?.composition.find((row) => row.issue_type === item.key)?.count ?? 0) }}</b>
        </button>
      </div>
    </section>

    <div v-if="loading && !analytics" class="card px-6 py-16 text-center text-sm text-slate-500" role="status" aria-live="polite">
      正在聚合跨任务失败数据…
    </div>
    <div v-else-if="error && !analytics" class="card px-6 py-16 text-center">
      <p class="text-sm font-semibold text-slate-700">失败聚合加载失败</p>
      <p class="mt-1 text-xs text-slate-500">其他大盘板块不受影响，可稍后刷新重试。</p>
      <button class="btn-primary btn-xs mt-3" @click="load">重新加载</button>
    </div>

    <template v-else-if="analytics">
      <div class="grid grid-cols-2 gap-3 md:grid-cols-3 2xl:grid-cols-6">
        <article
          v-for="card in kpis"
          :key="card.label"
          class="rounded-2xl border border-line bg-white px-4 py-3 shadow-tile"
          :class="card.action ? 'cursor-pointer' : ''"
          :tabindex="card.action ? 0 : undefined"
          :role="card.action ? 'button' : undefined"
          :aria-pressed="card.action === 'openOnly' ? onlyOpen : undefined"
          @click="card.action === 'openOnly' && (onlyOpen = !onlyOpen)"
          @keydown.enter="card.action === 'openOnly' && (onlyOpen = !onlyOpen)"
          @keydown.space.prevent="card.action === 'openOnly' && (onlyOpen = !onlyOpen)"
        >
          <div class="flex items-center gap-1.5 text-[9.5px] uppercase tracking-[0.07em] text-ink-muted">
            <span class="h-1.5 w-1.5 rounded-sm" :style="{ background: card.color }" />
            {{ card.label }}
          </div>
          <div class="mt-1.5 flex items-end justify-between gap-2">
            <span class="text-[26px] font-semibold leading-none tracking-[-0.03em] tabular-nums" :class="card.tone">{{ card.value }}</span>
            <span class="shrink-0 rounded-full px-1.5 py-px text-[9px] font-semibold tabular-nums" :class="deltaClass(card.delta, card.deltaSuffix)">
              {{ deltaText(card.delta, card.deltaSuffix) }}
            </span>
          </div>
          <p class="mt-1 truncate text-[10px] text-slate-500">{{ card.sub }}</p>
        </article>
      </div>

      <div class="grid gap-3 xl:grid-cols-[minmax(0,1.95fr)_minmax(320px,1fr)]">
        <section class="flex min-h-[280px] flex-col rounded-tile border border-line bg-white shadow-tile">
          <header class="flex items-start justify-between gap-3 border-b border-line-soft px-4 py-3">
            <div>
              <h2 class="panel-title">失败趋势</h2>
              <p class="mt-0.5 text-[10px] text-slate-500">按问题归属堆叠 · {{ range === '24h' ? '每 2 小时' : '每日' }}</p>
            </div>
            <div class="inline-flex rounded-lg border border-slate-200 bg-slate-50 p-0.5 text-[10px]" role="group" aria-label="趋势指标">
              <button class="rounded-md px-2 py-1" :class="metric === 'count' ? 'bg-white font-semibold text-brand shadow-sm' : 'text-slate-500'" :aria-pressed="metric === 'count'" @click="metric = 'count'">失败次数</button>
              <button class="rounded-md px-2 py-1" :class="metric === 'rate' ? 'bg-white font-semibold text-brand shadow-sm' : 'text-slate-500'" :aria-pressed="metric === 'rate'" @click="metric = 'rate'">失败率</button>
            </div>
          </header>
          <div class="flex flex-wrap gap-x-3 gap-y-1 px-4 pt-2">
            <button v-for="item in visibleMetas" :key="item.key" class="inline-flex items-center gap-1 text-[9.5px] text-slate-500" @click="toggleIssue(item.key)">
              <span class="h-1.5 w-1.5 rounded-sm" :style="{ background: item.color }" />
              {{ item.label }}
            </button>
          </div>
          <div class="min-h-[190px] flex-1 px-2 pb-2 pt-1">
            <FailureTrendChart :points="analytics.trend" :visible-issues="[...visibleIssues]" :metric="metric" />
          </div>
        </section>

        <section class="flex min-h-[280px] flex-col rounded-tile border border-line bg-white shadow-tile">
          <header class="flex items-start justify-between gap-2 px-4 py-3">
            <div>
              <h2 class="panel-title">问题归属</h2>
              <p class="mt-0.5 text-[10px] text-slate-500">失败执行构成 · 点击图例筛选</p>
            </div>
            <button class="text-[10px] text-brand" @click="resetFilters">全部</button>
          </header>
          <div class="flex items-center justify-center py-1">
            <div class="relative h-[112px] w-[112px] rounded-full" :style="donutStyle">
              <div class="absolute inset-[16px] rounded-full bg-white shadow-[inset_0_0_0_1px_#f1f1f5]" />
              <div class="absolute inset-0 grid place-content-center text-center">
                <b class="text-[17px] leading-none tabular-nums">{{ num(compositionTotal) }}</b>
                <span class="mt-0.5 text-[8.5px] text-slate-500">失败执行</span>
              </div>
            </div>
          </div>
          <div class="grid flex-1 grid-cols-2 content-start gap-x-2 gap-y-0.5 px-3">
            <button
              v-for="item in composition"
              :key="item.issue_type"
              class="grid min-w-0 grid-cols-[7px_minmax(0,1fr)_auto_30px] items-center gap-1 rounded px-1 py-0.5 text-left text-[9.5px] text-slate-500 hover:bg-slate-50"
              @click="toggleIssue(item.issue_type)"
            >
              <span class="h-1.5 w-1.5 rounded-sm" :style="{ background: item.meta.color }" />
              <span class="truncate">{{ item.meta.label }}</span>
              <b class="tabular-nums text-slate-700">{{ num(item.count) }}</b>
              <span class="text-right tabular-nums text-slate-500">{{ pct((item.count / (compositionTotal || 1)) * 100, 0) }}</span>
            </button>
          </div>
          <div class="mt-1 flex items-center gap-3 border-t border-line-soft px-3 py-2 text-[9.5px] text-slate-500">
            <span>新增 <b class="text-slate-700">{{ num(analytics.new_vs_recurring.new) }}</b></span>
            <span>复发 <b class="text-slate-700">{{ num(analytics.new_vs_recurring.recurring) }}</b></span>
            <span class="ml-auto h-1 w-[76px] overflow-hidden rounded-full bg-indigo-500">
              <i
                class="block h-full bg-amber-400"
                :style="{
                  width: `${Math.round(
                    (analytics.new_vs_recurring.recurring /
                      Math.max(1, analytics.new_vs_recurring.new + analytics.new_vs_recurring.recurring)) *
                      100,
                  )}%`,
                  marginLeft: 'auto',
                }"
              />
            </span>
          </div>
        </section>
      </div>

      <div class="grid gap-3 xl:grid-cols-[minmax(0,1.95fr)_minmax(320px,1fr)]">
        <section class="flex min-h-[250px] flex-col rounded-tile border border-line bg-white shadow-tile">
          <header class="flex items-start justify-between gap-2 border-b border-line-soft px-4 py-2.5">
            <div>
              <h2 class="panel-title">失败聚类</h2>
              <p class="mt-0.5 text-[10px] text-slate-500">
                问题归属 + 错误特征 + 首个标签 · 展示 Top {{ Math.min(5, filteredClusters.length) }} · 覆盖 {{ clusterCoverage }}% 失败
              </p>
            </div>
            <span class="tag">{{ filteredClusters.length }} 组</span>
          </header>
          <div class="flex-1 overflow-x-auto">
            <table class="table-shell">
              <thead>
                <tr>
                  <th class="th">失败特征</th>
                  <th class="th">影响</th>
                  <th class="th">趋势</th>
                  <th class="th">未闭环</th>
                  <th class="th">负责人</th>
                  <th class="th" />
                </tr>
              </thead>
              <tbody>
                <tr
                  v-for="item in filteredClusters.slice(0, 5)"
                  :key="item.id"
                  class="cursor-pointer"
                  tabindex="0"
                  @click="openDrawer(item)"
                  @keydown.enter="openDrawer(item)"
                  @keydown.space.prevent="openDrawer(item)"
                >
                  <td class="td">
                    <div class="flex min-w-0 flex-col gap-0.5">
                      <span class="truncate text-[11px] font-semibold text-slate-800">{{ item.title }}</span>
                      <span class="flex flex-wrap items-center gap-1 text-[9px] text-slate-500">
                        <span class="inline-flex items-center gap-1" :class="failureIssueMeta(item.issue_type).badge">
                          {{ failureIssueMeta(item.issue_type).short }}
                        </span>
                        <span v-if="item.tag" class="tag">#{{ item.tag }}</span>
                        <span v-if="item.error_code" class="tag">{{ item.error_code }}</span>
                      </span>
                    </div>
                  </td>
                  <td class="td text-[10px] text-slate-600">
                    <b class="text-slate-800">{{ num(item.cases) }}</b> 用例 · <b class="text-slate-800">{{ num(item.tasks) }}</b> 任务
                  </td>
                  <td class="td">
                    <span class="inline-flex items-center gap-1">
                      <svg class="h-4 w-10" viewBox="0 0 40 16" aria-hidden="true">
                        <path
                          :d="`M0,${16 - (item.trend[0] / Math.max(1, ...item.trend)) * 14} ${item.trend
                            .slice(1)
                            .map((value, index) => `L${((index + 1) / (item.trend.length - 1)) * 40},${16 - (value / Math.max(1, ...item.trend)) * 14}`)
                            .join(' ')}`"
                          fill="none"
                          :stroke="item.trend_pct < 0 ? '#059669' : '#e11d48'"
                          stroke-width="1.4"
                          stroke-linecap="round"
                          stroke-linejoin="round"
                        />
                      </svg>
                      <span class="text-[9px] font-semibold" :class="item.trend_pct < 0 ? 'text-emerald-600' : 'text-rose-600'">
                        {{ item.trend_pct > 0 ? '+' : '' }}{{ item.trend_pct.toFixed(0) }}%
                      </span>
                    </span>
                  </td>
                  <td class="td text-[10px] text-amber-700">
                    <span class="inline-flex items-center gap-1"><span class="h-1.5 w-1.5 rounded-full bg-amber-500" />{{ num(item.open) }} 未闭环</span>
                    <span class="text-[9px] text-slate-500"> · 未分派 {{ num(item.unassigned) }}</span>
                  </td>
                  <td class="td truncate text-[10px] text-slate-500">{{ item.owners.slice(0, 2).join(' / ') }}</td>
                  <td class="td text-right">
                    <button class="btn-ghost btn-xs" @click.stop="openDrawer(item)">详情</button>
                  </td>
                </tr>
                <tr v-if="!filteredClusters.length">
                  <td colspan="6" class="td py-8 text-center text-xs text-slate-500">当前筛选下没有失败聚类</td>
                </tr>
              </tbody>
            </table>
          </div>
        </section>

        <section class="flex min-h-[250px] flex-col rounded-tile border border-line bg-white shadow-tile">
          <header class="flex items-start justify-between gap-2 border-b border-line-soft px-4 py-2.5">
            <div>
              <h2 class="panel-title">责任人负载</h2>
              <p class="mt-0.5 text-[10px] text-slate-500">未闭环失败 Top 5 · 点击筛选</p>
            </div>
            <span class="tag">{{ num(analytics.summary.pending) }} 条</span>
          </header>
          <div class="flex flex-1 flex-col gap-2 px-4 py-3">
            <button
              v-for="owner in displayedOwners"
              :key="owner.username"
              class="grid grid-cols-[24px_minmax(0,1fr)_auto] items-center gap-2 rounded-md px-1 py-0.5 text-left transition hover:bg-slate-50"
              :class="ownerFilter === owner.username ? 'bg-indigo-50/70 ring-1 ring-indigo-100' : ''"
              :aria-pressed="ownerFilter === owner.username"
              @click="ownerFilter = ownerFilter === owner.username ? null : owner.username"
            >
              <span class="grid h-6 w-6 place-items-center rounded-full bg-indigo-50 text-[8.5px] font-bold text-indigo-600">{{ owner.display_name.slice(0, 1) }}</span>
              <span class="min-w-0">
                <span class="flex items-center gap-1.5">
                  <span class="truncate text-[10px] font-semibold text-slate-700">{{ owner.display_name }}</span>
                  <span v-if="owner.overdue" class="shrink-0 text-[8.5px] text-rose-600">超期 {{ num(owner.overdue) }}</span>
                </span>
                <span class="mt-1 flex h-1.5 overflow-hidden rounded-full bg-slate-100">
                  <i class="h-full bg-amber-400" :style="{ width: `${(owner.open / Math.max(1, owner.total)) * 100}%` }" />
                  <i class="h-full bg-sky-400" :style="{ width: `${(owner.pending_verify / Math.max(1, owner.total)) * 100}%` }" />
                  <i class="h-full bg-emerald-400" :style="{ width: `${(owner.done / Math.max(1, owner.total)) * 100}%` }" />
                </span>
              </span>
              <span class="text-right">
                <b class="block text-[12px] leading-none tabular-nums text-slate-800">{{ num(owner.open) }}</b>
                <span class="text-[8px] text-slate-500">在办</span>
              </span>
            </button>
            <p v-if="!owners.length" class="py-8 text-center text-xs text-slate-500">当前筛选下没有责任人负载</p>
          </div>
        </section>
      </div>

      <section class="flex min-h-[210px] flex-col rounded-tile border border-line bg-white shadow-tile">
        <header class="flex items-start justify-between gap-2 border-b border-line-soft px-4 py-2.5">
          <div>
            <h2 class="panel-title">失败任务排行</h2>
            <p class="mt-0.5 text-[10px] text-slate-500">按失败执行数排序 · 点击查看任务处理视图</p>
          </div>
          <span class="tag">{{ taskTotal }} 个任务</span>
        </header>
        <div class="flex-1 overflow-x-auto">
          <table class="table-shell">
            <thead>
              <tr>
                <th class="th">任务</th>
                <th class="th">失败 / 执行</th>
                <th class="th">失败率</th>
                <th class="th">主要问题</th>
                <th class="th">最近失败</th>
                <th class="th text-right">操作</th>
              </tr>
            </thead>
            <tbody>
              <tr
                v-for="task in filteredTasks.slice(0, 5)"
                :key="task.id"
                class="cursor-pointer"
                tabindex="0"
                @click="openTask(task)"
                @keydown.enter="openTask(task)"
                @keydown.space.prevent="openTask(task)"
              >
                <td class="td">
                  <div class="flex min-w-0 flex-col gap-0.5">
                    <span class="truncate text-[11px] font-semibold text-slate-800">{{ task.name }}</span>
                    <span class="truncate text-[9px] text-slate-500">{{ task.code }}<template v-if="task.environment_name"> · {{ task.environment_name }}</template></span>
                  </div>
                </td>
                <td class="td text-[10px] text-slate-600"><b class="text-slate-800">{{ num(task.failures) }}</b> / {{ num(task.executions) }}</td>
                <td class="td">
                  <div class="flex items-center gap-2">
                    <span class="h-1.5 min-w-[60px] flex-1 overflow-hidden rounded-full bg-slate-100">
                      <i class="block h-full rounded-full bg-rose-500" :style="{ width: `${Math.min(100, task.failure_rate * 2.4)}%` }" />
                    </span>
                    <b class="text-[10px] tabular-nums text-rose-600">{{ pct(task.failure_rate) }}</b>
                  </div>
                </td>
                <td class="td">
                  <span class="inline-flex items-center gap-1 text-[10px] text-slate-600">
                    <span class="h-1.5 w-1.5 rounded-sm" :style="{ background: failureIssueMeta(task.top_issue_type).color }" />
                    {{ failureIssueMeta(task.top_issue_type).short }}
                  </span>
                </td>
                <td class="td text-[10px] text-slate-500">{{ task.last_failed_at ? formatDateTime(task.last_failed_at) : '—' }}</td>
                <td class="td">
                  <div class="flex justify-end gap-1">
                    <button v-if="canTask" class="btn-ghost btn-xs" @click.stop="openTask(task)">查看</button>
                    <button v-if="canTriage" class="btn-primary btn-xs" @click.stop="openTask(task, true)">处理</button>
                  </div>
                </td>
              </tr>
              <tr v-if="!filteredTasks.length">
                <td colspan="6" class="td py-8 text-center text-xs text-slate-500">当前筛选下没有失败任务</td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>

      <p class="px-1 text-[9.5px] text-slate-500">
        失败口径：FAIL / ERROR / 轮次超限 / 重复中断 · 仅统计批量任务并排除沙盒试跑 · 同一用例可跨任务重复计入复发
      </p>
    </template>

    <Teleport to="body">
      <div v-if="drawerCluster" class="fixed inset-0 z-40 bg-slate-900/30" @click="closeDrawer" />
      <aside
        v-if="drawerCluster"
        ref="drawerRef"
        class="fixed inset-y-0 right-0 z-50 flex w-full max-w-[600px] flex-col bg-white shadow-2xl"
        role="dialog"
        aria-modal="true"
        aria-label="失败聚类详情"
      >
        <header class="flex items-start gap-3 border-b border-line px-5 py-4">
          <div class="min-w-0 flex-1">
            <h2 class="text-base font-semibold text-slate-900">{{ drawerCluster.title }}</h2>
            <div class="mt-1.5 flex flex-wrap items-center gap-1.5 text-[10px] text-slate-500">
              <span class="inline-flex items-center gap-1 rounded border px-1.5 py-0.5" :class="failureIssueMeta(drawerCluster.issue_type).badge">
                {{ failureIssueMeta(drawerCluster.issue_type).label }}
              </span>
              <span v-if="drawerCluster.tag" class="tag">#{{ drawerCluster.tag }}</span>
              <span v-if="drawerCluster.error_code" class="tag">{{ drawerCluster.error_code }}</span>
              <span>首次 {{ drawerCluster.first_seen ? formatDateTime(drawerCluster.first_seen) : '—' }}</span>
              <span>最近 {{ drawerCluster.last_seen ? formatDateTime(drawerCluster.last_seen) : '—' }}</span>
            </div>
          </div>
          <button ref="drawerCloseRef" class="btn-ghost btn-xs" @click="closeDrawer">关闭</button>
        </header>
        <div class="flex-1 space-y-4 overflow-y-auto px-5 py-4">
          <div class="grid grid-cols-4 gap-1.5">
            <div v-for="item in [['失败执行', drawerCluster.failures], ['影响用例', drawerCluster.cases], ['涉及任务', drawerCluster.tasks], ['未闭环', drawerCluster.open]]" :key="item[0]" class="min-w-0 rounded-lg border border-line bg-slate-50/60 px-2 py-1.5">
              <p class="truncate text-[9px] text-slate-500">{{ item[0] }}</p>
              <p class="mt-0.5 text-sm font-semibold tabular-nums text-slate-800">{{ num(Number(item[1])) }}</p>
            </div>
          </div>
          <div>
            <div class="mb-2 flex items-center justify-between">
              <h3 class="text-[10px] font-semibold uppercase tracking-wider text-slate-500">受影响用例</h3>
              <span class="text-[9px] text-slate-500">Top {{ drawerCluster.samples.length }}</span>
            </div>
            <table class="table-shell">
              <thead>
                <tr>
                  <th class="th">用例</th>
                  <th class="th">任务</th>
                  <th class="th">负责人</th>
                  <th class="th">最近失败</th>
                  <th class="th">状态</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="sample in drawerCluster.samples" :key="`${sample.case_id}-${sample.execution_id}`">
                  <td class="td">
                    <span class="font-mono text-[9px] text-slate-500">{{ sample.case_code || `#${sample.case_id}` }}</span>
                    <span class="block max-w-[190px] truncate text-[10px] text-slate-700">{{ sample.case_name || '未命名用例' }}</span>
                  </td>
                  <td class="td text-[10px] text-slate-500"><span class="block max-w-[130px] truncate">{{ sample.task_name || '—' }}</span></td>
                  <td class="td whitespace-nowrap text-[10px] text-slate-500">{{ sample.owner || '未分派' }}</td>
                  <td class="td whitespace-nowrap text-[10px] text-slate-500">{{ sample.last_failed_at ? formatDateTime(sample.last_failed_at) : '—' }}</td>
                  <td class="td whitespace-nowrap text-[9px]" :class="sample.stage === 'DONE' ? 'text-emerald-600' : sample.stage === 'PENDING_VERIFY' ? 'text-sky-600' : 'text-amber-600'">{{ sample.stage === 'DONE' ? '已关闭' : sample.stage === 'PENDING_VERIFY' ? '待复核' : sample.stage === 'IN_PROGRESS' ? '处理中' : '待分派' }}</td>
                </tr>
                <tr v-if="!drawerCluster.samples.length">
                  <td colspan="5" class="td py-6 text-center text-xs text-slate-500">暂无用例样例</td>
                </tr>
              </tbody>
            </table>
          </div>
          <div>
            <h3 class="mb-2 text-[10px] font-semibold uppercase tracking-wider text-slate-500">建议动作</h3>
            <ol class="list-decimal space-y-1 pl-4 text-[10.5px] leading-relaxed text-slate-500">
              <li>先确认该聚类是否由同一环境/模型版本引入，避免逐条排查。</li>
              <li>对未分派用例批量指定负责人，或按负载均衡分配。</li>
              <li>修复后从处理视图重新打开并提交复核，观察趋势是否回落。</li>
            </ol>
          </div>
        </div>
        <footer class="flex flex-wrap items-center gap-2 border-t border-line px-5 py-3">
          <button class="btn-ghost btn-xs" @click="copySignature">复制签名</button>
          <span class="flex-1" />
          <button class="btn-ghost btn-xs" @click="closeDrawer">关闭</button>
          <button v-if="canTriage" class="btn-primary btn-xs" @click="goTriage(drawerCluster)">去处理视图</button>
          <span v-else class="text-[10px] text-slate-500">只读：没有处理权限</span>
        </footer>
      </aside>
    </Teleport>
  </div>
</template>
