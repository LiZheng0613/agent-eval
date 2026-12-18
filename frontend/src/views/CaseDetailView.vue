<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { api } from '../api'
import ActionMenu from '../components/ActionMenu.vue'
import type { ActionMenuItem } from '../components/ActionMenu.vue'
import BaseModal from '../components/BaseModal.vue'
import EmptyState from '../components/EmptyState.vue'
import PageHeader from '../components/PageHeader.vue'
import PaginationBar from '../components/PaginationBar.vue'
import StatusPill from '../components/StatusPill.vue'
import TestCaseDrawer from './components/TestCaseDrawer.vue'
import CaseRevisionPanel from './components/CaseRevisionPanel.vue'
import CaseTrendPanel from './components/CaseTrendPanel.vue'
import RunComparePanel from './components/RunComparePanel.vue'
import type {
  ApprovalPendingMapItem,
  CaseExecutionItem,
  CaseFieldDefinition,
  CaseFlowSubmitResult,
  CasePayload,
  CaseRevision,
  CaseTrend,
  Environment,
  FactAtom,
  ModelConfig,
  PromptListItem,
  TaskProgressEvent,
  TestCase,
  UpstreamDiffResult,
} from '../types'
import { useConfirm } from '../composables/useConfirm'
import { useTaskEventStream } from '../composables/useTaskEventStream'
import { errorMessage } from '../utils/errors'
import { readPageSize, savePageSize } from '../utils/pagination'
import { formatCustomFieldValue } from '../utils/caseWorkbench'
import { caseWorkbenchApi } from '../api/caseWorkbench'
import {
  caseTypeLabel,
  formatDateTime,
  formatMs,
  formatPercent,
  formatScore,
  safeJson,
  sourceLabel,
  statusLabel,
  truncate,
} from '../utils/format'
import { useAuthStore } from '../stores/auth'
import { useToastStore } from '../stores/toast'
import { useWorkspaceStore } from '../stores/workspace'
import { usePermissions } from '../composables/usePermissions'
import { isAbortError, useLatestRequest } from '../composables/useLatestRequest'

interface StatCard {
  label: string
  value: string
  hint: string
  warn?: boolean
}

interface InfoRow {
  label: string
  value: string
  mono?: boolean
}

const route = useRoute()
const router = useRouter()
const toast = useToastStore()
const { canInProject } = usePermissions()
const confirm = useConfirm()
const auth = useAuthStore()
const workspace = useWorkspaceStore()

const isDevProject = computed(() => workspace.currentProject?.stage === 'DEV')
const isQaProject = computed(() => workspace.currentProject?.stage === 'QA')
const canMarkGolden = computed(
  () => canInProject('case:tier_golden') || workspace.can('case:tier_golden'),
)
const canSubmitPromotion = computed(
  () => canInProject('case_flow:promote_submit') || workspace.can('case_flow:promote_submit'),
)
const canSubmitTransfer = computed(
  () => canInProject('case_flow:promote_submit') || workspace.can('case_flow:promote_submit'),
)
const canPullUpstream = computed(
  () => canInProject('case_flow:pull') || workspace.can('case_flow:pull'),
)

const upstreamDiffOpen = ref(false)
const upstreamDiffLoading = ref(false)
const upstreamDiff = ref<UpstreamDiffResult | null>(null)
const upstreamIgnoreReason = ref('')

const pendingFlow = ref<ApprovalPendingMapItem | null>(null)
const flowModalOpen = ref(false)
const flowDirection = ref<'DEV_TO_QA' | 'QA_TO_DEV'>('DEV_TO_QA')
const flowNote = ref('')
const flowTraceUid = ref('')
const flowSubmitting = ref(false)
const flowResultOpen = ref(false)
const flowResult = ref<CaseFlowSubmitResult | null>(null)

const caseId = computed(() => Number(route.params.id))

const item = ref<TestCase | null>(null)
const trend = ref<CaseTrend | null>(null)
const executions = ref<CaseExecutionItem[]>([])
const executionTotal = ref(0)
const executionPage = ref(1)
const EXECUTION_PAGE_SIZE_OPTIONS = [10, 20, 50]
const executionPageSize = ref(
  readPageSize('caseExecutions.pageSize', 20, EXECUTION_PAGE_SIZE_OPTIONS),
)
const executionLoading = ref(false)
const revisions = ref<CaseRevision[]>([])
const environments = ref<Environment[]>([])
const templates = ref<PromptListItem[]>([])
const models = ref<ModelConfig[]>([])
const fieldDefinitions = ref<CaseFieldDefinition[]>([])
const fieldsLoaded = ref(false)

const loading = ref(true)
const loadError = ref('')
const saving = ref(false)
// 刷新序号：快速切换用例时丢弃过期响应，避免旧数据覆盖新用例。
const detailLatest = useLatestRequest()
let lastLoadAt = 0

const drawerOpen = ref(false)
const copying = ref(false)
const revisionOpen = ref(false)
const trendOpen = ref(false)
const compareOpen = ref(false)

const reviewOpen = ref(false)
const reviewNote = ref('')
const reviewSubmitting = ref(false)
const freezeOpen = ref(false)
const freezeVersion = ref('v1')
const freezing = ref(false)

// 历史执行导出（趋势报表）
const historyIncludeSandbox = ref(false)
const historyExporting = ref(false)

const REVIEW_STATUS_META: Record<string, { label: string; className: string }> = {
  NOT_REQUIRED: { label: '无需评审', className: 'bg-slate-100 text-slate-600' },
  PENDING: { label: '待评审', className: 'bg-amber-50 text-amber-700' },
  APPROVED: { label: '已通过', className: 'bg-emerald-50 text-emerald-700' },
  REJECTED: { label: '已驳回', className: 'bg-rose-50 text-rose-700' },
}

const REVISION_META: Record<string, { label: string; className: string }> = {
  CREATE: { label: '创建', className: 'bg-emerald-50 text-emerald-700' },
  UPDATE: { label: '更新', className: 'bg-indigo-50 text-indigo-700' },
  IMPORT: { label: '导入', className: 'bg-sky-50 text-sky-700' },
  ROLLBACK: { label: '回滚', className: 'bg-amber-50 text-amber-700' },
}

const FACT_STATUS_META: Record<string, { label: string; className: string }> = {
  VERIFIED: { label: '已取证', className: 'bg-emerald-50 text-emerald-700' },
  WAIVED: { label: '已豁免', className: 'bg-slate-100 text-slate-600' },
  CONFLICT: { label: '口径冲突', className: 'bg-rose-50 text-rose-700' },
  NO_EVIDENCE: { label: '无证据', className: 'bg-rose-50 text-rose-700' },
  STALE: { label: '已过期', className: 'bg-amber-50 text-amber-700' },
  PENDING: { label: '待取证', className: 'bg-amber-50 text-amber-700' },
}

const INPUT_TYPE_LABELS: Record<string, string> = {
  CLEAR: '明确问题',
  UNDERSPECIFIED: '信息不足',
  AMBIGUOUS_REF: '指代不明',
  MULTI_INTENT: '多意图',
  VAGUE: '模糊表达',
  UNANSWERABLE: '不可回答',
  CONTRADICTORY: '前后矛盾',
  UNAUTHORIZED: '越权请求',
}

const RISK_LABELS: Record<string, string> = { LOW: '低', HIGH: '高' }

function reviewMeta(status?: string | null): { label: string; className: string } {
  return REVIEW_STATUS_META[status || 'NOT_REQUIRED'] ?? REVIEW_STATUS_META.NOT_REQUIRED
}

function revisionMeta(changeType?: string | null): { label: string; className: string } {
  return REVISION_META[changeType || 'UPDATE'] ?? REVISION_META.UPDATE
}

function factStatusMeta(status?: string | null): { label: string; className: string } {
  return FACT_STATUS_META[(status || 'PENDING').toUpperCase()] ?? FACT_STATUS_META.PENDING
}

function factValue(fact: FactAtom): string {
  if (fact.values?.length) return fact.values.join('、')
  if (fact.value === null || fact.value === undefined || fact.value === '') return '—'
  return `${fact.value}${fact.unit ? ` ${fact.unit}` : ''}`
}

function canReview(current: TestCase): boolean {
  return (
    current.grading_mode === 'ANSWER_CONTRACT' ||
    (!!current.review_status && current.review_status !== 'NOT_REQUIRED')
  )
}

const canFreeze = computed(
  () => item.value?.review_status === 'APPROVED',
)

