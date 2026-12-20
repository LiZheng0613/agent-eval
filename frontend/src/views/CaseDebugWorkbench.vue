<script setup lang="ts">
import { computed, onActivated, onBeforeUnmount, onDeactivated, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { api } from '../api'
import { caseWorkbenchApi } from '../api/caseWorkbench'
import EmptyState from '../components/EmptyState.vue'
import PageHeader from '../components/PageHeader.vue'
import StatusPill from '../components/StatusPill.vue'
import MultiTurnChatSandbox from './components/MultiTurnChatSandbox.vue'
import TestCaseDrawer from './components/TestCaseDrawer.vue'
import type {
  CaseFieldDefinition,
  CasePayload,
  Environment,
  ExecutionDetail,
  ModelConfig,
  PromptListItem,
  TestCase,
  TurnItem,
} from '../types'
import { buildDebugSnapshotOverride } from '../utils/caseDebug'
import { errorMessage } from '../utils/errors'
import { formatMs, formatScore, sourceLabel, statusLabel } from '../utils/format'
import { useBreadcrumbStore } from '../stores/breadcrumb'
import { useDebugStore } from '../stores/debug'
import { useToastStore } from '../stores/toast'
import { usePermissions } from '../composables/usePermissions'
import { onboardingApi } from '../api/onboarding'
import { useWorkspaceStore } from '../stores/workspace'
import SelectButton from '../components/SelectButton.vue'

// KeepAlive 需要稳定的组件名：从轨迹页返回时保留当前草稿与试运行结果。
defineOptions({ name: 'CaseDebugWorkbench' })

interface WorkbenchRun {
  seq: number
  detail: ExecutionDetail
  finishedAt: number
}

interface FactRow {
  label: string
  expected: string
  actual: string
  passed: boolean
}

const SELF_CHECK_STATUS_META: Record<string, { label: string; className: string }> = {
  DONE: { label: '已追问', className: 'border-emerald-200 bg-emerald-50 text-emerald-700' },
  SKIPPED: { label: '未触发', className: 'border-slate-200 bg-slate-100 text-slate-600' },
  ERROR: { label: '追问失败', className: 'border-rose-200 bg-rose-50 text-rose-700' },
}

const route = useRoute()
const router = useRouter()
const { canInProject } = usePermissions()
const breadcrumbStore = useBreadcrumbStore()
const toast = useToastStore()
const debugStore = useDebugStore()

const caseId = computed(() =>
  route.name === 'case-debug' ? Number(route.params.id) : Number.NaN,
)

function syncWorkbenchBreadcrumb(): void {
  const targetId = item.value?.id ?? (Number.isFinite(caseId.value) ? caseId.value : null)
  if (!targetId) return
  breadcrumbStore.set([
    { label: '用例资产', to: '/cases' },
    { label: item.value?.code || `用例 #${targetId}`, to: `/cases/${targetId}` },
    { label: '调试工作台' },
  ])
}

onActivated(syncWorkbenchBreadcrumb)
onDeactivated(() => breadcrumbStore.clear())
onBeforeUnmount(() => breadcrumbStore.clear())

const item = ref<TestCase | null>(null)
const environments = ref<Environment[]>([])
const templates = ref<PromptListItem[]>([])
const models = ref<ModelConfig[]>([])
const fields = ref<CaseFieldDefinition[]>([])
const fieldsLoaded = ref(false)

const loading = ref(true)
const loadError = ref('')
const saving = ref(false)
// 试运行状态归全局 store：切到其他页面 / 其他用例时按钮态仍然准确
const running = computed(() => debugStore.isRunning(caseId.value))
const runError = ref('')
const selfCheck = ref(false)
const workspace = useWorkspaceStore()
const environmentId = ref<number | null>(null)
// ARCH-001 §4.4 通道 A：同域 QA 共享环境「仅单条调试」代理（DEV 空间可用；响应已脱敏；严禁批量借用）
interface QaDebugTarget {
  id: number
  code: string
  name: string
  stage: string
  project_id: number
  project_code: string | null
  allow_dev_debug: boolean
  note: string
}
const qaDebugTargets = ref<QaDebugTarget[]>([])
const qaProxyEnvId = ref<number | null>(null)
const qaProxyRunning = ref(false)
const qaProxyResult = ref<Record<string, unknown> | null>(null)
const qaProxyError = ref('')
const selectedQaTarget = computed(() => qaDebugTargets.value.find((item) => item.id === qaProxyEnvId.value) ?? null)

async function loadQaDebugTargets(): Promise<void> {
  if (workspace.currentProject?.stage !== 'DEV') return
  try {
    qaDebugTargets.value = await onboardingApi.environments.debugTargets()
  } catch {
    qaDebugTargets.value = []
  }
}

const workbenchMode = ref<'run' | 'chat'>('run')
const activeChatEnv = computed(
  () => environments.value.find((env) => env.id === (environmentId.value ?? item.value?.environment_id)) ?? environments.value[0] ?? null,
)

async function applySandboxTurnsToCase(nextTurns: TurnItem[]): Promise<void> {
  const current = item.value
  if (!current || !nextTurns.length) return
  try {
    const updated = await api.cases.update(current.id, {
      turns: nextTurns,
      change_summary: `从交互式多轮试聊写入 ${nextTurns.length} 轮话术`,
    })
    item.value = updated
    savedVersion.value = updated.current_version
    toast.success(`已将 ${nextTurns.length} 轮对话写入当前用例（v${updated.current_version}）`)
    workbenchMode.value = 'run'
  } catch (exc) {
    toast.error(`写入当前用例失败：${errorMessage(exc)}`)
  }
}

async function saveSandboxAsNewCase(payload: {
  turns: TurnItem[]
  environmentId: number | null
}): Promise<void> {
  if (!payload.turns.length) return
  const stamp = Date.now().toString(36).slice(-5).toUpperCase()
  const code = `MT-DBG-${stamp}`
  const firstQ = payload.turns[0]?.query?.slice(0, 24) || '试聊沉淀'
  try {
    const created = await api.cases.create({
      code,
      name: `试聊沉淀 · ${firstQ}`,
      case_type: 'STATIC_MULTI',
      status: 'DRAFT',
      priority: item.value?.priority || 'P1',
      tags: ['试聊沉淀', '客服多轮'],
      environment_id: payload.environmentId,
      turns: payload.turns,
      suite_track: 'REGRESSION',
      mt_domain: item.value?.mt_domain || 'CONVERGENCE',
      grading_mode: 'LEGACY',
    })
    toast.success(`已另存为静态多轮回归用例 ${created.code}`)
    void router.push({ name: 'case-detail', params: { id: String(created.id) } })
  } catch (exc) {
    toast.error(`另存为用例失败：${errorMessage(exc)}`)
  }
}

async function runQaProxyDebug(): Promise<void> {
  const current = item.value
  if (!current || !qaProxyEnvId.value || qaProxyRunning.value) return
  qaProxyRunning.value = true
  qaProxyError.value = ''
  qaProxyResult.value = null
  try {
    const staticTurns =
      current.case_type === 'STATIC_MULTI' && current.turns?.length ? current.turns : null
    if (staticTurns) {
      let sid: string | null = null
      const history: Array<{ role: 'user' | 'assistant'; content: string }> = []
      const turnOutputs: Array<Record<string, unknown>> = []
      let lastRes: Record<string, unknown> = {}
      for (let i = 0; i < staticTurns.length; i += 1) {
        const q = (staticTurns[i]?.query || '').trim()
        if (!q) continue
        const res = await onboardingApi.environments.domainDebugChat(qaProxyEnvId.value, {
          case_id: current.id,
          query: q,
          session_id: sid,
          history,
          turn: i + 1,
        })
        lastRes = res
        if (typeof res.session_id === 'string' && res.session_id) sid = res.session_id
        const ans = String(res.final_answer ?? res.message ?? '')
        history.push({ role: 'user', content: q }, { role: 'assistant', content: ans })
        turnOutputs.push({ turn: i + 1, query: q, final_answer: ans, ok: res.ok })
        if (res.ok !== true) break
      }
      qaProxyResult.value = { ...lastRes, multi_turn_outputs: turnOutputs }
      if (lastRes.ok !== true) qaProxyError.value = String(lastRes.message ?? '代理调试失败')
      else toast.success(`同域 QA 环境多轮代理调试已完成（共 ${turnOutputs.length} 轮，响应已脱敏）`)
    } else {
      const result = await onboardingApi.environments.domainDebugChat(qaProxyEnvId.value, {
        case_id: current.id,
        query: current.query || current.initial_query || undefined,
      })
      qaProxyResult.value = result as unknown as Record<string, unknown>
      if (result.ok !== true) qaProxyError.value = String(result.message ?? '调试失败')
      else toast.success('同域 QA 环境单条调试已完成（响应已脱敏，不落 QA 统计）')
    }
  } catch (exc) {
    qaProxyError.value = errorMessage(exc)
  } finally {
    qaProxyRunning.value = false
  }
}
const dirtyCount = ref(0)

const runs = ref<WorkbenchRun[]>([])
const expandedRunId = ref<number | null>(null)
const runSeq = ref(0)
const savedVersion = ref<number | null>(null)

const drawerOpen = ref(true)
const drawerRef = ref<InstanceType<typeof TestCaseDrawer> | null>(null)

// KeepAlive 返回时 route.params.id 会短暂为空；只记录真正加载过的用例，
// 避免离开轨迹页时清空草稿与试运行结果。
let loadedCaseId: number | null = null
let loadSeq = 0

const canReview = computed(() => {
  const current = item.value
  if (!current) return false
  return (
    current.grading_mode === 'ANSWER_CONTRACT' ||
    (!!current.review_status && current.review_status !== 'NOT_REQUIRED')
  )
})

const canFreeze = computed(
  () => item.value?.review_status === 'APPROVED',
)

const selectedEnvironment = computed(
  () => environments.value.find((env) => env.id === environmentId.value) ?? null,
)

async function loadAll(): Promise<void> {
  const id = caseId.value
  if (!Number.isFinite(id) || id <= 0) {
    loading.value = false
    loadError.value = '用例不存在或已删除'
    return
  }
  const seq = ++loadSeq
  loading.value = true
  loadError.value = ''
  fieldsLoaded.value = false
  let fieldRowsLoaded = false
  try {
    const [caseData, envPage, templatePage, modelPage, fieldRows] = await Promise.all([
      api.cases.get(id),
      canInProject('environment:read')
        ? api.environments.list({ page_size: 200 }).catch(() => ({ items: [] as Environment[] }))
        : Promise.resolve({ items: [] as Environment[] }),
      canInProject('prompt:read')
        ? api.prompts.list({ page_size: 200 }).catch(() => ({ items: [] as PromptListItem[] }))
        : Promise.resolve({ items: [] as PromptListItem[] }),
      canInProject('model:read')
        ? api.models.list({ page_size: 200 }).catch(() => ({ items: [] as ModelConfig[] }))
        : Promise.resolve({ items: [] as ModelConfig[] }),
      caseWorkbenchApi
        .fields()
        .then((rows) => {
          fieldRowsLoaded = true
          return rows
        })
        .catch(() => [] as CaseFieldDefinition[]),
    ])
    if (seq !== loadSeq) return
    item.value = caseData
    syncWorkbenchBreadcrumb()
    environments.value = envPage.items
    templates.value = templatePage.items
    models.value = modelPage.items
    fields.value = fieldRows
    fieldsLoaded.value = fieldRowsLoaded
  environmentId.value = caseData.environment_id ?? null
  void loadQaDebugTargets()
} catch (exc) {
    if (seq !== loadSeq) return
    item.value = null
    loadError.value = errorMessage(exc)
    toast.error(loadError.value)
  } finally {
    if (seq === loadSeq) loading.value = false
  }
}

async function onTryRun(payload: CasePayload): Promise<void> {
  const current = item.value
  if (!current || running.value) return
  runError.value = ''
  savedVersion.value = null
  const runCaseId = current.id
  try {
    // 试运行生命周期交给全局 debug store：离开工作台后底部胶囊接管进度，
    // 完成后气泡可直接回到本工作台查看结果。
    const outcome = await debugStore.run({
      id: current.id,
      code: current.code,
      environmentId:
        payload.environment_id ?? environmentId.value ?? current.environment_id ?? null,
      enableSelfCheck: selfCheck.value,
      snapshotOverride: buildDebugSnapshotOverride(payload),
      draft: true,
    })
    if (!outcome.detail) {
      if (outcome.errorText) runError.value = outcome.errorText
      return
    }
    // 已切到别的用例：结果只回填发起它的那个工作台
    if (loadedCaseId !== runCaseId) return
    runSeq.value += 1
    runs.value = [
      { seq: runSeq.value, detail: outcome.detail, finishedAt: Date.now() },
      ...runs.value,
    ]
    expandedRunId.value = outcome.detail.id
  } catch (exc) {
    runError.value = errorMessage(exc)
    toast.error(runError.value)
  }
}

async function onSave(payload: CasePayload): Promise<void> {
  const current = item.value
  if (!current || saving.value) return
  saving.value = true
  try {
    const body: Partial<CasePayload> = { ...payload }
    body.code = undefined
    body.case_type = undefined
    const updated = await api.cases.update(current.id, body)
    item.value = updated
    savedVersion.value = updated.current_version
    environmentId.value = updated.environment_id ?? null
    toast.success(`用例 ${updated.code} 已保存至 v${updated.current_version}`)
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    saving.value = false
  }
}

/** 浮窗操作统一走内嵌表单的校验 + 提交逻辑，保证与原先抽屉行为一致。 */
function saveVersion(): void {
  if (saving.value || running.value) return
  drawerRef.value?.submit()
}

function tryRun(): void {
  if (saving.value || running.value) return
  drawerRef.value?.tryRun()
}

function toggleRun(id: number): void {
  expandedRunId.value = expandedRunId.value === id ? null : id
}

function onDrawerVisibility(value: boolean): void {
  drawerOpen.value = value
  // 内嵌表单没有可关闭的遮罩：关闭即视为放弃草稿，回到用例详情
  if (!value) goDetail()
}

function selfCheckMeta(detail: ExecutionDetail): { label: string; className: string } | null {
  const status = detail.self_check?.status
  if (!status) return null
  return (
    SELF_CHECK_STATUS_META[status] ?? {
      label: status,
      className: 'border-slate-200 bg-slate-100 text-slate-600',
    }
  )
}

/** 自检结论 / 跳过原因 / 错误信息的统一展示文本 */
function selfCheckBody(detail: ExecutionDetail): string {
  const record = detail.self_check
  if (!record) return ''
  if (record.status === 'DONE') return record.conclusion || '（Agent 未给出自检结论）'
  return record.skip_reason || record.error || ''
}

function judgeReason(detail: ExecutionDetail): string {
  const raw = detail.judge_result
  if (raw && typeof raw === 'object') {
    const reason = (raw as Record<string, unknown>).reason
    if (typeof reason === 'string' && reason.trim()) return reason
  }
  return ''
}

function allFactRows(detail: ExecutionDetail): FactRow[] {
  const raw = detail.fact_results
  if (!Array.isArray(raw)) return []
  return raw
    .filter((entry) => entry && typeof entry === 'object')
    .map((entry) => {
      const fact = entry as Record<string, unknown>
      return {
        label: String(fact.label ?? fact.fact_id ?? '事实'),
        expected: formatFactValue(fact.expected),
        actual: formatFactValue(fact.actual),
        passed: Boolean(fact.passed),
      }
    })
}

function factRows(detail: ExecutionDetail): FactRow[] {
  // 失败事实优先展示，避免截断时漏看失败项
  return allFactRows(detail)
    .sort((a, b) => Number(a.passed) - Number(b.passed))
    .slice(0, 8)
}

function factSummary(detail: ExecutionDetail): string {
  const rows = allFactRows(detail)
  if (!rows.length) return ''
  const hit = rows.filter((fact) => fact.passed).length
  const extra = rows.length > 8 ? `（仅展示前 8 条，失败优先）` : ''
  return `${hit} / ${rows.length} 命中${extra}`
}

function formatFactValue(value: unknown): string {
  if (value === null || value === undefined || value === '') return '—'
  if (Array.isArray(value)) return value.map((entry) => String(entry)).join('、')
  if (typeof value === 'object') return JSON.stringify(value)
  return String(value)
}

function turnPreview(detail: ExecutionDetail): Array<{ index: number; query: string; answer: string; checkpointPassed: boolean | null; isFirstError: boolean }> {
  return (detail.turns ?? []).map((turn) => {
    const cp = turn.checkpoint_result as Record<string, unknown> | null | undefined
    const cpPassed = cp && cp.configured ? Boolean(cp.passed) : null
    return {
      index: turn.turn_index,
      query: turn.query,
      answer: turn.final_answer ?? '',
      checkpointPassed: cpPassed,
      isFirstError: detail.first_error_turn === turn.turn_index,
    }
  })
}

function runThreshold(detail: ExecutionDetail): number | null {
  const raw = (detail.case_snapshot as Record<string, unknown> | undefined)?.pass_threshold
  const value = Number(raw ?? item.value?.pass_threshold)
  return Number.isFinite(value) ? value : null
}

function runGradingLabel(detail: ExecutionDetail): string {
  const mode = detail.grading_mode ?? detail.case_snapshot?.grading_mode
  return mode === 'ANSWER_CONTRACT' ? '答案契约' : '4 维评分'
}

function runSourceLabel(detail: ExecutionDetail): string {
  return detail.source === 'SANDBOX' ? '草稿试跑' : sourceLabel(detail.source)
}

function runTerminationLabel(detail: ExecutionDetail): string {
  return detail.termination_status ? statusLabel(detail.termination_status) : '正常结束'
}

function runSimulatorLabel(detail: ExecutionDetail): string {
  const name = item.value?.simulator_template_name
  const version = detail.simulator_template_version
  return [name, version ? `v${version}` : null].filter(Boolean).join(' · ') || '按默认'
}

function runJudgeLabel(detail: ExecutionDetail): string {
  const name = item.value?.judge_template_name
  const version = detail.judge_template_version
  const modelsUsed = (detail.judges ?? [])
    .map((judge) => judge.model_name)
    .filter(Boolean)
  const fallbackModels = (item.value?.judge_model_ids ?? [])
    .map((id) => models.value.find((model) => model.id === id)?.name ?? `#${id}`)
    .filter(Boolean)
  const modelText = [...new Set(modelsUsed.length ? modelsUsed : fallbackModels)].join('、')
  return [name, version ? `v${version}` : null, modelText || null].filter(Boolean).join(' · ') || '按默认'
}

function runTokens(detail: ExecutionDetail): string {
  const total = (detail.simulator_tokens ?? 0) + (detail.judge_tokens ?? 0)
  return total > 0 ? `${total.toLocaleString('zh-CN')} tokens` : ''
}

function openTrace(executionId: number, tab?: 'selfcheck'): void {
  // 同标签页跳转：保留浏览器历史，鼠标侧键 / 返回键可直接回到当前调试工作台。
  // 工作台由 AppShell 的 KeepAlive 缓存，返回后草稿、试运行结果与展开状态都还在。
  void router.push({
    name: 'trace',
    params: { id: String(executionId) },
    query: { execution: String(executionId), from: 'workbench', ...(tab ? { tab } : {}) },
  })
}

function goDetail(action?: 'review' | 'freeze'): void {
  const targetId = item.value?.id ?? loadedCaseId ?? caseId.value
  // 主动离开/放弃修改时清空缓存 id，下次重新进入工作台会拉取最新用例版本（避免覆盖他人修改）
  loadedCaseId = null
  drawerOpen.value = true
  void router.push({
    name: 'case-detail',
    params: { id: String(targetId) },
    query: action ? { action } : {},
  })
}

function formatTime(timestamp: number): string {
  return new Date(timestamp).toLocaleTimeString('zh-CN', { hour12: false })
}

// 同一用例从轨迹页返回时命中 KeepAlive，不重置草稿；切换到其他用例时重新加载。
watch(
  caseId,
  (id) => {
    if (!Number.isFinite(id) || id <= 0) return
    if (loadedCaseId === id) return
    loadedCaseId = id
    runs.value = []
    expandedRunId.value = null
    runSeq.value = 0
    runError.value = ''
    savedVersion.value = null
    selfCheck.value = false
    environmentId.value = null
    dirtyCount.value = 0
    drawerOpen.value = true
    void loadAll()
  },
  { immediate: true },
)
</script>

<template>
  <div class="flex h-full min-h-0 flex-col gap-3">
    <button
      class="inline-flex shrink-0 items-center gap-1 text-xs text-slate-500 transition hover:text-ink"
      @click="goDetail()"
    >
      <svg class="h-3.5 w-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
        <path stroke-linecap="round" stroke-linejoin="round" d="m15 18-6-6 6-6" />
      </svg>
      返回用例详情
    </button>

    <PageHeader class="shrink-0" eyebrow="Assets · 用例调试">
      <template #title>
        <div class="mt-2 flex flex-wrap items-center gap-2">
          <h1 class="page-title">调试工作台</h1>
          <span v-if="item" class="font-mono text-xs text-slate-500">{{ item.code }}</span>
          <StatusPill v-if="item" :status="item.status" size="sm" />
          <span class="rounded-full border border-amber-200 bg-amber-50 px-2 py-0.5 text-[11px] font-medium text-amber-700">
            草稿 · 不保存版本
          </span>
          <span v-if="item" class="rounded-full border border-line bg-white px-2 py-0.5 text-[11px] text-slate-500">
            当前 v{{ item.current_version }}
          </span>
        </div>
      </template>
      <template #sub>
        <p class="page-sub">
          {{
            item
              ? `${item.name} · 修改任意内容后直接试运行，不生成版本、不影响评审状态`
              : '修改任意内容后直接试运行，不生成版本、不影响评审状态'
          }}
        </p>
      </template>
      <template #actions>
        <div class="inline-flex rounded-xl border border-line bg-canvas p-0.5 text-xs">
          <button
            type="button"
            class="rounded-lg px-3 py-1 font-medium transition"
            :class="workbenchMode === 'run' ? 'bg-white text-brand shadow-xs' : 'text-ink-muted hover:text-ink'"
            @click="workbenchMode = 'run'"
          >
            按用例试跑
          </button>
          <button
            type="button"
            class="rounded-lg px-3 py-1 font-medium transition"
            :class="workbenchMode === 'chat' ? 'bg-white text-brand shadow-xs' : 'text-ink-muted hover:text-ink'"
            @click="workbenchMode = 'chat'"
          >
            交互式多轮试聊
          </button>
        </div>
        <button class="btn-ghost" :disabled="!item" @click="goDetail()">查看用例详情</button>
      </template>
    </PageHeader>

    <div v-if="loading" class="card px-6 py-16 text-center text-sm text-slate-500">
      加载用例内容…
    </div>

    <div v-else-if="loadError || !item" class="card">
      <EmptyState title="用例不存在或已删除" :description="loadError || '请返回用例列表重新选择目标用例。'">
        <button class="btn-primary btn-xs mt-2" @click="router.replace({ name: 'cases' })">
          返回用例列表
        </button>
      </EmptyState>
    </div>

    <template v-else>
      <div v-if="workbenchMode === 'chat'" class="flex min-h-0 flex-1 flex-col gap-3">
        <div class="flex flex-wrap items-center gap-3 rounded-2xl border border-line bg-white px-4 py-2.5">
          <span class="text-xs font-medium text-ink-soft">试聊环境</span>
          <select
            v-model="environmentId"
            class="input w-80 max-w-full !py-1.5 text-xs"
          >
            <SelectButton />
            <option v-for="env in environments" :key="env.id" :value="env.id">
              {{ env.name }} · {{ env.code }}
            </option>
          </select>
          <span class="text-[11px] text-ink-muted">
            带入当前用例的请求变量进行连续多轮对话，聊完可一键写入当前用例或另存为回归用例
          </span>
        </div>
        <MultiTurnChatSandbox
          :environment-id="activeChatEnv?.id ?? null"
          :environment-name="activeChatEnv ? `${activeChatEnv.name} (${activeChatEnv.code})` : ''"
          :session-mode="activeChatEnv?.session_mode"
          :locked-case-id="item.id"
          :allow-apply-to-case="item.case_type === 'STATIC_MULTI'"
          allow-save-new-case
          body-height-class="h-[520px]"
          @apply-turns="applySandboxTurnsToCase"
          @save-as-case="saveSandboxAsNewCase"
        />
      </div>

      <div v-else class="flex min-h-0 flex-1 flex-col gap-3">
        <div class="min-h-0 flex-1 overflow-y-auto pr-1 pb-2">
          <div class="grid items-start gap-4 xl:grid-cols-[minmax(0,1fr)_clamp(360px,30vw,520px)]">
            <!-- 编辑区：所有分区常驻展开，不再折叠 -->
            <section class="card overflow-hidden">
              <TestCaseDrawer
                ref="drawerRef"
                :model-value="drawerOpen"
                embedded
                no-collapse
                no-scroll
                hide-footer
                hide-status
                hide-environment
                :case-data="item"
                :environments="environments"
                :templates="templates"
                :models="models"
                :fields="fields"
                :fields-loaded="fieldsLoaded"
                :saving="saving"
                :running="running"
                v-model:environment-id="environmentId"
                @update:model-value="onDrawerVisibility"
                @update:dirty-count="dirtyCount = $event"
                @submit="onSave"
                @try-run="onTryRun"
              />
            </section>

            <!-- 结果区：试运行配置不再重复卡片，只保留结果 -->
            <aside class="space-y-4 xl:sticky xl:top-0">
              <section class="card">
                <header class="flex items-center justify-between gap-2 border-b border-line px-4 py-3">
                  <div>
                    <h2 class="panel-title">试运行结果</h2>
                    <p class="mt-0.5 text-[11px] text-slate-500">
                      {{
                        runs.length
                          ? `${runs.length} 次试运行 · 最新在前 · 不计入趋势`
                          : '本次会话内的试跑都会保留在这里'
                      }}
                    </p>
                  </div>
                  <span v-if="running" class="inline-flex items-center gap-1 text-[11px] text-indigo-600">
                    <span class="h-1.5 w-1.5 animate-pulse rounded-full bg-indigo-500" aria-hidden="true" />
                    试运行中
                  </span>
                  <span v-else class="text-[11px] text-slate-400">{{ runs.length }} 次</span>
                </header>

                <div v-if="runs.length" class="space-y-3 px-3 py-3">
                  <article
                    v-for="run in runs"
                    :key="run.detail.id"
                    class="overflow-hidden rounded-xl border border-line-soft"
                  >
                    <button
                      type="button"
                      class="flex w-full items-center justify-between gap-2 bg-slate-50/70 px-3 py-2 text-left"
                      @click="toggleRun(run.detail.id)"
                    >
                      <span class="text-[11px] text-slate-500">
                        第 {{ run.seq }} 次试运行 · {{ formatTime(run.finishedAt) }}
                      </span>
                      <span class="flex items-center gap-2">
                        <StatusPill :status="run.detail.status" size="sm" />
                        <span class="text-xs font-semibold text-slate-800">
                          {{ formatScore(run.detail.total_score) }}
                          <span v-if="runThreshold(run.detail) !== null" class="text-[10px] font-normal text-slate-400">
                            / {{ runThreshold(run.detail) }}
                          </span>
                        </span>
                        <span class="text-[10px] text-slate-400">
                          {{ expandedRunId === run.detail.id ? '⌃' : '⌄' }}
                        </span>
                      </span>
                    </button>

                    <div v-if="expandedRunId === run.detail.id" class="space-y-3 px-3 py-3">
                      <!-- 执行元信息 -->
                      <div class="flex flex-wrap items-center gap-x-2 gap-y-1 text-[10px] text-slate-400">
                        <span>执行 #{{ run.detail.id }}</span>
                        <span aria-hidden="true">·</span>
                        <span>用例 v{{ run.detail.case_version }}</span>
                        <span aria-hidden="true">·</span>
                        <span>{{ runSourceLabel(run.detail) }}</span>
                        <span aria-hidden="true">·</span>
                        <span>{{ runTerminationLabel(run.detail) }}</span>
                        <span aria-hidden="true">·</span>
                        <span>{{ run.detail.attempt_no || 1 }} 次尝试</span>
                      </div>

                      <!-- 核心指标 -->
                      <div class="grid grid-cols-3 gap-2 rounded-xl border border-line-soft bg-canvas px-3 py-2">
                        <div>
                          <p class="text-[10px] text-slate-400">耗时</p>
                          <p class="mt-0.5 text-xs font-semibold text-slate-700">{{ formatMs(run.detail.latency_ms) }}</p>
                        </div>
                        <div>
                          <p class="text-[10px] text-slate-400">首字 TTFT</p>
                          <p class="mt-0.5 text-xs font-semibold text-slate-700">
                            {{ run.detail.ttft_ms != null ? formatMs(run.detail.ttft_ms) : '—' }}
                          </p>
                        </div>
                        <div>
                          <p class="text-[10px] text-slate-400">轮次</p>
                          <p class="mt-0.5 text-xs font-semibold text-slate-700">
                            {{ run.detail.turns_used }} / {{ run.detail.max_turns ?? '—' }} 轮
                          </p>
                        </div>
                      </div>

                      <!-- 执行配置 -->
                      <div class="grid grid-cols-2 gap-x-4 gap-y-2 rounded-xl border border-line-soft p-3">
                        <div>
                          <p class="text-[9px] text-slate-400">执行环境</p>
                          <p class="mt-0.5 break-words text-[11px] font-medium text-slate-700">
                            {{ run.detail.environment_name || '未绑定环境' }}
                          </p>
                        </div>
                        <div>
                          <p class="text-[9px] text-slate-400">判分方式</p>
                          <p class="mt-0.5 break-words text-[11px] font-medium text-slate-700">
                            {{ runGradingLabel(run.detail) }}
                            <template v-if="runThreshold(run.detail) !== null">
                              · 通过线 {{ runThreshold(run.detail) }}
                            </template>
                          </p>
                        </div>
                        <div>
                          <p class="text-[9px] text-slate-400">模拟器模板</p>
                          <p class="mt-0.5 break-words text-[11px] font-medium text-slate-700">
                            {{ runSimulatorLabel(run.detail) }}
                          </p>
                        </div>
                        <div>
                          <p class="text-[9px] text-slate-400">裁判模板 / 模型</p>
                          <p class="mt-0.5 break-words text-[11px] font-medium text-slate-700">
                            {{ runJudgeLabel(run.detail) }}
                          </p>
                        </div>
                      </div>

                      <!-- 失败追问自检 -->
                      <div
                        v-if="selfCheckMeta(run.detail)"
                        class="overflow-hidden rounded-xl border border-line-soft"
                      >
                        <div class="flex flex-wrap items-center gap-2 bg-slate-50/70 px-3 py-2">
                          <span
                            class="rounded-full border px-2 py-0.5 text-[10px] font-medium"
                            :class="selfCheckMeta(run.detail)?.className"
                          >
                            {{ selfCheckMeta(run.detail)?.label }}
                          </span>
                          <span class="text-[11px] font-medium text-slate-600">失败追问自检</span>
                          <span v-if="run.detail.self_check?.trigger" class="text-[10px] text-slate-400">
                            触发：{{ run.detail.self_check.trigger }}
                          </span>
                          <span
                            v-if="run.detail.self_check?.latency_ms != null"
                            class="ml-auto text-[10px] text-slate-400"
                          >
                            追问时延 {{ formatMs(run.detail.self_check.latency_ms) }}
                          </span>
                        </div>
                        <p
                          v-if="selfCheckBody(run.detail)"
                          class="whitespace-pre-wrap border-t border-line-soft px-3 py-2 text-[11px] leading-relaxed text-slate-600"
                        >
                          {{ selfCheckBody(run.detail) }}
                        </p>
                        <p
                          v-for="(note, index) in run.detail.self_check?.notes ?? []"
                          :key="index"
                          class="border-t border-line-soft px-3 py-1.5 text-[10px] text-amber-600"
                        >
                          {{ note }}
                        </p>
                        <div
                          v-if="run.detail.self_check?.status === 'DONE'"
                          class="border-t border-line-soft px-3 py-1.5"
                        >
                          <button
                            type="button"
                            class="text-[11px] font-medium text-indigo-600 transition hover:text-indigo-800"
                            @click="openTrace(run.detail.id, 'selfcheck')"
                          >
                            查看追问自检详情（Prompt / 请求响应）↗
                          </button>
                        </div>
                      </div>

                      <!-- 轮次摘要 -->
                      <div v-if="turnPreview(run.detail).length">
                        <div class="mb-1.5 flex items-center justify-between gap-2">
                          <p class="text-[10px] font-semibold uppercase tracking-wide text-slate-500">轮次摘要</p>
                          <p class="text-[10px] text-slate-400">
                            {{ run.detail.turns_used }} 轮
                            <template v-if="runTokens(run.detail)"> · {{ runTokens(run.detail) }}</template>
                          </p>
                        </div>
                        <div class="space-y-1.5">
                          <div
                            v-for="turn in turnPreview(run.detail)"
                            :key="turn.index"
                            class="overflow-hidden rounded-xl border border-line-soft"
                          >
                            <div class="flex items-start gap-2 border-b border-line-soft px-3 py-2 text-[11px] leading-relaxed">
                              <span class="w-10 shrink-0 text-[10px] font-medium text-slate-400">第 {{ turn.index }} 轮</span>
                              <p class="min-w-0 flex-1 text-slate-500">{{ turn.query }}</p>
                              <span
                                v-if="turn.isFirstError"
                                class="shrink-0 rounded-full bg-rose-50 px-1.5 py-0.5 text-[10px] font-medium text-rose-700 ring-1 ring-rose-200"
                              >
                                首次失守
                              </span>
                              <span
                                v-else-if="turn.checkpointPassed !== null"
                                class="shrink-0 rounded-full px-1.5 py-0.5 text-[10px] font-medium"
                                :class="turn.checkpointPassed ? 'bg-emerald-50 text-emerald-700' : 'bg-rose-50 text-rose-700'"
                              >
                                {{ turn.checkpointPassed ? '检查点 ✓' : '检查点 ✕' }}
                              </span>
                            </div>
                            <div class="flex gap-2 px-3 py-2 text-[11px] leading-relaxed">
                              <span class="w-10 shrink-0 text-[10px] font-medium text-indigo-600">Agent</span>
                              <p class="min-w-0 text-slate-700">{{ turn.answer || '—' }}</p>
                            </div>
                          </div>
                        </div>
                      </div>

                      <!-- 事实判定 -->
                      <div v-if="factRows(run.detail).length">
                        <p class="mb-1.5 text-[10px] font-semibold uppercase tracking-wide text-slate-500">
                          事实判定 · {{ factSummary(run.detail) }}
                        </p>
                        <div class="overflow-x-auto rounded-xl border border-line-soft">
                          <table class="table-shell min-w-[400px]">
                            <thead>
                              <tr>
                                <th class="th w-[26%]">事实</th>
                                <th class="th w-[28%]">期望</th>
                                <th class="th w-[28%]">实际</th>
                                <th class="th w-[18%]">结果</th>
                              </tr>
                            </thead>
                            <tbody>
                              <tr v-for="(fact, index) in factRows(run.detail)" :key="index">
                                <td class="td text-xs">{{ fact.label }}</td>
                                <td class="td text-xs text-slate-500">{{ fact.expected }}</td>
                                <td class="td text-xs text-slate-500">{{ fact.actual }}</td>
                                <td class="td">
                                  <span
                                    class="rounded-full px-1.5 py-0.5 text-[10px] font-medium"
                                    :class="fact.passed ? 'bg-emerald-50 text-emerald-700' : 'bg-rose-50 text-rose-700'"
                                  >
                                    {{ fact.passed ? '命中' : '未命中' }}
                                  </span>
                                </td>
                              </tr>
                            </tbody>
                          </table>
                        </div>
                      </div>

                      <!-- 裁判理由 -->
                      <div v-if="judgeReason(run.detail)">
                        <p class="mb-1.5 text-[10px] font-semibold uppercase tracking-wide text-slate-500">裁判理由</p>
                        <p class="rounded-xl border border-line-soft bg-canvas px-3 py-2 text-[11px] leading-relaxed text-slate-600">
                          {{ judgeReason(run.detail) }}
                        </p>
                      </div>

                      <p
                        v-if="run.detail.error_message"
                        class="rounded-xl bg-rose-50 px-3 py-2 text-[11px] leading-relaxed text-rose-700"
                      >
                        <span v-if="run.detail.error_kind" class="font-semibold">
                          {{ statusLabel(run.detail.error_kind) }} ·
                        </span>
                        {{ run.detail.error_message }}
                      </p>

                      <button
                        type="button"
                        class="text-[11px] font-medium text-indigo-600 transition hover:text-indigo-800"
                        @click="openTrace(run.detail.id)"
                      >
                        查看完整轨迹（SQL / 取数 / 裁判 CoT）↗
                      </button>
                    </div>
                  </article>
                </div>

                <div v-else class="px-4 py-3">
                  <EmptyState
                    compact
                    title="还没有试运行结果"
                    description="修改左侧表单后点击下方「试运行（不保存）」查看实时判分。"
                  />
                </div>
              </section>

              <p v-if="runError" class="rounded-xl bg-rose-50 px-3 py-2 text-[11px] text-rose-700">
                {{ runError }}
              </p>
      <div v-if="qaProxyResult || qaProxyError" class="rounded-xl border border-line bg-white p-3 text-[11px]">
        <div class="flex items-center justify-between">
          <p class="font-semibold text-ink">同域 QA 单条代理调试结果（已脱敏，不落库）<span v-if="selectedQaTarget" class="ml-1 font-mono text-[10px] text-slate-400">{{ selectedQaTarget.name }}</span></p>
          <button type="button" class="text-[10px] text-slate-400 hover:text-ink" @click="qaProxyResult = null; qaProxyError = ''">关闭</button>
        </div>
        <p v-if="qaProxyError" class="mt-1 text-rose-600">{{ qaProxyError }}</p>
        <pre v-if="qaProxyResult" class="mt-2 max-h-72 overflow-auto whitespace-pre-wrap break-all rounded-lg bg-canvas p-2 font-mono text-[10px] text-slate-700">{{ JSON.stringify(qaProxyResult, null, 2) }}</pre>
      </div>


              <div
                v-if="savedVersion"
                class="rounded-xl border border-emerald-200 bg-emerald-50/70 px-3 py-3"
              >
                <p class="flex items-center gap-1.5 text-xs font-semibold text-emerald-800">
                  <span class="grid h-4 w-4 place-items-center rounded-full bg-emerald-500 text-white">
                    <svg class="h-2.5 w-2.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                      <path d="m5 12 4 4L19 6" />
                    </svg>
                  </span>
                  已保存为 v{{ savedVersion }}
                </p>
                <p class="mt-1 text-[11px] leading-relaxed text-emerald-900/70">
                  本次试运行内容已固化为版本；如需继续流转，可直接评审或冻结。
                </p>
                <div class="mt-2 flex gap-2">
                  <button
                    v-if="canInProject('case:review') && canReview"
                    class="btn-ghost btn-xs flex-1 !border !border-emerald-200 !bg-white"
                    @click="goDetail('review')"
                  >
                    评审
                  </button>
                  <button
                    v-if="canInProject('case:freeze') && canFreeze"
                    class="btn-ghost btn-xs flex-1 !border !border-emerald-200 !bg-white"
                    @click="goDetail('freeze')"
                  >
                    冻结进数据集
                  </button>
                </div>
              </div>
            </aside>
          </div>
        </div>

        <!-- 固定底栏：独立占位不再遮挡上方表单与浮窗气泡 -->
        <div
          class="shrink-0 rounded-[20px] border border-line bg-white/95 p-3 shadow-tile backdrop-blur"
        >
          <div class="flex flex-wrap items-center gap-2.5">
            <div class="flex items-center gap-1.5 text-xs text-slate-600">
              <span
                class="h-1.5 w-1.5 rounded-full"
                :class="dirtyCount ? 'bg-amber-500' : 'bg-emerald-500'"
                aria-hidden="true"
              />
              {{ dirtyCount ? `${dirtyCount} 处未保存修改` : '与已保存版本一致' }}
            </div>

            <label class="flex items-center gap-1.5 text-xs text-slate-500">
              执行环境
              <select
                v-model="environmentId"
                class="input !h-8 !w-[180px] !py-0 text-xs leading-8"
                :title="selectedEnvironment?.name ?? '未绑定环境'"
              >
                <SelectButton />
                <option :value="null">未绑定</option>
                <option
                  v-for="env in environments"
                  :key="env.id"
                  :value="env.id"
                  :title="env.name"
                >
                  {{ env.name }}
                </option>
              </select>
            </label>

            <template v-if="qaDebugTargets.length">
              <label class="flex items-center gap-1.5 text-xs text-slate-500">
                QA 借用调试
                <select
                  v-model="qaProxyEnvId"
                  class="input !h-8 !w-[180px] !py-0 text-xs leading-8"
                  :title="selectedQaTarget?.name ?? '选择已开放借用调测的 QA 共享环境'"
                >
                  <SelectButton />
                  <option :value="null">未选择</option>
                  <option v-for="target in qaDebugTargets" :key="target.id" :value="target.id" :title="target.name">
                    {{ target.name }}
                  </option>
                </select>
              </label>
              <button
                type="button"
                class="btn btn-xs"
                :disabled="!qaProxyEnvId || qaProxyRunning || !item"
                title="受控代发单条调试请求并自动脱敏响应"
                @click="runQaProxyDebug"
              >
                {{ qaProxyRunning ? '代理调试中…' : '单条代理调试' }}
              </button>
            </template>
            <div v-else-if="workspace.currentProject?.stage === 'DEV'" class="text-[11px] text-slate-400" title="QA 共享环境开启「允许开发借用调测」后可选">
              QA 借用环境：暂无
            </div>

            <div class="flex h-8 items-center gap-2 rounded-xl border border-line bg-white px-2.5">
              <span class="text-xs text-slate-700">失败追问自检</span>
              <button
                type="button"
                role="switch"
                :aria-checked="selfCheck"
                class="relative h-4 w-7 rounded-full transition"
                :class="selfCheck ? 'bg-brand' : 'bg-slate-300'"
                title="裁决失败时在同一会话追问 Agent 自检原因"
                @click="selfCheck = !selfCheck"
              >
                <span
                  class="absolute top-0.5 h-3 w-3 rounded-full bg-white transition-all"
                  :class="selfCheck ? 'left-3.5' : 'left-0.5'"
                />
              </button>
            </div>

            <span class="flex-1" />

            <div class="flex items-center gap-2">
              <button class="btn-ghost" :disabled="saving || running" @click="goDetail()">
                放弃修改
              </button>
              <button
                v-if="canInProject('case:update')"
                class="btn-ghost"
                :disabled="saving || running"
                @click="saveVersion"
              >
                {{ saving ? '保存中…' : '保存为新版本' }}
              </button>
              <button
                v-if="canInProject('case:debug')"
                class="btn-primary"
                :disabled="saving || running"
                @click="tryRun"
              >
                {{
                  running
                    ? '试运行中…'
                    : selfCheck
                      ? '▶ 失败追问自检（不保存）'
                      : '▶ 试运行（不保存）'
                }}
              </button>
            </div>
          </div>
        </div>
      </div>
    </template>
  </div>
</template>