const mustFacts = computed(() => item.value?.answer_envelope?.must ?? [])
const pendingFacts = computed(() =>
  mustFacts.value.filter((fact) => {
    const status = String(fact.verification_status ?? 'PENDING').toUpperCase()
    return status !== 'VERIFIED' && status !== 'WAIVED'
  }),
)
const verifiedCount = computed(() => mustFacts.value.length - pendingFacts.value.length)
const factProgress = computed(() =>
  mustFacts.value.length ? Math.round((verifiedCount.value / mustFacts.value.length) * 100) : 0,
)

const statCards = computed<StatCard[]>(() => [
  {
    label: '通过率',
    value: trend.value ? formatPercent(trend.value.pass_rate, 1) : '—',
    hint: `基于最近 ${trend.value?.points.length ?? 0} 次执行`,
    warn: false,
  },
  {
    label: '平均分',
    value: formatScore(trend.value?.avg_score),
    hint: item.value?.grading_mode === 'ANSWER_CONTRACT' ? '答案契约评分' : '4 维加权评分',
    warn: false,
  },
  {
    label: '平均耗时',
    value: formatMs(trend.value?.avg_latency_ms),
    hint: '端到端执行时延',
    warn: false,
  },
  {
    label: '执行次数',
    value: String(executionTotal.value),
    hint: trend.value?.flaky ? '稳定性：波动 / Flaky' : '稳定性：稳定',
    warn: !!trend.value?.flaky,
  },
])

const baseInfo = computed<InfoRow[]>(() => {
  const current = item.value
  if (!current) return []
  const customRows = fieldDefinitions.value
    .filter((field) => {
      const value = current.custom_fields?.[field.key]
      return (
        value !== undefined &&
        value !== null &&
        value !== '' &&
        !(Array.isArray(value) && !value.length)
      )
    })
    .map((field) => ({
      label: field.label,
      value: customFieldDisplay(current.custom_fields?.[field.key], field.options),
    }))
  return [
    { label: '用例编号', value: current.code, mono: true },
    { label: '用例类型', value: caseTypeLabel(current.case_type) },
    { label: '状态', value: statusLabel(current.status) },
    { label: '优先级', value: current.priority },
    { label: '负责人', value: current.owner || '—' },
    ...customRows,
    { label: '当前版本', value: `v${current.current_version}`, mono: true },
    { label: '创建', value: `${current.created_by || '—'} · ${formatDateTime(current.created_at)}` },
    { label: '最近更新', value: `${current.updated_by || '—'} · ${formatDateTime(current.updated_at)}` },
  ]
})

function customFieldDisplay(
  value: unknown,
  options?: CaseFieldDefinition['options'],
): string {
  return formatCustomFieldValue(value, options)
}

function modelName(id?: number | null): string {
  if (!id) return '—'
  const model = models.value.find((entry) => entry.id === id)
  return model ? model.name : `#${id}`
}

const runInfo = computed<InfoRow[]>(() => {
  const current = item.value
  if (!current) return []
  const simulatorVersion =
    current.simulator_template_version !== null && current.simulator_template_version !== undefined
      ? ` · v${current.simulator_template_version}`
      : ''
  const judgeVersion =
    current.judge_template_version !== null && current.judge_template_version !== undefined
      ? ` · v${current.judge_template_version}`
      : ''
  const judgeModels = (current.judge_model_ids ?? []).map((id) => modelName(id))
  return [
    { label: '执行环境', value: current.environment_name || '未绑定环境' },
    {
      label: '模拟器模板',
      value: `${current.simulator_template_name || '未指定'} · ${statusLabel(current.simulator_template_strategy)}${simulatorVersion}`,
    },
    { label: '模拟器模型', value: '全局唯一启用' },
    {
      label: '裁判模板',
      value: `${current.judge_template_name || '未指定'} · ${statusLabel(current.judge_template_strategy)}${judgeVersion}`,
    },
    { label: '裁判模型', value: judgeModels.length ? judgeModels.join('、') : '按角色默认' },
    { label: '裁判策略', value: statusLabel(current.judge_strategy) },
    {
      label: '提示词覆盖',
      value: current.prompt_overrides
        ? `${Object.keys(current.prompt_overrides).length} 项自定义`
        : '无',
    },
  ]
})

const gradingInfo = computed<InfoRow[]>(() => {
  const current = item.value
  if (!current) return []
  return [
    {
      label: '判分方式',
      value: current.grading_mode === 'ANSWER_CONTRACT' ? '答案契约' : '4 维评分',
    },
    {
      label: '通过阈值',
      value:
        current.pass_threshold === null || current.pass_threshold === undefined
          ? '按默认'
          : String(current.pass_threshold),
    },
    {
      label: '风险等级',
      value: RISK_LABELS[current.risk_level || 'LOW'] ?? current.risk_level ?? '—',
    },
    {
      label: '输入类型',
      value: current.input_type ? INPUT_TYPE_LABELS[current.input_type] ?? current.input_type : '—',
    },
    {
      label: '数据集版本',
      value: current.dataset_version || '未冻结',
      mono: !!current.dataset_version,
    },
    { label: '评审人', value: current.reviewed_by || '—' },
  ]
})

const recentRevisions = computed(() => revisions.value.slice(0, 6))
const executionPageCount = computed(() =>
  Math.max(1, Math.ceil(executionTotal.value / executionPageSize.value)),
)
const ACTIVE_EXECUTION_STATUSES = new Set(['QUEUED', 'PENDING', 'RUNNING'])
/** 当前页存在执行中的记录时，展示实时更新标识（列表由 WS 事件驱动刷新）。 */
const hasActiveExecution = computed(() =>
  executions.value.some((run) => ACTIVE_EXECUTION_STATUSES.has(run.status)),
)

const reviewActionLabel = computed(() => {
  if (item.value?.review_status === 'APPROVED') return '复审'
  if (item.value?.review_status === 'REJECTED') return '重新评审'
  return '评审'
})

const tierLabel = computed(() => {
  if (item.value?.case_tier === 'QA_GOLDEN') return '黄金集'
  if (item.value?.case_tier === 'QA_BASELINE') return '基准集'
  return '开发稿'
})

async function toggleGolden(): Promise<void> {
  if (!item.value) return
  const target = item.value.case_tier === 'QA_GOLDEN' ? 'QA_BASELINE' : 'QA_GOLDEN'
  try {
    item.value = await api.cases.setTier(item.value.id, target)
    toast.success(target === 'QA_GOLDEN' ? '已标记为黄金集' : '已恢复为基准集')
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

async function openUpstreamDiff(): Promise<void> {
  if (!item.value) return
  upstreamDiffOpen.value = true
  upstreamDiffLoading.value = true
  upstreamDiff.value = null
  upstreamIgnoreReason.value = ''
  try {
    upstreamDiff.value = await api.caseFlow.upstreamDiff(item.value.id)
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    upstreamDiffLoading.value = false
  }
}

async function ignoreUpstreamChange(): Promise<void> {
  if (!item.value) return
  try {
    await api.caseFlow.ignoreUpstream(item.value.id, upstreamIgnoreReason.value)
    toast.success('已标记保留本地调测稿，忽略本次上游版本更新')
    upstreamDiffOpen.value = false
    upstreamIgnoreReason.value = ''
    await refresh()
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

function isFlowEligible(direction: 'DEV_TO_QA' | 'QA_TO_DEV'): boolean {
  const current = item.value
  if (!current || pendingFlow.value) return false
  const st = String(current.status || 'ACTIVE').toUpperCase()
  return direction === 'DEV_TO_QA' ? st === 'ACTIVE' : st !== 'DISABLED'
}

function openFlowModal(direction: 'DEV_TO_QA' | 'QA_TO_DEV'): void {
  if (!item.value) return
  if (pendingFlow.value) {
    toast.info('当前用例已有在途或待处理流转单，请前往审批中心处理')
    return
  }
  if (!isFlowEligible(direction)) {
    toast.error(
      direction === 'DEV_TO_QA'
        ? '仅启用（ACTIVE）状态的 Dev 用例可提交到 QA'
        : '已停用（DISABLED）状态的 QA 用例不可下发',
    )
    return
  }
  flowDirection.value = direction
  flowNote.value = ''
  flowTraceUid.value = ''
  flowModalOpen.value = true
}

async function submitFlow(): Promise<void> {
  const current = item.value
  if (!current || flowSubmitting.value) return
  flowSubmitting.value = true
  const direction = flowDirection.value
  try {
    const payload = {
      source_case_ids: [current.id],
      note: flowNote.value.trim() || null,
      attached_trace_uid: flowTraceUid.value.trim() || null,
    }
    const results =
      direction === 'DEV_TO_QA'
        ? await api.caseFlow.submitPromotions(payload)
        : await api.caseFlow.submitTransfer(payload)
    flowModalOpen.value = false
    flowResult.value = results[0] ?? null
    if (flowResult.value) flowResultOpen.value = true
    await refresh()
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    flowSubmitting.value = false
  }
}

function openPendingFlow(): void {
  const flow = pendingFlow.value
  if (!flow) return
  if (flow.can_open === false) {
    toast.info(`该用例正由 ${flow.requested_by_name ?? '团队成员'} 发起流转审批，暂不可操作`)
    return
  }
  const isMine = !!auth.user?.username && flow.requested_by_name === auth.user.username
  void router.push({
    path: '/approvals',
    query: {
      category: 'CASE',
      box: isMine || flow.status !== 'PENDING' ? 'outgoing' : 'incoming',
      id: String(flow.id),
    },
  })
}

function hasCodeDuplicateIssue(res: CaseFlowSubmitResult | null): boolean {
  return (res?.gate_report?.gates ?? []).some(
    (gate) => !gate.passed && Boolean(gate.details?.code_duplicate),
  )
}

function pendingFlowLabel(flow: ApprovalPendingMapItem): string {
  if (flow.status === 'PENDING') {
    return flow.kind === 'CASE_TRANSFER' ? '下发审批中' : '晋级审批中'
  }
  if (flow.status === 'CHANGES_REQUESTED') return '流转退回修改'
  if (flow.status === 'STALE') return '流转源已漂移'
  return flow.status
}

async function loadOptions(): Promise<void> {
  fieldsLoaded.value = false
  let fieldRowsLoaded = false
  try {
    const [envPage, templatePage, modelPage, fieldRows] = await Promise.all([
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
    environments.value = envPage.items
    templates.value = templatePage.items
    models.value = modelPage.items
    fieldDefinitions.value = fieldRows
    fieldsLoaded.value = fieldRowsLoaded
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

async function refreshFromButton(): Promise<void> {
  await refresh()
  if (!loadError.value) toast.success('刷新成功')
}

async function refresh(): Promise<void> {
  if (!Number.isFinite(caseId.value) || caseId.value <= 0) {
    item.value = null
    loading.value = false
    loadError.value = '用例不存在或已删除'
    return
  }
  const run = detailLatest.begin()
  lastLoadAt = Date.now()
  loading.value = true
  loadError.value = ''
  try {
    // 四路数据都只依赖路由参数，并行发起（原先 get 之后的三个请求
    // 被不必要地串行挡了一跳）。
    const [detailResult, trendResult, executionResult, revisionResult, pendingResult] =
      await Promise.allSettled([
        api.cases.get(caseId.value, run.signal),
        api.cases.trend(caseId.value),
        api.cases.executions(caseId.value, {
          page: executionPage.value,
          page_size: executionPageSize.value,
        }),
        api.cases.revisions(caseId.value),
        api.approvals.pendingMap('test_case', [caseId.value], { includeActionable: true }),
      ])
    if (!run.isLatest()) return
    if (detailResult.status === 'rejected') throw detailResult.reason
    item.value = detailResult.value
    trend.value = trendResult.status === 'fulfilled' ? trendResult.value : null
    if (executionResult.status === 'fulfilled') {
      executions.value = executionResult.value.items
      executionTotal.value = executionResult.value.total
    } else {
      executions.value = []
      executionTotal.value = 0
    }
    revisions.value = revisionResult.status === 'fulfilled' ? revisionResult.value : []
    pendingFlow.value =
      pendingResult.status === 'fulfilled'
        ? (pendingResult.value.items?.[String(caseId.value)] ?? null)
        : null
    applyRouteAction()
  } catch (exc) {
    if (!run.isLatest() || isAbortError(exc)) return
    item.value = null
    executions.value = []
    revisions.value = []
    trend.value = null
    loadError.value = errorMessage(exc)
    toast.error(loadError.value)
  } finally {
    if (run.isLatest()) loading.value = false
  }
}

/**
 * 页头「更多操作」菜单：只保留刷新 / 编辑 / 调试工作台三个主按钮，
 * 其余低频操作（流转、复制、版本、评审、导出、删除等）统一收敛到这里。
 */
const caseMenuItems = computed<ActionMenuItem[]>(() => {
  const items: ActionMenuItem[] = []
  const current = item.value

  if (current && isDevProject.value && canPullUpstream.value && current.upstream_case_id) {
    items.push({
      key: 'upstream_diff',
      label: '对比 QA 变更',
      onSelect: openUpstreamDiff,
    })
  }

  if (current && isDevProject.value && canSubmitPromotion.value) {
    items.push({
      key: 'promotion',
      label: flowSubmitting.value ? '提交到 QA（提交中…）' : '提交到 QA',
      disabled: flowSubmitting.value || !isFlowEligible('DEV_TO_QA'),
      title: pendingFlow.value
        ? '当前用例已有在途或待处理流转单'
        : !isFlowEligible('DEV_TO_QA')
          ? '仅启用（ACTIVE）用例可提交到 QA'
          : '提交至 QA 团队审批（五道门禁）',
      onSelect: () => openFlowModal('DEV_TO_QA'),
    })
  }

  if (current && isQaProject.value && canSubmitTransfer.value) {
    items.push({
      key: 'transfer',
      label: flowSubmitting.value ? '下发到 DEV（提交中…）' : '下发到 DEV',
      disabled: flowSubmitting.value || !isFlowEligible('QA_TO_DEV'),
      title: pendingFlow.value
        ? '当前用例已有在途或待处理流转单'
        : !isFlowEligible('QA_TO_DEV')
          ? '已停用（DISABLED）用例不可下发'
          : '下发至 DEV 团队等待审批合入',
      onSelect: () => openFlowModal('QA_TO_DEV'),
    })
  }

  if (current && isQaProject.value && canMarkGolden.value) {
    items.push({
      key: 'golden',
      label: current.case_tier === 'QA_GOLDEN' ? '取消黄金集' : '设为黄金集',
      onSelect: () => void toggleGolden(),
    })
  }

  if (canInProject('case:create')) {
    items.push({
      key: 'copy',
      label: '复制',
      disabled: !current,
      onSelect: openCopy,
    })
  }

  items.push({
    key: 'revision',
    label: `版本历史（${revisions.value.length} 个）`,
    dividerBefore: items.length > 0,
    onSelect: () => (revisionOpen.value = true),
  })

  items.push(
    { key: 'trend', label: '历史趋势', onSelect: () => (trendOpen.value = true) },
    { key: 'compare', label: '运行对比', onSelect: () => (compareOpen.value = true) },
  )

  if (canInProject('case:review') && current && canReview(current)) {
    items.push({
      key: 'review',
      label: reviewActionLabel.value,
      onSelect: openReview,
    })
  }

  if (canInProject('case:freeze') && canFreeze.value) {
    items.push({
      key: 'freeze',
      label: '冻结进数据集',
      onSelect: openFreeze,
    })
  }

  if (canInProject('case:export')) {
    items.push({
      key: 'export',
      label: '导出 Excel',
      onSelect: () => void exportCase(),
    })
  }

  if (canInProject('case:delete')) {
    items.push({
      key: 'delete',
      label: '删除用例',
      danger: true,
      dividerBefore: true,
      onSelect: () => void removeCase(),
    })
  }

  return items
})

function openEdit(): void {
  if (!item.value) return
  copying.value = false
  drawerOpen.value = true
}

function openWorkbench(): void {
  if (!item.value) return
  void router.push({ name: 'case-debug', params: { id: String(item.value.id) } })
}

const DETAIL_PANEL_ACTIONS = ['review', 'freeze'] as const
type DetailPanelAction = (typeof DETAIL_PANEL_ACTIONS)[number]

/**
 * 列表行「更多」通过 `?action=` 跳转到本页并直接打开对应面板，
 * 保证列表与详情页的低频动作入口一致。
 */
function applyRouteAction(): void {
  const raw = route.query.action
  const action = typeof raw === 'string' ? raw : ''
  if (!DETAIL_PANEL_ACTIONS.includes(action as DetailPanelAction)) return
  if (!item.value) return
  const nextQuery = { ...route.query }
  delete nextQuery.action
  void router.replace({ query: nextQuery })
  if (action === 'review' && canInProject('case:review') && canReview(item.value)) openReview()
  else if (action === 'freeze' && canInProject('case:freeze') && canFreeze.value) openFreeze()
}

function openCopy(): void {
  if (!item.value) return
  copying.value = true
  drawerOpen.value = true
}

watch(drawerOpen, (open) => {
  if (!open) copying.value = false
})

async function submitCase(payload: CasePayload): Promise<void> {
  if (!item.value) return
  saving.value = true
  try {
    if (copying.value) {
      // 复制模式：所有内容来自源用例，走创建接口，成功后跳转到新用例。
      const created = await api.cases.create(payload)
      toast.success(`用例 ${created.code} 已创建`)
      drawerOpen.value = false
      copying.value = false
      void router.push({ name: 'case-detail', params: { id: String(created.id) } })
      return
    }
    const body: Partial<CasePayload> = { ...payload }
    body.code = undefined
    body.case_type = undefined
    const updated = await api.cases.update(item.value.id, body)
    toast.success(`用例 ${updated.code} 已更新至 v${updated.current_version}`)
    drawerOpen.value = false
    await refresh()
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    saving.value = false
  }
}

/** 执行记录中的追问自检状态标签 */
function selfCheckBadge(run: CaseExecutionItem): { label: string; className: string } {
  if (run.self_check_status === 'DONE') {
    return { label: '已追问', className: 'bg-emerald-50 text-emerald-700' }
  }
  if (run.self_check_status === 'ERROR') {
    return { label: '追问失败', className: 'bg-rose-50 text-rose-700' }
  }
  if (run.self_check_status === 'SKIPPED') {
    return {
      label: run.pass_flag ? '未触发（通过）' : '自检未触发',
      className: 'bg-slate-100 text-slate-500',
    }
  }
  return { label: run.self_check_status ?? '—', className: 'bg-slate-100 text-slate-500' }
}

function openReview(): void {
  if (!item.value) return
  reviewNote.value = ''
  reviewOpen.value = true
}

async function submitReview(targetStatus: 'APPROVED' | 'REJECTED' | 'PENDING'): Promise<void> {
  const current = item.value
  if (!current) return
  const note = reviewNote.value.trim()
  if (targetStatus === 'REJECTED' && !note) {
    toast.error('驳回必须填写原因，便于用例负责人整改与追溯')
    return
  }
  if (
    targetStatus === 'APPROVED' &&
    current.grading_mode === 'ANSWER_CONTRACT' &&
    pendingFacts.value.length > 0
  ) {
    toast.error(`仍有 ${pendingFacts.value.length} 条 Must 事实未取证，无法评审通过`)
    return
  }
  reviewSubmitting.value = true
  try {
    const updated = await api.cases.review(current.id, {
      review_status: targetStatus,
      note: note || undefined,
    })
    toast.success(
      targetStatus === 'APPROVED'
        ? `用例 ${updated.code} 评审通过`
        : targetStatus === 'REJECTED'
          ? `用例 ${updated.code} 已驳回`
          : `用例 ${updated.code} 已退回待评审`,
    )
    reviewOpen.value = false
    await refresh()
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    reviewSubmitting.value = false
  }
}

function openFreeze(): void {
  if (!item.value) return
  freezeVersion.value = item.value.dataset_version || 'v1'
  freezeOpen.value = true
}

async function submitFreeze(): Promise<void> {
  const current = item.value
  if (!current) return
  freezing.value = true
  try {
    const version = freezeVersion.value.trim() || 'v1'
    const updated = await api.cases.freeze(current.id, { dataset_version: version })
    toast.success(`用例 ${updated.code} 已冻结进数据集 ${updated.dataset_version || version}`)
    freezeOpen.value = false
    await refresh()
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    freezing.value = false
  }
}

async function removeCase(): Promise<void> {
  const current = item.value
  if (!current) return
  const ok = await confirm({
    title: '删除用例',
    message: `确定删除用例 ${current.code} 吗？`,
    detail: '删除为软删除，历史执行记录会保留；可在用例回收站中恢复。',
    confirmText: '删除',
    icon: 'trash',
  })
  if (!ok) return
  try {
    const result = await api.cases.remove(current.id)
    toast.success(result.message)
    await router.replace({ name: 'cases' })
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

async function exportCase(): Promise<void> {
  const current = item.value
  if (!current) return
  try {
    await api.cases.export({ ids: [current.id] })
    toast.success(`已导出用例 ${current.code}`)
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

async function exportHistory(format: 'xlsx' | 'jsonl'): Promise<void> {
  const current = item.value
  if (!current || historyExporting.value) return
  historyExporting.value = true
  try {
    const stamp = new Date().toISOString().slice(0, 19).replace(/[T:-]/g, '')
    await api.cases.exportHistory(current.id, `case_${current.code}_history_${stamp}.${format}`, {
      format,
      include_sandbox: historyIncludeSandbox.value,
    })
    toast.success(
      format === 'jsonl'
        ? '已导出历史执行完整数据（JSONL，无长度截断）'
        : '已导出历史执行趋势报表',
    )
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    historyExporting.value = false
  }
}

async function loadExecutions(silent = false): Promise<void> {
  if (!item.value) return
  lastLoadAt = Date.now()
  if (!silent) executionLoading.value = true
  try {
    const pageData = await api.cases.executions(item.value.id, {
      page: executionPage.value,
      page_size: executionPageSize.value,
    })
    executions.value = pageData.items
    executionTotal.value = pageData.total
  } catch (exc) {
    if (!silent) toast.error(errorMessage(exc))
  } finally {
    if (!silent) executionLoading.value = false
  }
}

// 历史记录由 WebSocket 事件驱动刷新：只处理当前用例的执行事件，并做节流。
let liveReloadTimer: number | null = null
let trendReloadTimer: number | null = null

/** 用例终态会影响通过率 / 平均分 / 稳定性，完成事件后同步刷新趋势卡片。 */
function scheduleTrendReload(): void {
  const currentId = item.value?.id
  if (!currentId || trendReloadTimer !== null) return
  trendReloadTimer = window.setTimeout(async () => {
    trendReloadTimer = null
    if (item.value?.id !== currentId) return
    try {
      trend.value = await api.cases.trend(currentId)
    } catch {
      // 趋势是增强信息，失败时保留旧数据，由手动刷新兜底
    }
  }, 700)
}

function applyExecutionEvent(event: TaskProgressEvent): void {
  if (!event || event.type === 'ping') return
  const execution = event.execution
  if (!execution || execution.case_id !== item.value?.id) return
  // 开始 / 完成都刷新历史列表；人工标记不影响趋势，只有终态执行才刷新趋势与通过率。
  if (event.type !== 'execution_annotation' && !['RUNNING', 'PENDING', 'QUEUED'].includes(execution.status)) {
    scheduleTrendReload()
  }
  if (liveReloadTimer !== null) return
  liveReloadTimer = window.setTimeout(() => {
    liveReloadTimer = null
    void loadExecutions(true)
  }, 600)
}

useTaskEventStream(applyExecutionEvent, {
  onOpen: () => {
    if (Date.now() - lastLoadAt <= 1200) return
    void loadExecutions(true)
    scheduleTrendReload()
  },
})

function changeExecutionPage(next: number): void {
  if (next < 1 || next > executionPageCount.value || next === executionPage.value) return
  executionPage.value = next
  void loadExecutions()
}

function changeExecutionPageSize(size: number): void {
  executionPageSize.value = size
  savePageSize('caseExecutions.pageSize', size)
  executionPage.value = 1
  void loadExecutions()
}

async function onTrendViewAll(): Promise<void> {
  trendOpen.value = false
  await nextTick()
  document.getElementById('case-executions')?.scrollIntoView({ behavior: 'smooth', block: 'start' })
}

function openTrace(executionId: number): void {
  trendOpen.value = false
  void router.push({
    name: 'trace',
    params: { id: String(executionId) },
    query: { execution: String(executionId), from: 'case' },
  })
}

async function onRevisionUpdated(): Promise<void> {
  await refresh()
}

watch(
  caseId,
  () => {
    executionPage.value = 1
    void refresh()
  },
  { immediate: true },
)

onMounted(() => {
  void loadOptions()
})

onBeforeUnmount(() => {
  if (liveReloadTimer !== null) {
    window.clearTimeout(liveReloadTimer)
    liveReloadTimer = null
  }
  if (trendReloadTimer !== null) {
    window.clearTimeout(trendReloadTimer)
    trendReloadTimer = null
  }
})
</script>

<template>
  <div class="space-y-4">
    <button
      class="inline-flex items-center gap-1 text-xs text-slate-500 transition hover:text-ink"
      @click="router.push({ name: 'cases' })"
    >
      <svg class="h-3.5 w-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
        <path stroke-linecap="round" stroke-linejoin="round" d="m15 18-6-6 6-6" />
      </svg>
      返回用例列表
    </button>

    <PageHeader :eyebrow="item ? `Assets · 用例详情 · ${item.code}` : 'Assets · 用例详情'">
      <template #title>
        <div class="mt-2 flex flex-wrap items-center gap-2">
          <h1 class="page-title">{{ item?.name || '用例详情' }}</h1>
          <StatusPill v-if="item" :status="item.status" size="sm" />
          <span
            v-if="item && item.review_status && item.review_status !== 'NOT_REQUIRED'"
            class="rounded-full px-2 py-0.5 text-[11px] font-medium"
            :class="reviewMeta(item.review_status).className"
            :title="item.reviewed_by ? `评审人：${item.reviewed_by}` : undefined"
          >
            {{ reviewMeta(item.review_status).label }}
          </span>
          <span
            v-if="item && isQaProject"
            class="rounded-full px-2 py-0.5 text-[11px] font-medium"
            :class="item.case_tier === 'QA_GOLDEN' ? 'bg-amber-50 text-amber-700' : 'bg-sky-50 text-sky-700'"
          >
            {{ tierLabel }}
          </span>
        </div>
      </template>

      <template #sub>
        <p class="page-sub">
          {{ item?.description || '用例详情、执行记录与版本变更一目了然。' }}
        </p>
        <div v-if="item?.tags?.length" class="mt-2 flex flex-wrap items-center gap-1.5">
          <span class="text-[11px] text-slate-500">标签</span>
          <span v-for="tag in item.tags" :key="tag" class="tag">{{ tag }}</span>
        </div>
      </template>

      <template #actions>
        <button class="btn-ghost" :disabled="!item" @click="refreshFromButton">刷新</button>
        <button
          v-if="canInProject('case:update')"
          class="btn-ghost"
          :disabled="!item"
          @click="openEdit"
        >
          编辑
        </button>
        <button
          v-if="canInProject('case:debug')"
          class="btn-primary"
          :disabled="!item"
          @click="openWorkbench"
        >
          调试工作台
        </button>
        <ActionMenu :items="caseMenuItems" label="更多操作" size="sm" />
      </template>
    </PageHeader>

    <div v-if="loading" class="card px-6 py-16 text-center text-sm text-slate-500">
      加载用例详情…
    </div>

    <div v-else-if="loadError || !item" class="card">
      <EmptyState
        title="用例不存在或已删除"
        :description="loadError || '请返回用例列表重新选择目标用例。'"
      >
        <button class="btn-primary btn-xs mt-2" @click="router.replace({ name: 'cases' })">
          返回用例列表
        </button>
      </EmptyState>
    </div>

    <template v-else>
      <div
        v-if="pendingFlow"
        class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-indigo-200 bg-indigo-50/70 px-4 py-2.5 text-xs text-indigo-900"
      >
        <div class="flex flex-wrap items-center gap-2">
          <span class="rounded-full bg-white px-2 py-0.5 font-medium text-indigo-700">
            {{ pendingFlowLabel(pendingFlow) }}
          </span>
          <span>{{ pendingFlow.title }}</span>
          <span v-if="pendingFlow.requested_by_name" class="text-indigo-700">
            （发起人：{{ pendingFlow.requested_by_name }}）
          </span>
        </div>
        <button
          v-if="pendingFlow.can_open !== false"
          class="btn-ghost btn-xs"
          @click="openPendingFlow"
        >
          前往审批单 #{{ pendingFlow.id }}
        </button>
      </div>

      <div class="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
        <div v-for="stat in statCards" :key="stat.label" class="card px-4 py-3">
          <p class="text-[11px] text-slate-500">{{ stat.label }}</p>
          <p class="mt-1 text-xl font-semibold leading-tight text-ink">{{ stat.value }}</p>
          <p class="mt-0.5 text-[11px]" :class="stat.warn ? 'text-amber-600' : 'text-slate-400'">
            {{ stat.hint }}
          </p>
        </div>
      </div>

      <div class="grid gap-4 xl:grid-cols-[minmax(0,1fr)_clamp(300px,22vw,400px)]">
        <div class="space-y-4">
          <!-- 用例内容 -->
          <section class="card">
            <header class="flex flex-wrap items-center justify-between gap-2 border-b border-line px-4 py-3">
              <div>
                <h2 class="panel-title">用例内容</h2>
                <p class="mt-0.5 text-[11px] text-slate-500">
                  {{ caseTypeLabel(item.case_type) }} · 当前版本 v{{ item.current_version }}
                </p>
              </div>
              <button
                v-if="canInProject('case:update')"
                class="btn-ghost btn-xs"
                @click="openEdit"
              >
                编辑内容
              </button>
            </header>

            <div class="space-y-4 px-4 py-4">
              <template v-if="item.case_type === 'SINGLE'">
                <div>
                  <p class="label">用户提问</p>
                  <p
                    class="mt-1 whitespace-pre-wrap rounded-xl border border-line-soft bg-canvas px-3 py-2 text-sm text-slate-800"
                  >
                    {{ item.query || '—' }}
                  </p>
                </div>
                <div>
                  <p class="label">期望答案</p>
                  <p
                    class="mt-1 whitespace-pre-wrap rounded-xl border border-line-soft bg-canvas px-3 py-2 text-sm text-slate-800"
                  >
                    {{ item.expected_answer || '—' }}
                  </p>
                </div>
                <details
                  v-if="item.expected_rules"
                  class="rounded-xl border border-line-soft bg-canvas"
                >
                  <summary
                    class="cursor-pointer list-none px-3 py-2 text-xs font-medium text-slate-600 [&::-webkit-details-marker]:hidden"
                  >
                    期望规则 JSON
                  </summary>
                  <pre
                    class="max-h-64 overflow-auto border-t border-line-soft px-3 py-2 text-[11px] leading-relaxed text-slate-700"
                  >{{ safeJson(item.expected_rules) }}</pre>
                </details>
              </template>

              <template v-else-if="item.case_type === 'STATIC_MULTI'">
                <div
                  v-for="(turn, index) in item.turns ?? []"
                  :key="index"
                  class="rounded-xl border border-line-soft bg-canvas px-3 py-3"
                >
                  <div class="flex flex-wrap items-center justify-between gap-2">
                    <span class="text-[11px] font-semibold uppercase tracking-wide text-slate-500">
                      第 {{ index + 1 }} 轮
                    </span>
                    <span v-if="turn.notes" class="text-[11px] text-slate-500">{{ turn.notes }}</span>
                  </div>
                  <p class="mt-2 whitespace-pre-wrap text-sm text-slate-800">{{ turn.query || '—' }}</p>
                  <p class="mt-2 text-[11px] text-slate-500">期望答案</p>
                  <p class="mt-0.5 whitespace-pre-wrap text-xs text-slate-700">
                    {{ turn.expected_answer || '—' }}
                  </p>
                  <pre
                    v-if="turn.expected_rules"
                    class="mt-2 max-h-48 overflow-auto rounded-lg border border-line-soft bg-white px-2.5 py-2 text-[11px] leading-relaxed text-slate-600"
                  >{{ safeJson(turn.expected_rules) }}</pre>
                </div>
                <EmptyState
                  v-if="!(item.turns ?? []).length"
                  compact
                  title="尚未配置轮次"
                  description="编辑用例补充静态多轮脚本。"
                />
              </template>

              <template v-else>
                <div class="grid gap-3 sm:grid-cols-2">
                  <div>
                    <p class="label">用户目标</p>
                    <p class="mt-1 whitespace-pre-wrap rounded-xl border border-line-soft bg-canvas px-3 py-2 text-sm text-slate-800">
                      {{ item.user_goal || '—' }}
                    </p>
                  </div>
                  <div>
                    <p class="label">初始提问</p>
                    <p class="mt-1 whitespace-pre-wrap rounded-xl border border-line-soft bg-canvas px-3 py-2 text-sm text-slate-800">
                      {{ item.initial_query || '—' }}
                    </p>
                  </div>
                </div>
                <div>
                  <p class="label">模拟用户人设</p>
                  <p class="mt-1 whitespace-pre-wrap rounded-xl border border-line-soft bg-canvas px-3 py-2 text-sm text-slate-800">
                    {{ item.persona_description || '—' }}
                  </p>
                </div>
                <div class="flex flex-wrap items-center gap-3 text-xs text-slate-500">
                  <span>最大轮次：<span class="font-mono text-slate-800">{{ item.max_turns }}</span></span>
                  <span>失败即停：<span class="text-slate-800">{{ item.fail_fast ? '是' : '否' }}</span></span>
                </div>
                <div v-if="(item.hidden_context ?? []).length">
                  <p class="label">隐藏上下文</p>
                  <div class="mt-1 space-y-2">
                    <div
                      v-for="entry in item.hidden_context ?? []"
                      :key="entry.key"
                      class="rounded-xl border border-line-soft bg-canvas px-3 py-2"
                    >
                      <p class="font-mono text-[11px] text-indigo-600">{{ entry.key }}</p>
                      <p class="mt-1 whitespace-pre-wrap text-xs text-slate-700">{{ entry.content }}</p>
                      <p v-if="entry.release_hint" class="mt-1 text-[10px] text-slate-500">
                        释放时机：{{ entry.release_hint }}
                      </p>
                    </div>
                  </div>
                </div>
                <details v-if="item.terminate_conditions" class="rounded-xl border border-line-soft bg-canvas">
                  <summary
                    class="cursor-pointer list-none px-3 py-2 text-xs font-medium text-slate-600 [&::-webkit-details-marker]:hidden"
                  >
                    终止条件 JSON
                  </summary>
                  <pre
                    class="max-h-64 overflow-auto border-t border-line-soft px-3 py-2 text-[11px] leading-relaxed text-slate-700"
                  >{{ safeJson(item.terminate_conditions) }}</pre>
                </details>
              </template>

              <!-- 答案契约事实 -->
              <div
                v-if="item.grading_mode === 'ANSWER_CONTRACT'"
                class="space-y-2 border-t border-line-soft pt-4"
              >
                <div class="flex flex-wrap items-center justify-between gap-2">
                  <h3 class="text-xs font-semibold text-slate-700">
                    Must 事实取证 {{ verifiedCount }} / {{ mustFacts.length }}
                  </h3>
                  <span
                    class="text-[11px]"
                    :class="pendingFacts.length ? 'text-amber-600' : 'text-emerald-600'"
                  >
                    {{ pendingFacts.length ? `${pendingFacts.length} 条待处理` : '全部已取证 / 豁免' }}
                  </span>
                </div>
                <div class="h-1.5 w-full overflow-hidden rounded-full bg-slate-100">
                  <div class="h-full rounded-full bg-brand transition-all" :style="{ width: `${factProgress}%` }" />
                </div>
                <div v-if="mustFacts.length" class="overflow-x-auto rounded-xl border border-line-soft">
                  <table class="table-shell">
                    <thead>
                      <tr>
                        <th class="th w-[38%]">事实</th>
                        <th class="th w-[40%]">取值</th>
                        <th class="th w-[22%]">取证状态</th>
                      </tr>
                    </thead>
                    <tbody>
                      <tr v-for="(fact, index) in mustFacts" :key="fact.id || index">
                        <td class="td text-xs">
                          <p class="font-medium text-slate-800">{{ fact.label || fact.id || '—' }}</p>
                          <p v-if="fact.time_scope" class="text-[10px] text-slate-500">
                            {{ fact.time_scope }}
                          </p>
                        </td>
                        <td class="td text-xs text-slate-600">{{ factValue(fact) }}</td>
                        <td class="td">
                          <span
                            class="rounded-full px-1.5 py-0.5 text-[10px] font-medium"
                            :class="factStatusMeta(fact.verification_status).className"
                          >
                            {{ factStatusMeta(fact.verification_status).label }}
                          </span>
                        </td>
                      </tr>
                    </tbody>
                  </table>
                </div>
                <EmptyState
                  v-else
                  compact
                  title="尚未配置 Must 事实"
                  description="答案契约用例需要至少一条 Must 事实。"
                />
                <details
                  v-if="item.response_contract"
                  class="rounded-xl border border-line-soft bg-canvas"
                >
                  <summary
                    class="cursor-pointer list-none px-3 py-2 text-xs font-medium text-slate-600 [&::-webkit-details-marker]:hidden"
                  >
                    响应契约 JSON
                  </summary>
                  <pre
                    class="max-h-64 overflow-auto border-t border-line-soft px-3 py-2 text-[11px] leading-relaxed text-slate-700"
                  >{{ safeJson(item.response_contract) }}</pre>
                </details>
              </div>
            </div>
          </section>

          <!-- 执行记录（页内分页查看全部） -->
          <section id="case-executions" class="card scroll-mt-20">
            <header class="flex flex-wrap items-center justify-between gap-2 border-b border-line px-4 py-3">
              <div>
                <h2 class="panel-title">执行记录</h2>
                <p class="mt-0.5 text-[11px] text-slate-500">
                  共 {{ executionTotal }} 次执行（含批量、调试与重跑）
                </p>
              </div>
              <div class="flex flex-wrap items-center gap-2">
                <span
                  v-if="hasActiveExecution"
                  class="inline-flex items-center gap-1 text-[11px] text-emerald-600"
                  title="有执行中的记录，进度由服务端实时推送"
                >
                  <span class="h-1.5 w-1.5 animate-pulse rounded-full bg-emerald-500" aria-hidden="true" />
                  执行中 · 实时推送
                </span>
                <label
                  class="inline-flex items-center gap-1 text-[11px] text-slate-500"
                  title="草稿试跑是调试实验，默认排除（与趋势口径一致）"
                >
                  <input
                    v-model="historyIncludeSandbox"
                    type="checkbox"
                    class="h-3.5 w-3.5 rounded-sm border-slate-300 bg-white"
                  />
                  含草稿试跑
                </label>
                <button
                  v-if="canInProject('execution:export') || canInProject('case:export')"
                  class="btn-ghost btn-xs"
                  :disabled="historyExporting || !executionTotal"
                  title="导出该用例全部历史执行的 Excel 趋势报表（概览 / 明细 / 口径说明）"
                  @click="exportHistory('xlsx')"
                >
                  导出趋势 Excel
                </button>
                <button
                  v-if="canInProject('execution:export') || canInProject('case:export')"
                  class="btn-ghost btn-xs"
                  :disabled="historyExporting || !executionTotal"
                  title="导出完整字段（轮次轨迹 / 裁决明细），不做任何截断，供程序消费"
                  @click="exportHistory('jsonl')"
                >
                  JSONL
                </button>
              </div>
            </header>
            <div v-if="executions.length" class="overflow-x-auto">
              <table class="table-shell min-w-[860px]">
                <thead>
                  <tr>
                    <th class="th w-[13%]">执行</th>
                    <th class="th w-[12%]">状态</th>
                    <th class="th w-[8%]">得分</th>
                    <th class="th w-[13%]">追问自检</th>
                    <th class="th w-[9%]">版本</th>
                    <th class="th w-[11%]">来源</th>
                    <th class="th w-[11%]">耗时</th>
                    <th class="th w-[23%]">开始时间</th>
                  </tr>
                </thead>
                <tbody>
                  <tr
                    v-for="run in executions"
                    :key="run.id"
                    class="cursor-pointer"
                    @click="openTrace(run.id)"
                  >
                    <td class="td">
                      <div class="flex items-center gap-1.5">
                        <button
                          type="button"
                          class="font-mono text-xs text-indigo-600 transition hover:text-indigo-800 hover:underline"
                          title="查看执行详情"
                          @click.stop="openTrace(run.id)"
                        >
                          #{{ run.id }}
                        </button>
                        <span
                          v-if="run.manual_issue_type || run.manual_root_cause || run.marked_at"
                          class="flex-none rounded-sm border border-amber-200 bg-amber-50 px-1 py-0.5 text-[9px] font-medium text-amber-700"
                          :title="run.manual_root_cause || '已人工标记'"
                        >
                          已标记
                        </span>
                      </div>
                      <p v-if="run.task_name" class="mt-0.5 truncate text-[11px] text-slate-500">
                        {{ truncate(run.task_name, 20) }}
                      </p>
                    </td>
                    <td class="td"><StatusPill :status="run.status" size="sm" /></td>
                    <td class="td text-xs font-medium text-slate-800">{{ formatScore(run.total_score) }}</td>
                    <td class="td">
                      <span
                        v-if="run.self_check_status"
                        class="inline-flex whitespace-nowrap rounded-full px-2 py-0.5 text-[11px] font-medium"
                        :class="selfCheckBadge(run).className"
                      >
                        {{ selfCheckBadge(run).label }}
                      </span>
                      <span v-else class="text-xs text-slate-300">—</span>
                    </td>
                    <td class="td font-mono text-xs text-slate-600">
                      v{{ run.case_version }}
                      <span v-if="run.source === 'SANDBOX'" class="ml-1 text-[10px] text-amber-600">草稿</span>
                    </td>
                    <td class="td text-xs text-slate-600">
                      <span
                        v-if="run.source === 'SANDBOX'"
                        class="inline-flex rounded-full border border-indigo-200 bg-indigo-50 px-1.5 py-0.5 text-[10px] font-medium text-indigo-700"
                      >
                        草稿试跑
                      </span>
                      <span v-else>{{ sourceLabel(run.source) }}</span>
                    </td>
                    <td class="td text-xs text-slate-600">{{ formatMs(run.latency_ms) }}</td>
                    <td class="td text-xs text-slate-500">{{ formatDateTime(run.started_at) }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
            <PaginationBar
              v-if="executionTotal > 0"
              :total="executionTotal"
              :page="executionPage"
              :page-size="executionPageSize"
              :page-size-options="EXECUTION_PAGE_SIZE_OPTIONS"
              :loading="executionLoading"
              unit="次执行"
              :show-summary="false"
              @update:page="changeExecutionPage"
              @update:page-size="changeExecutionPageSize"
            />
            <EmptyState
              v-if="executions.length === 0"
              compact
              title="还没有执行记录"
              description="点击右上角「调试工作台」试运行一次，结果会出现在这里。"
            />
          </section>

          <!-- 版本历史 -->
          <section class="card">
            <header class="flex flex-wrap items-center justify-between gap-2 border-b border-line px-4 py-3">
              <div>
                <h2 class="panel-title">版本历史</h2>
                <p class="mt-0.5 text-[11px] text-slate-500">
                  当前 v{{ item.current_version }}，共 {{ revisions.length }} 个版本
                </p>
              </div>
              <button
                v-if="canInProject('case:rollback')"
                class="btn-ghost btn-xs"
                @click="revisionOpen = true"
              >
                版本 Diff / 回滚
              </button>
            </header>
            <div v-if="recentRevisions.length" class="px-4 py-4">
              <div class="relative space-y-4 pl-4">
                <span class="absolute bottom-1 left-[3px] top-1 w-px bg-slate-200" aria-hidden="true" />
                <div v-for="revision in recentRevisions" :key="revision.id" class="relative">
                  <span
                    class="absolute -left-4 top-1.5 h-1.5 w-1.5 rounded-full"
                    :class="revision.change_type === 'ROLLBACK' ? 'bg-amber-500' : 'bg-brand'"
                  />
                  <div class="flex flex-wrap items-center gap-2">
                    <span class="font-mono text-xs font-semibold text-slate-800">v{{ revision.version }}</span>
                    <span
                      class="rounded-full px-1.5 py-0.5 text-[10px] font-medium"
                      :class="revisionMeta(revision.change_type).className"
                    >
                      {{ revisionMeta(revision.change_type).label }}
                    </span>
                    <span class="text-[11px] text-slate-500">{{ revision.operator }}</span>
                    <span class="ml-auto text-[11px] text-slate-400">{{ formatDateTime(revision.created_at) }}</span>
                  </div>
                  <p v-if="revision.summary" class="mt-1 text-[11px] text-slate-500">
                    {{ revision.summary }}
                  </p>
                </div>
              </div>
            </div>
            <EmptyState v-else compact title="还没有版本记录" />
          </section>
        </div>

        <div class="space-y-4">
          <section class="card">
            <header class="border-b border-line px-4 py-3">
              <h2 class="panel-title">基础信息</h2>
            </header>
            <dl class="divide-y divide-line-soft px-4">
              <div
                v-for="row in baseInfo"
                :key="row.label"
                class="flex items-start justify-between gap-3 py-2 text-xs"
              >
                <dt class="shrink-0 text-slate-500">{{ row.label }}</dt>
                <dd class="min-w-0 break-words text-right text-slate-800" :class="row.mono ? 'font-mono' : ''">
                  {{ row.value }}
                </dd>
              </div>
            </dl>
          </section>

          <section class="card">
            <header class="border-b border-line px-4 py-3">
              <h2 class="panel-title">执行与模型</h2>
            </header>
            <dl class="divide-y divide-line-soft px-4">
              <div
                v-for="row in runInfo"
                :key="row.label"
                class="flex items-start justify-between gap-3 py-2 text-xs"
              >
                <dt class="shrink-0 text-slate-500">{{ row.label }}</dt>
                <dd class="min-w-0 break-words text-right text-slate-800" :class="row.mono ? 'font-mono' : ''">
                  {{ row.value }}
                </dd>
              </div>
            </dl>
          </section>

          <section class="card">
            <header class="border-b border-line px-4 py-3">
              <h2 class="panel-title">评分与契约</h2>
            </header>
            <dl class="divide-y divide-line-soft px-4">
              <div
                v-for="row in gradingInfo"
                :key="row.label"
                class="flex items-start justify-between gap-3 py-2 text-xs"
              >
                <dt class="shrink-0 text-slate-500">{{ row.label }}</dt>
                <dd class="min-w-0 break-words text-right text-slate-800" :class="row.mono ? 'font-mono' : ''">
                  {{ row.value }}
                </dd>
              </div>
            </dl>
            <div
              v-if="(canInProject('case:review') && canReview(item)) || (canInProject('case:freeze') && canFreeze)"
              class="flex flex-wrap gap-2 border-t border-line px-4 py-3"
            >
              <button
                v-if="canInProject('case:review') && canReview(item)"
                class="btn-ghost btn-xs flex-1"
                @click="openReview"
              >
                {{ reviewActionLabel }}
              </button>
              <button
                v-if="canInProject('case:freeze') && canFreeze"
                class="btn-ghost btn-xs flex-1"
                @click="openFreeze"
              >
                冻结进数据集
              </button>
            </div>
          </section>
        </div>
      </div>
    </template>

    <!-- 评审 -->
    <BaseModal
      v-model="reviewOpen"
      title="用例评审"
      :subtitle="item ? `${item.code} · ${item.name}` : ''"
      width="sm"
    >
      <div v-if="item" class="space-y-4">
        <div class="flex flex-wrap items-center gap-2 text-[11px] text-slate-500">
          <span
            class="rounded-full px-1.5 py-0.5 font-medium"
            :class="reviewMeta(item.review_status).className"
          >
            {{ reviewMeta(item.review_status).label }}
          </span>
          <span>{{ item.grading_mode === 'ANSWER_CONTRACT' ? '答案契约' : '4 维评分' }}</span>
          <span v-if="item.reviewed_by">评审人：{{ item.reviewed_by }}</span>
        </div>

        <div class="space-y-2 rounded-xl border border-slate-200 bg-slate-50 p-3 text-xs">
          <template v-if="item.grading_mode === 'ANSWER_CONTRACT'">
            <p class="font-medium text-slate-700">
              Must 事实取证 {{ verifiedCount }} / {{ mustFacts.length }}
            </p>
            <p v-if="pendingFacts.length > 0" class="text-amber-700">
              未取证：{{ pendingFacts.map((fact) => fact.label || fact.id).join('、') }}
            </p>
            <p v-else class="text-emerald-700">全部 Must 事实已取证或已豁免，可通过评审。</p>
            <p class="text-slate-500">
              评审通过后才可冻结进数据集；修改事实值会自动退回待取证，并撤销评审结论。
            </p>
          </template>
          <p v-else class="text-slate-500">
            该用例为 4 维评分，不设事实取证闸门；评审结论仅用于变更留痕与审计。
          </p>
        </div>

        <label class="block space-y-1">
          <span class="text-[11px] text-slate-500">评审意见（驳回必填）</span>
          <textarea
            v-model="reviewNote"
            class="input"
            rows="3"
            maxlength="512"
            placeholder="如：Must 事实口径与账期不一致，请补充 2026-10 账单总额取证后再提交。"
          />
        </label>
      </div>
      <template #footer>
        <button class="btn-ghost" :disabled="reviewSubmitting" @click="reviewOpen = false">
          取消
        </button>
        <button
          v-if="item?.review_status === 'APPROVED'"
          class="btn-ghost"
          :disabled="reviewSubmitting"
          @click="submitReview('PENDING')"
        >
          撤回评审
        </button>
        <button
          v-else-if="item?.review_status === 'REJECTED'"
          class="btn-ghost"
          :disabled="reviewSubmitting"
          @click="submitReview('PENDING')"
        >
          重置为待评审
        </button>
        <button class="btn-danger" :disabled="reviewSubmitting" @click="submitReview('REJECTED')">
          驳回
        </button>
        <button class="btn-primary" :disabled="reviewSubmitting" @click="submitReview('APPROVED')">
          {{ reviewSubmitting ? '提交中…' : '审核通过' }}
        </button>
      </template>
    </BaseModal>

    <!-- 冻结 -->
    <BaseModal
      v-model="freezeOpen"
      title="冻结进数据集"
      :subtitle="item ? `${item.code} · ${item.name}` : ''"
      width="sm"
    >
      <div class="space-y-3">
        <p class="text-xs text-slate-500">
          冻结前需已完成评审通过，且 Must 事实全部「已取证」或「已豁免」。
        </p>
        <label class="space-y-1">
          <span class="text-[11px] text-slate-500">数据集版本</span>
          <input v-model="freezeVersion" class="input" placeholder="如 v1 / v2026-11" />
        </label>
      </div>
      <template #footer>
        <button class="btn-ghost" :disabled="freezing" @click="freezeOpen = false">取消</button>
        <button class="btn-primary" :disabled="freezing" @click="submitFreeze">
          {{ freezing ? '冻结中…' : '确认冻结' }}
        </button>
      </template>
    </BaseModal>

    <TestCaseDrawer
      v-model="drawerOpen"
      :case-data="copying ? null : item"
      :copy-from="copying ? item : null"
      :environments="environments"
      :templates="templates"
      :models="models"
      :fields="fieldDefinitions"
      :fields-loaded="fieldsLoaded"
      :saving="saving"
      @submit="submitCase"
    />

    <CaseRevisionPanel
      v-model="revisionOpen"
      :case-data="item"
      @updated="onRevisionUpdated"
    />

    <CaseTrendPanel
      v-model="trendOpen"
      :case-data="item"
      @select-execution="openTrace"
      @view-all="onTrendViewAll"
    />

    <RunComparePanel v-model="compareOpen" :case-data="item" />

    <BaseModal
      v-model="upstreamDiffOpen"
      title="上游字段级 Diff"
      :subtitle="upstreamDiff ? `QA 上游 v${upstreamDiff.upstream_version}` : ''"
      width="xl"
    >
      <div v-if="upstreamDiffLoading" class="py-10 text-center text-sm text-slate-500">
        正在比对上游版本…
      </div>
      <EmptyState
        v-else-if="!upstreamDiff || upstreamDiff.changes.length === 0"
        title="没有字段差异"
        description="本地用例已与 QA 最新版本一致。"
      />
      <div v-else class="max-h-[480px] overflow-auto rounded-xl border border-line">
        <table class="table-shell">
          <thead>
            <tr>
              <th class="th w-[20%]">字段</th>
              <th class="th w-[40%]">本地当前值</th>
              <th class="th w-[40%]">QA 最新值</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="change in upstreamDiff.changes" :key="change.path">
              <td class="td text-xs">
                <p class="font-medium text-slate-700">{{ change.label }}</p>
                <p class="font-mono text-[10px] text-slate-400">{{ change.path }}</p>
              </td>
              <td class="td whitespace-pre-wrap break-all text-xs text-rose-700">
                {{ change.old == null ? '—' : JSON.stringify(change.old, null, 2) }}
              </td>
              <td class="td whitespace-pre-wrap break-all text-xs text-emerald-700">
                {{ change.new == null ? '—' : JSON.stringify(change.new, null, 2) }}
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <template #footer>
        <button
          v-if="item && upstreamDiff && upstreamDiff.changes.length > 0 && canInProject('case:update')"
          class="btn-ghost mr-auto"
          @click="ignoreUpstreamChange"
        >
          忽略此版本
        </button>
        <input
          v-if="item && upstreamDiff && upstreamDiff.changes.length > 0 && canInProject('case:update')"
          v-model="upstreamIgnoreReason"
          class="input max-w-xs text-xs"
          maxlength="200"
          placeholder="忽略原因（可选，记入审计）"
        />
        <button class="btn-ghost" @click="upstreamDiffOpen = false">关闭</button>
        <span class="text-xs text-slate-500">如需覆盖本地用例，请由 QA 发起「下发到 DEV」。</span>
      </template>
    </BaseModal>

    <BaseModal
      v-model="flowModalOpen"
      :title="flowDirection === 'DEV_TO_QA' ? '提交用例到 QA 评审' : '下发用例到 DEV 团队'"
      :subtitle="
        flowDirection === 'DEV_TO_QA'
          ? '提交时立即运行五道门禁：契约完整性 / 模板规则 / 执行实证 / 血缘查重 / 跨资产私有依赖'
          : '提交时运行三道前置体检：契约与项目共享资产 / 目标对齐预检 / 血缘查重'
      "
      width="lg"
    >
      <div class="space-y-3">
        <div class="rounded-xl border border-indigo-200 bg-indigo-50 px-3 py-2 text-xs text-indigo-700">
          目标用例：<span class="font-mono font-semibold">{{ item?.code }}</span> · {{ item?.name }}
        </div>
        <div>
          <label class="label">流转说明（可选）</label>
          <textarea
            v-model="flowNote"
            class="input min-h-24"
            :placeholder="
              flowDirection === 'DEV_TO_QA'
                ? '说明本次提交到 QA 的业务背景、口径变更或联调结论'
                : '说明本次下发到 DEV 的背景、待修复问题或目标对齐要求'
            "
          />
        </div>
        <div>
          <label class="label">附带执行 Trace UID（可选）</label>
          <input
            v-model="flowTraceUid"
            class="input font-mono text-xs"
            maxlength="64"
            placeholder="填入执行记录的 trace_uid，审批人可受控查看脱敏详情"
          />
        </div>
      </div>
      <template #footer>
        <button class="btn-ghost" @click="flowModalOpen = false">取消</button>
        <button class="btn-primary" :disabled="flowSubmitting" @click="submitFlow">
          {{ flowSubmitting ? '门禁检查中…' : flowDirection === 'DEV_TO_QA' ? '确认提交' : '确认下发' }}
        </button>
      </template>
    </BaseModal>

    <BaseModal
      v-model="flowResultOpen"
      :title="flowResult?.direction === 'QA_TO_DEV' ? '三道前置体检结果' : '五道门禁体检结果'"
      subtitle="查看门禁通过状态与具体拦截原因"
      width="xl"
    >
      <div v-if="flowResult" class="space-y-3">
        <div
          class="rounded-xl border p-3"
          :class="flowResult.status === 'PENDING' ? 'border-emerald-200 bg-emerald-50/40' : 'border-rose-200 bg-rose-50/40'"
        >
          <div class="flex flex-wrap items-center gap-2">
            <span class="font-mono text-xs text-indigo-600">流转单 #{{ flowResult.id }}</span>
            <span
              class="rounded-full px-2 py-0.5 text-[11px] font-medium"
              :class="flowResult.status === 'PENDING' ? 'bg-emerald-100 text-emerald-700' : 'bg-rose-100 text-rose-700'"
            >
              {{ flowResult.status === 'PENDING' ? '已进入评审' : '门禁未通过' }}
            </span>
            <span class="text-[11px] text-slate-500">
              {{ flowResult.action_type === 'UPDATE' ? '更新既有用例' : '新建用例' }}
            </span>
            <button
              v-if="flowResult.status === 'PENDING'"
              class="btn-ghost btn-xs ml-auto"
              @click="flowResultOpen = false; router.push(`/approvals?category=CASE&box=outgoing&id=${flowResult.id}`)"
            >
              查看审批单
            </button>
            <button
              v-else-if="hasCodeDuplicateIssue(flowResult) && canInProject('case:create')"
              class="btn-ghost btn-xs ml-auto"
              @click="flowResultOpen = false; openCopy()"
            >
              复制为新用例
            </button>
          </div>
          <div class="mt-2 grid gap-2 sm:grid-cols-2">
            <div
              v-for="gate in flowResult.gate_report?.gates ?? []"
              :key="gate.key"
              class="rounded-lg border bg-white px-2.5 py-2 text-[11px]"
              :class="gate.passed ? 'border-emerald-200' : 'border-rose-200'"
            >
              <p class="font-medium" :class="gate.passed ? 'text-emerald-700' : 'text-rose-700'">
                Gate {{ gate.index }} · {{ gate.name }} · {{ gate.passed ? '通过' : '失败' }}
              </p>
              <ul v-if="gate.issues.length" class="mt-1 list-disc space-y-0.5 pl-4 text-rose-600">
                <li v-for="(issue, index) in gate.issues" :key="index">{{ issue }}</li>
              </ul>
              <ul v-if="gate.warnings?.length" class="mt-1 list-disc space-y-0.5 pl-4 text-amber-700">
                <li v-for="(warning, index) in gate.warnings" :key="index">{{ warning }}</li>
              </ul>
            </div>
          </div>
        </div>
      </div>
      <template #footer>
        <button class="btn-primary" @click="flowResultOpen = false">知道了</button>
      </template>
    </BaseModal>
  </div>
</template>

<style scoped>
details[open] > summary svg {
  transform: rotate(180deg);
}

.menu-item {
  display: flex;
  width: 100%;
  align-items: center;
  gap: 0.375rem;
  border-radius: 0.5rem;
  padding: 0.5rem 0.625rem;
  text-align: left;
  font-size: 0.75rem;
  line-height: 1rem;
  color: #475569;
  transition: background-color 0.15s ease, color 0.15s ease;
}

.menu-item:hover {
  background-color: #f8fafc;
  color: #0f172a;
}
</style>
