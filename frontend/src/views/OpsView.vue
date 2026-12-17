<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import PageHeader from '../components/PageHeader.vue'
import RowActions from '../components/RowActions.vue'
import type { RowActionItem } from '../components/RowActions.vue'
import BaseModal from '../components/BaseModal.vue'
import ScopeBadge from '../components/ScopeBadge.vue'
import ScopeSelect from '../components/ScopeSelect.vue'
import UserSearchSelect from '../components/UserSearchSelect.vue'
import { useConfirm } from '../composables/useConfirm'
import { api } from '../api'
import { errorMessage } from '../utils/errors'
import { onboardingApi } from '../api/onboarding'
import { formatDateTime } from '../utils/format'
import { useToastStore } from '../stores/toast'
import { useAuthStore } from '../stores/auth'
import { useWorkspaceStore } from '../stores/workspace'
import type {
  AssetScope,
  Caliber,
  CandidateSource,
  Capability,
  CaseCandidate,
  DataSource,
  DataSourceKind,
  DatasetStatItem,
  Environment,
  FactAtomView,
  FactStatItem,
  FactStatsOverview,
  FactVerificationStatus,
  GoldQuery,
  GraderEval,
  TestCase,
  WorkerInfo,
} from '../types'
import SelectButton from '../components/SelectButton.vue'
import { usePermissions } from '../composables/usePermissions'
import { isAbortError, useLatestRequest } from '../composables/useLatestRequest'

type TabKey =
  | 'workers'
  | 'stats'
  | 'facts'
  | 'candidates'
  | 'grader'
  | 'calibers'
  | 'sources'
  | 'capabilities'

/**
 * Tab 按作用域拆分：平台类只在 `/admin/ops`（平台运维）出现，项目类只在
 * `/p/:code/ops`（运营后台）出现，避免两个入口渲染出完全相同的页面。
 */
type TabScope = 'platform' | 'project'

const ALL_TABS: Array<{ value: TabKey; label: string; permission: string; scope: TabScope }> = [
  { value: 'workers', label: '平台运维与算力池', permission: '__ops_platform__', scope: 'platform' },
  { value: 'grader', label: '判分器自检', permission: 'grader:run', scope: 'platform' },
  { value: 'stats', label: '事实统计', permission: 'stats:read', scope: 'project' },
  { value: 'facts', label: '事实验收', permission: 'case:read', scope: 'project' },
  { value: 'candidates', label: '候选池', permission: 'candidate:read', scope: 'project' },
  { value: 'calibers', label: '业务口径', permission: 'caliber:read', scope: 'project' },
  { value: 'sources', label: '数据源', permission: 'capability:read', scope: 'project' },
  { value: 'capabilities', label: '取数能力', permission: 'capability:read', scope: 'project' },
]

const toast = useToastStore()
const workspace = useWorkspaceStore()
const auth = useAuthStore()
const { canInProject, canPlatform } = usePermissions()
const confirm = useConfirm()
const route = useRoute()
const router = useRouter()

/** `/admin/ops` 是平台级运维入口，只承载平台类 Tab；项目内 `/ops` 只承载项目类 Tab。 */
const isPlatformOps = computed(
  () => route.name === 'admin-ops' || route.path.startsWith('/admin/ops'),
)

const canReadPlatformOps = computed(
  () => auth.isAdmin || canPlatform('ops:workers:read') || canPlatform('ops:platform:read'),
)
const canManageDomain = computed(
  () =>
    auth.isAdmin ||
    Boolean(workspace.currentProject?.can_manage_domain) ||
    canInProject('domain:asset_write'),
)

const TABS = computed(() =>
  ALL_TABS.filter((item) => {
    if (item.scope === 'platform') {
      // 平台类 Tab 只在平台运维入口展示，且必须持平台权限（后端 /grader、/ops 均为平台鉴权）
      if (!isPlatformOps.value) return false
      if (item.permission === '__ops_platform__') return canReadPlatformOps.value
      return auth.isAdmin || canPlatform(item.permission)
    }
    // 项目类 Tab 只在项目内运营后台展示，且依赖当前项目与项目级权限
    if (isPlatformOps.value) return false
    return Boolean(workspace.currentProject) && canInProject(item.permission)
  }),
)

function resolveTab(value: unknown): TabKey {
  const key = String(value ?? '')
  const visible = TABS.value
  if (visible.some((item) => item.value === key)) return key as TabKey
  return visible[0]?.value ?? (isPlatformOps.value ? 'workers' : 'stats')
}

const tab = ref<TabKey>(resolveTab(route.query.tab))
const loading = ref(false)

const CANDIDATE_STATUS_META: Record<string, { label: string; className: string }> = {
  NEW: { label: '待分诊', className: 'bg-amber-50 text-amber-700' },
  TRIAGED: { label: '已分诊', className: 'bg-sky-50 text-sky-700' },
  PROMOTED: { label: '已转正', className: 'bg-emerald-50 text-emerald-700' },
  REJECTED: { label: '已拒绝', className: 'bg-rose-50 text-rose-700' },
}

function candidateMeta(status: string): { label: string; className: string } {
  return CANDIDATE_STATUS_META[status] ?? {
    label: status,
    className: 'bg-slate-100 text-slate-600',
  }
}

// 枚举中文映射：界面不直接暴露后端枚举值
const GRADING_MODE_LABELS: Record<string, string> = {
  LEGACY: '4 维评分',
  ANSWER_CONTRACT: '答案契约',
}
const REVIEW_STATUS_LABELS: Record<string, string> = {
  PENDING: '待评审',
  APPROVED: '已通过',
  REJECTED: '已驳回',
  NOT_REQUIRED: '无需评审',
}
const CANDIDATE_SOURCE_LABELS: Record<string, string> = {
  MANUAL: '手工录入',
  PRODUCTION: '生产日志',
  TRACE: '执行轨迹',
  LLM: '模型生成',
}
const CALIBER_SOURCE_LABELS: Record<string, string> = {
  BUSINESS_UI: '业务界面',
  BUSINESS_SYSTEM: '业务系统',
  CRM: 'CRM',
  DATA_WAREHOUSE: '数据仓库',
}
const DATA_SOURCE_KIND_LABELS: Record<string, string> = {
  CYPHER_TOOL: 'Cypher 执行器工具',
  SQL_DB: '只读 SQL',
  HTTP_API: '业务查询接口',
}
const PROBE_STATUS_LABELS: Record<string, string> = {
  OK: '正常',
  FAILED: '失败',
}
const CAPABILITY_STATUS_LABELS: Record<string, string> = {
  DRAFT: '草稿',
  CERTIFIED: '已认证',
  DEPRECATED: '已废弃',
}
const GOLD_ORIGIN_LABELS: Record<string, string> = {
  CAPABILITY: '能力模板',
  CAPABILITY_AUTO: '能力模板（自动）',
  AGENT_TRACE: '执行轨迹',
  UPLOAD: '批量上传',
  MANUAL: '手工录入',
}

function enumLabel(map: Record<string, string>, value: string | null | undefined): string {
  if (!value) return '—'
  return map[value] ?? value
}

function parseJsonObject(text: string): Record<string, unknown> | null {
  const trimmed = text.trim()
  if (!trimmed) return null
  const parsed = JSON.parse(trimmed) as unknown
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    throw new Error('必须是 JSON 对象')
  }
  return parsed as Record<string, unknown>
}

// ---------------------------------------------------------------- 统计
const overview = ref<FactStatsOverview | null>(null)
const factStats = ref<FactStatItem[]>([])
const datasets = ref<DatasetStatItem[]>([])

/** 统计时间窗：默认近 30 天（与后端 stats_default_window_days 一致），
 * 「全部」走 all_time 覆盖后端默认窗口。 */
const STATS_WINDOWS = [
  { value: '7', label: '近 7 天' },
  { value: '30', label: '近 30 天' },
  { value: '90', label: '近 90 天' },
  { value: 'all', label: '全部' },
] as const
type StatsWindowValue = (typeof STATS_WINDOWS)[number]['value']
const statsWindow = ref<StatsWindowValue>('30')

function statsQuery(): { since?: string; all_time?: boolean } {
  if (statsWindow.value === 'all') return { all_time: true }
  const days = Number(statsWindow.value)
  return { since: new Date(Date.now() - days * 86_400_000).toISOString() }
}

const statsLatest = useLatestRequest()

async function loadStats(): Promise<void> {
  const run = statsLatest.begin()
  const query = statsQuery()
  try {
    const [overviewData, factsData, datasetData] = await Promise.all([
      api.stats.overview(query, run.signal),
      api.stats.facts(query),
      api.stats.datasets(),
    ])
    if (!run.isLatest()) return
    overview.value = overviewData
    factStats.value = factsData
    datasets.value = datasetData
  } catch (exc) {
    // 被更新请求主动取消不是业务错误，交由最新请求负责渲染/报错
    if (!run.isLatest() || isAbortError(exc)) return
    throw exc
  }
}

watch(statsWindow, () => {
  void loadStats().catch((exc) => toast.error(errorMessage(exc)))
})

function factStatusMeta(status: string): { label: string; className: string } {
  return (
    FACT_STATUS_META[status] ?? {
      label: status || '未知',
      className: 'bg-slate-100 text-slate-600',
    }
  )
}

// ---------------------------------------------------------------- 事实验收
const factCases = ref<TestCase[]>([])
const factCaseId = ref<number | null>(null)
const factRows = ref<FactAtomView[]>([])

const FACT_SECTION_META: Record<string, { label: string; className: string }> = {
  must: { label: 'Must', className: 'bg-rose-50 text-rose-700' },
  may: { label: 'May', className: 'bg-sky-50 text-sky-700' },
  must_not: { label: 'MustNot', className: 'bg-slate-100 text-slate-600' },
}
const FACT_STATUS_META: Record<string, { label: string; className: string }> = {
  PENDING: { label: '待取证', className: 'bg-amber-50 text-amber-700' },
  VERIFIED: { label: '已取证', className: 'bg-emerald-50 text-emerald-700' },
  CONFLICT: { label: '存在冲突', className: 'bg-rose-50 text-rose-700' },
  NO_EVIDENCE: { label: '无证据', className: 'bg-orange-50 text-orange-700' },
  WAIVED: { label: '已豁免', className: 'bg-sky-50 text-sky-700' },
  STALE: { label: '已过期', className: 'bg-slate-100 text-slate-600' },
}

function factSectionMeta(section: string): { label: string; className: string } {
  return FACT_SECTION_META[section] ?? {
    label: section,
    className: 'bg-slate-100 text-slate-600',
  }
}

function factStatus(item: FactAtomView): FactVerificationStatus {
  return (item.verification_status ?? 'PENDING') as FactVerificationStatus
}

function factExpected(item: FactAtomView): string {
  if (item.values?.length) return item.values.join(' / ')
  if (item.keywords?.length) return item.keywords.join(' / ')
  if (item.value !== null && item.value !== undefined && item.value !== '') {
    return `${item.value}${item.unit ? ` ${item.unit}` : ''}`
  }
  return '—'
}

const pendingMustCount = computed(
  () =>
    factRows.value.filter(
      (item) =>
        item.section === 'must' && !['VERIFIED', 'WAIVED'].includes(factStatus(item)),
    ).length,
)

async function loadFactCases(): Promise<void> {
  const pageData = await api.cases.list({
    grading_mode: 'ANSWER_CONTRACT',
    page_size: 100,
  })
  factCases.value = pageData.items
  if (factCaseId.value === null && factCases.value.length) {
    factCaseId.value = factCases.value[0].id
  }
  if (
    factCaseId.value !== null &&
    !factCases.value.some((item) => item.id === factCaseId.value)
  ) {
    factCaseId.value = factCases.value[0]?.id ?? null
  }
  await loadCaseFacts()
}

async function refreshFactCases(): Promise<void> {
  try {
    await loadFactCases()
    toast.success('刷新成功')
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

const caseFactsLatest = useLatestRequest()

async function loadCaseFacts(): Promise<void> {
  const run = caseFactsLatest.begin()
  const targetId = factCaseId.value
  if (targetId === null) {
    factRows.value = []
    return
  }
  try {
    const rows = await api.cases.facts(targetId)
    if (!run.isLatest() || factCaseId.value !== targetId) return
    factRows.value = rows
  } catch (exc) {
    if (!run.isLatest() || isAbortError(exc)) return
    throw exc
  }
}

const factDialogOpen = ref(false)
const factAction = ref<'VERIFIED' | 'WAIVED' | 'PENDING'>('VERIFIED')
const factTarget = ref<FactAtomView | null>(null)
const factEvidence = ref('')
const factNote = ref('')

const FACT_ACTION_META: Record<
  'VERIFIED' | 'WAIVED' | 'PENDING',
  { title: string; hint: string; confirm: string }
> = {
  VERIFIED: {
    title: '登记事实取证',
    hint: '填写证据引用（可选，如 gold_query:12、capability:bill_order_detail）。',
    confirm: '确认取证',
  },
  WAIVED: {
    title: '豁免事实取证',
    hint: '豁免必须说明原因，便于后续复核与审计。',
    confirm: '确认豁免',
  },
  PENDING: {
    title: '退回待取证',
    hint: '退回后原取证结论会被清空；若用例已评审通过，将自动退回待评审。',
    confirm: '确认退回',
  },
}

function openFactDialog(
  item: FactAtomView,
  status: 'VERIFIED' | 'WAIVED' | 'PENDING',
): void {
  if (factCaseId.value === null || !item.id) return
  factTarget.value = item
  factAction.value = status
  factEvidence.value = item.evidence_ref ?? ''
  factNote.value = item.verification_note ?? ''
  factDialogOpen.value = true
}

async function submitFactDialog(): Promise<void> {
  const item = factTarget.value
  if (!item || !item.id || factCaseId.value === null) return
  const status = factAction.value
  if (status === 'WAIVED' && !factNote.value.trim()) {
    toast.error('豁免必须填写原因')
    return
  }

  loading.value = true
  try {
    await api.cases.verifyFact(factCaseId.value, String(item.id), {
      verification_status: status,
      evidence_ref: status === 'PENDING' ? null : factEvidence.value.trim() || null,
      note: factNote.value.trim() || null,
    })
    toast.success(
      status === 'VERIFIED'
        ? '事实已登记取证'
        : status === 'WAIVED'
          ? '事实已豁免'
          : '事实已退回待取证',
    )
    factDialogOpen.value = false
    await loadFactCases()
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    loading.value = false
  }
}

// ---------------------------------------------------------------- 候选池
const candidates = ref<CaseCandidate[]>([])
const candidateTotal = ref(0)
const candidateFilter = reactive({ status: '', source: '' })
const candidateForm = reactive({
  raw_question: '',
  source: 'MANUAL' as CandidateSource,
  note: '',
})

async function loadCandidates(): Promise<void> {
  const pageData = await api.candidates.list({
    status: candidateFilter.status || undefined,
    source: candidateFilter.source || undefined,
    page_size: 100,
  })
  candidates.value = pageData.items
  candidateTotal.value = pageData.total
}

async function createCandidate(): Promise<void> {
  if (!candidateForm.raw_question.trim()) {
    toast.error('请填写候选问题')
    return
  }
  loading.value = true
  try {
    await api.candidates.create({
      raw_question: candidateForm.raw_question.trim(),
      source: candidateForm.source,
      note: candidateForm.note.trim() || null,
    })
    toast.success('候选已登记')
    candidateForm.raw_question = ''
    candidateForm.note = ''
    await loadCandidates()
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    loading.value = false
  }
}

async function promoteCandidate(item: CaseCandidate): Promise<void> {
  loading.value = true
  try {
    const result = await api.candidates.promote(item.id)
    toast.success(`已转正为用例 ${result.case_code}`)
    await loadCandidates()
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    loading.value = false
  }
}

async function transferCandidateToDev(item: CaseCandidate): Promise<void> {
  loading.value = true
  try {
    await api.caseFlow.transferCandidate(item.id)
    toast.success('已转交开发审批，请到用例流转工作台查看')
    await loadCandidates()
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    loading.value = false
  }
}

async function triageCandidate(item: CaseCandidate): Promise<void> {
  loading.value = true
  try {
    await api.candidates.update(item.id, { status: 'TRIAGED' })
    toast.success('候选已标记为已分诊')
    await loadCandidates()
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    loading.value = false
  }
}

async function rejectCandidate(item: CaseCandidate): Promise<void> {
  const quoted = item.raw_question.slice(0, 40)
  const ok = await confirm({
    title: '拒绝候选',
    message: `确定拒绝候选「${quoted}」吗？`,
    detail: '拒绝后该候选不会再进入转正流程。',
    confirmText: '拒绝',
    tone: 'warning',
  })
  if (!ok) return
  loading.value = true
  try {
    await api.candidates.reject(item.id)
    toast.success('候选已拒绝')
    await loadCandidates()
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    loading.value = false
  }
}

// ---------------------------------------------------------------- 判分器自检
const evals = ref<GraderEval[]>([])
const lastEval = ref<GraderEval | null>(null)
const graderMutants = ref<Array<Record<string, unknown>>>([])

async function loadEvals(): Promise<void> {
  const [pageData, mutants] = await Promise.all([
    api.grader.evals({ page_size: 50 }),
    api.grader.mutants().catch(() => []),
  ])
  evals.value = pageData.items
  graderMutants.value = Array.isArray(mutants) ? (mutants as unknown as Array<Record<string, unknown>>) : []
}

async function runEvals(): Promise<void> {
  loading.value = true
  try {
    const result = await api.grader.runEvals()
    lastEval.value = result
    toast.success(
      result.false_kills === 0 && result.detected === result.total
        ? `自检通过：${result.detected}/${result.total} 变异全部识别`
        : `自检异常：识别 ${result.detected}/${result.total}，误杀 ${result.false_kills}`,
    )
    await loadEvals()
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    loading.value = false
  }
}

// ---------------------------------------------------------------- 业务口径
const calibers = ref<Caliber[]>([])
const editingCaliberId = ref<number | null>(null)
const caliberForm = reactive({
  key: '',
  name: '',
  definition: '',
  canonical_source: 'BUSINESS_UI',
  owner: '',
  scope: 'STAGE' as AssetScope,
})

async function loadCalibers(): Promise<void> {
  const pageData = await api.calibers.list({ page_size: 100 })
  calibers.value = pageData.items
  await loadPendingAssetMap('calibers', pageData.items.map((item) => item.id))
}

function resetCaliberForm(): void {
  editingCaliberId.value = null
  caliberForm.key = ''
  caliberForm.name = ''
  caliberForm.definition = ''
  caliberForm.canonical_source = 'BUSINESS_UI'
  caliberForm.owner = ''
  caliberForm.scope = 'STAGE'
}

function startEditCaliber(item: Caliber): void {
  editingCaliberId.value = item.id
  caliberForm.key = item.key
  caliberForm.name = item.name
  caliberForm.definition = item.definition ?? ''
  caliberForm.canonical_source = item.canonical_source
  caliberForm.owner = item.owner ?? ''
  caliberForm.scope = item.scope_type
}

async function submitCaliber(): Promise<void> {
  if (!editingCaliberId.value && !caliberForm.key.trim()) {
    toast.error('请填写口径键')
    return
  }
  if (!caliberForm.name.trim()) {
    toast.error('请填写口径名称')
    return
  }
  loading.value = true
  try {
    if (editingCaliberId.value) {
      await api.calibers.update(editingCaliberId.value, {
        name: caliberForm.name.trim(),
        definition: caliberForm.definition.trim() || null,
        canonical_source: caliberForm.canonical_source,
        owner: caliberForm.owner.trim() || null,
        scope: caliberForm.scope,
      })
      toast.success('口径已更新')
    } else {
      await api.calibers.create({
        key: caliberForm.key.trim(),
        name: caliberForm.name.trim(),
        definition: caliberForm.definition.trim() || null,
        canonical_source: caliberForm.canonical_source,
        owner: caliberForm.owner.trim() || null,
        scope: caliberForm.scope,
      })
      toast.success('口径已新增')
    }
    resetCaliberForm()
    await loadCalibers()
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    loading.value = false
  }
}

// ---- ARCH-001 §4.2：全 L2 资产统一协作入口（业务口径 / 数据源 / 取数能力）----
type AssetKind = 'calibers' | 'data-sources' | 'capabilities'
const assetBusy = ref<number | null>(null)
const pendingAssetIds = reactive<Record<string, Record<number, boolean>>>({
  calibers: {},
  capabilities: {},
})

async function loadPendingAssetMap(kind: AssetKind, ids: number[]): Promise<void> {
  if (kind === 'data-sources' || !ids.length) return
  const resourceType = kind === 'calibers' ? 'caliber' : 'capability'
  try {
    const data = await api.approvals.pendingMap(resourceType, ids)
    const next: Record<number, boolean> = {}
    for (const key of Object.keys(data.items)) next[Number(key)] = true
    pendingAssetIds[kind] = next
  } catch {
    pendingAssetIds[kind] = {}
  }
}

function isAssetPending(kind: AssetKind, id: number): boolean {
  return Boolean(pendingAssetIds[kind]?.[id])
}

/** 每类资产的写权限码（申请发布等协作入口必须显式校验写权限） */
const ASSET_WRITE_PERM: Record<AssetKind, string> = {
  calibers: 'caliber:write',
  'data-sources': 'capability:write',
  capabilities: 'capability:write',
}

/** 协作操作后按资源类型刷新对应列表（不再硬编码 loadCalibers） */
async function reloadAssetKind(kind: AssetKind): Promise<void> {
  if (kind === 'calibers') await loadCalibers()
  else if (kind === 'data-sources') await loadSources()
  else await loadCapabilities()
}

async function assetFork(kind: AssetKind, item: { id: number; name: string }): Promise<void> {
  assetBusy.value = item.id
  try {
    await onboardingApi.assets.fork(kind, item.id, {})
    toast.success('已复制到本团队独立使用（密钥与地址不会随副本带出）')
    await reloadAssetKind(kind)
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    assetBusy.value = null
  }
}

async function assetPublish(kind: AssetKind, item: { id: number; name: string }): Promise<void> {
  if (
    !(await confirm({
      title: '共享到项目',
      message: `确认将「${item.name}」共享给当前项目（DEV/QA 团队共用）？`,
      detail: '覆盖更新会保留目标既有密钥；缺密模型 / 底座默认停用。若存在在途申请，将自动完结并通知申请人。',
      confirmText: '确认共享',
    }))
  ) {
    return
  }
  assetBusy.value = item.id
  try {
    await onboardingApi.assets.publish(kind, item.id, true)
    toast.success('已共享到项目（版本递增，不覆写历史）')
    await reloadAssetKind(kind)
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    assetBusy.value = null
  }
}

async function assetRequestPublish(kind: AssetKind, item: { id: number; name: string }): Promise<void> {
  // 申请共享同样属于写操作：无对应资产写权限的成员不得发起
  if (!canInProject(ASSET_WRITE_PERM[kind])) {
    toast.error(`申请共享需要 ${ASSET_WRITE_PERM[kind]} 权限`)
    return
  }
  if (
    !(await confirm({
      title: '申请项目共享',
      message: `确认提交「${item.name}」的项目共享申请？`,
      detail: '审批通过前不会改变线上共享资产；可在审批中心撤回。',
      confirmText: '提交申请',
    }))
  ) {
    return
  }
  try {
    await onboardingApi.assets.requestPublish(kind, item.id)
    toast.success('已提交项目共享审批申请')
    await reloadAssetKind(kind)
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

async function assetImpact(kind: AssetKind, item: { id: number; name: string }): Promise<void> {
  try {
    const impact = await onboardingApi.assets.impact(kind, item.id)
    toast.info(`跨团队引用：DEV ${impact.dev_cases} 条 · QA ${impact.qa_cases} 条（其中黄金集 ${impact.qa_golden_cases} 条）`)
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

async function assetSyncUpstream(kind: AssetKind, item: { id: number; name: string }): Promise<void> {
  assetBusy.value = item.id
  try {
    const result = (await onboardingApi.assets.syncUpstream(kind, item.id)) as { changed_fields?: string[] }
    toast.success(`已同步共享源更新：${(result.changed_fields ?? []).length} 个字段变更`)
    await reloadAssetKind(kind)
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    assetBusy.value = null
  }
}

async function assetPromote(kind: AssetKind, item: { id: number; name: string }): Promise<void> {
  if (
    !(await confirm({
      title: '共享到平台',
      message: `确认将「${item.name}」共享到平台？`,
      detail: '仅系统管理员可直接执行；源密钥会被剥离，缺密时默认停用。',
      confirmText: '确认共享',
    }))
  ) {
    return
  }
  try {
    await onboardingApi.assets.promotePlatform(kind, item.id)
    toast.success('已共享到平台')
    await reloadAssetKind(kind)
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

async function assetDeprecate(kind: AssetKind, item: { id: number; name: string }): Promise<void> {
  try {
    await onboardingApi.assets.deprecate(kind, item.id)
    toast.success('已下线停用（既有历史引用不受影响）')
    await reloadAssetKind(kind)
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

function upstreamBadge(item: { upstream_updated?: boolean; upstream_version?: number | null; forked_from_version?: number | null }): string {
  return item.upstream_updated ? `共享源已更新至 v${item.upstream_version}（本地 v${item.forked_from_version ?? 1}）` : ''
}

async function removeCaliber(item: Caliber): Promise<void> {
  const ok = await confirm({
    title: '删除口径',
    message: `确定删除口径 ${item.key} 吗？`,
    confirmText: '删除',
    icon: 'trash',
  })
  if (!ok) return
  loading.value = true
  try {
    await api.calibers.remove(item.id)
    toast.success('口径已删除')
    await loadCalibers()
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    loading.value = false
  }
}

// ---------------------------------------------------------------- 数据源
const sources = ref<DataSource[]>([])
const probeEnvironmentId = ref<number | null>(null)
const probeEnvironments = ref<Environment[]>([])
const editingSourceId = ref<number | null>(null)
const sourceForm = reactive({
  code: '',
  name: '',
  kind: 'CYPHER_TOOL' as DataSourceKind,
  endpoint_url: '',
  description: '',
  authText: '',
  timeout_seconds: 10,
  max_rows: 200,
  scope: 'STAGE' as AssetScope,
})

async function loadSources(): Promise<void> {
  // 加载全部数据源（含已停用），确保停用后可在界面重新启用
  const pageData = await api.dataSources.list({ page_size: 100 })
  sources.value = pageData.items
}

function resetSourceForm(): void {
  editingSourceId.value = null
  sourceForm.code = ''
  sourceForm.name = ''
  sourceForm.kind = 'CYPHER_TOOL'
  sourceForm.endpoint_url = ''
  sourceForm.description = ''
  sourceForm.authText = ''
  sourceForm.timeout_seconds = 10
  sourceForm.max_rows = 200
  sourceForm.scope = 'STAGE'
}

function startEditSource(item: DataSource): void {
  editingSourceId.value = item.id
  sourceForm.code = item.code
  sourceForm.name = item.name
  sourceForm.kind = item.kind as DataSourceKind
  sourceForm.endpoint_url = item.endpoint_url ?? ''
  sourceForm.description = item.description ?? ''
  sourceForm.authText = item.auth_config
    ? JSON.stringify(item.auth_config, null, 2)
    : ''
  sourceForm.timeout_seconds = item.timeout_seconds
  sourceForm.max_rows = item.max_rows
  sourceForm.scope = item.scope_type
}

async function submitSource(): Promise<void> {
  if (!editingSourceId.value && !sourceForm.code.trim()) {
    toast.error('请填写数据源编码')
    return
  }
  if (!sourceForm.name.trim()) {
    toast.error('请填写数据源名称')
    return
  }
  loading.value = true
  try {
    const authConfig = sourceForm.authText.trim()
      ? parseJsonObject(sourceForm.authText)
      : undefined
    const base = {
      name: sourceForm.name.trim(),
      kind: sourceForm.kind,
      endpoint_url: sourceForm.endpoint_url.trim() || null,
      description: sourceForm.description.trim() || null,
      timeout_seconds: sourceForm.timeout_seconds,
      max_rows: sourceForm.max_rows,
      scope: sourceForm.scope,
      ...(authConfig !== undefined ? { auth_config: authConfig } : {}),
    }
    if (editingSourceId.value) {
      await api.dataSources.update(editingSourceId.value, base)
      toast.success('数据源已更新')
    } else {
      await api.dataSources.create({ ...base, code: sourceForm.code.trim() })
      toast.success('数据源已新增')
    }
    resetSourceForm()
    await loadSources()
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    loading.value = false
  }
}

async function probeSource(item: DataSource): Promise<void> {
  loading.value = true
  try {
    const result = await api.dataSources.probe(item.id, {
      environment_id: probeEnvironmentId.value,
    })
    if (result.ok) toast.success(`探活成功：${result.latency_ms ?? '—'} ms`)
    else toast.error(`探活失败：${result.message}`)
    await loadSources()
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    loading.value = false
  }
}

async function loadProbeEnvironments(): Promise<void> {
  try {
    const page = await api.environments.list({ is_active: true, page_size: 200 })
    probeEnvironments.value = page.items
  } catch {
    probeEnvironments.value = []
  }
}

async function toggleSource(item: DataSource): Promise<void> {
  const next = !item.is_active
  if (!next) {
    const ok = await confirm({
      title: '停用数据源',
      message: `确定停用数据源 ${item.code} 吗？`,
      detail: '停用后依赖该数据源的取数能力将无法执行。',
      confirmText: '停用',
      tone: 'warning',
    })
    if (!ok) return
  }
  loading.value = true
  try {
    await api.dataSources.update(item.id, { is_active: next })
    toast.success(next ? '数据源已启用' : '数据源已停用')
    if (editingSourceId.value === item.id && !next) resetSourceForm()
    await loadSources()
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    loading.value = false
  }
}

async function removeSource(item: DataSource): Promise<void> {
  const ok = await confirm({
    title: '删除数据源',
    message: `确定删除数据源 ${item.code} 吗？`,
    detail: '若仍被取数能力引用将无法删除。',
    confirmText: '确认删除',
    icon: 'trash',
  })
  if (!ok) return
  loading.value = true
  try {
    await api.dataSources.remove(item.id)
    toast.success('数据源已删除')
    if (editingSourceId.value === item.id) resetSourceForm()
    await loadSources()
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    loading.value = false
  }
}

// ---------------------------------------------------------------- 取数能力
const capabilities = ref<Capability[]>([])
const showInactiveCapabilities = ref(false)
const editingCapabilityId = ref<number | null>(null)
const capabilityForm = reactive({
  key: '',
  name: '',
  description: '',
  source_id: null as number | null,
  query_text: '',
  param_binding: '',
  scope: 'STAGE' as AssetScope,
})
const evidenceForm = reactive({
  capability_id: null as number | null,
  case_id: null as number | null,
  environment_id: null as number | null,
  paramsText: '{}',
  factIdsText: '',
})
const lastEvidence = ref<Record<string, unknown> | null>(null)
const goldQueries = ref<GoldQuery[]>([])
const goldQueryTotal = ref(0)
const expandedGoldId = ref<number | null>(null)

function capabilityName(capabilityId: number | null): string {
  if (capabilityId === null) return '—'
  const found = capabilities.value.find((item) => item.id === capabilityId)
  return found ? found.name : `#${capabilityId}`
}

async function loadGoldQueries(): Promise<void> {
  const pageData = await api.capabilities.goldQueries({ page_size: 50 })
  goldQueries.value = pageData.items
  goldQueryTotal.value = pageData.total
}

async function refreshGoldQueries(): Promise<void> {
  try {
    await loadGoldQueries()
    toast.success('刷新成功')
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

async function loadCapabilities(): Promise<void> {
  const pageData = await api.capabilities.list({
    page_size: 100,
    ...(showInactiveCapabilities.value ? {} : { is_active: true }),
  })
  capabilities.value = pageData.items
  await loadPendingAssetMap('capabilities', pageData.items.map((item) => item.id))
  if (capabilityForm.source_id === null && sources.value.length) {
    capabilityForm.source_id = sources.value[0].id
  }
}

async function ensureSources(): Promise<void> {
  if (!sources.value.length) await loadSources()
}

function resetCapabilityForm(): void {
  editingCapabilityId.value = null
  capabilityForm.key = ''
  capabilityForm.name = ''
  capabilityForm.description = ''
  capabilityForm.query_text = ''
  capabilityForm.param_binding = ''
  capabilityForm.source_id = sources.value[0]?.id ?? null
  capabilityForm.scope = 'STAGE'
}

function startEditCapability(item: Capability): void {
  editingCapabilityId.value = item.id
  capabilityForm.key = item.key
  capabilityForm.name = item.name
  capabilityForm.description = item.description ?? ''
  capabilityForm.source_id = item.source_id
  capabilityForm.query_text = item.query_text ?? ''
  capabilityForm.param_binding = item.param_binding
    ? JSON.stringify(item.param_binding, null, 2)
    : ''
  capabilityForm.scope = item.scope_type
}

async function submitCapability(): Promise<void> {
  if (!editingCapabilityId.value && !capabilityForm.key.trim()) {
    toast.error('请填写能力键')
    return
  }
  if (!capabilityForm.name.trim()) {
    toast.error('请填写能力名称')
    return
  }
  loading.value = true
  try {
    const paramBinding = parseJsonObject(capabilityForm.param_binding)
    const binding = paramBinding
      ? Object.fromEntries(
          Object.entries(paramBinding).map(([key, value]) => [key, String(value)]),
        )
      : null
    if (editingCapabilityId.value) {
      await api.capabilities.update(editingCapabilityId.value, {
        name: capabilityForm.name.trim(),
        description: capabilityForm.description.trim() || null,
        source_id: capabilityForm.source_id,
        query_text: capabilityForm.query_text.trim() || null,
        param_binding: binding,
        scope: capabilityForm.scope,
      })
      toast.success('能力已更新')
    } else {
      await api.capabilities.create({
        key: capabilityForm.key.trim(),
        name: capabilityForm.name.trim(),
        description: capabilityForm.description.trim() || null,
        source_id: capabilityForm.source_id,
        query_text: capabilityForm.query_text.trim() || null,
        param_binding: binding,
        scope: capabilityForm.scope,
      })
      toast.success('能力已新增')
    }
    resetCapabilityForm()
    await loadCapabilities()
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    loading.value = false
  }
}

async function removeCapability(item: Capability): Promise<void> {
  const ok = await confirm({
    title: '删除能力',
    message: `确定删除能力 ${item.key} 吗？`,
    detail: '已生成的取证记录会保留。',
    confirmText: '删除',
    icon: 'trash',
  })
  if (!ok) return
  loading.value = true
  try {
    await api.capabilities.remove(item.id)
    toast.success('能力已删除')
    if (editingCapabilityId.value === item.id) resetCapabilityForm()
    await loadCapabilities()
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    loading.value = false
  }
}

async function certifyCapability(item: Capability): Promise<void> {
  loading.value = true
  try {
    await api.capabilities.update(item.id, { status: 'CERTIFIED' })
    toast.success(`能力 ${item.key} 已认证`)
    await loadCapabilities()
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    loading.value = false
  }
}

async function runEvidence(): Promise<void> {
  if (!evidenceForm.capability_id || !evidenceForm.case_id) {
    toast.error('请选择能力与用例')
    return
  }
  loading.value = true
  try {
    const params = parseJsonObject(evidenceForm.paramsText) ?? {}
    const factIds = evidenceForm.factIdsText
      .split(',')
      .map((item) => item.trim())
      .filter(Boolean)
    const result = await api.capabilities.evidence(evidenceForm.capability_id, {
      case_id: evidenceForm.case_id,
      environment_id: evidenceForm.environment_id,
      params,
      fact_ids: factIds,
    })
    lastEvidence.value = result as unknown as Record<string, unknown>
    toast.success(`取证完成：返回 ${result.gold_query.row_count} 行`)
    await loadGoldQueries()
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    loading.value = false
  }
}

// ---------------------------------------------------------------- Worker 算力池
const workers = ref<WorkerInfo[]>([])
const workerPool = reactive({
  online: 0,
  draining: 0,
  app_version: '',
  total_capacity: 0,
  total_in_flight: 0,
})
const workerLoading = ref(false)
const platformHealth = ref<{
  status: string
  db: string
  redis: string
  redis_mode?: string
  log_files?: number
  event_bus?: { remote_enabled?: boolean }
} | null>(null)
// 健康卡不放大字号：5 等分 KPI 卡里用「状态点 + 组件名」，颜色即结论，
// 不再重复写“正常”，与 24px 数值保持同一顶部对齐和 32px 行盒。
const healthItems = computed(() => {
  const data = platformHealth.value
  if (!data) return []
  const redisUp = data.redis === 'up'
  return [
    {
      name: 'DB',
      label: data.db === 'up' ? '正常' : '异常',
      tone: data.db === 'up' ? 'text-emerald-600' : 'text-rose-600',
      dot: data.db === 'up' ? 'bg-emerald-500' : 'bg-rose-500',
    },
    {
      name: 'Redis',
      label: redisUp ? '正常' : '降级',
      tone: redisUp ? 'text-emerald-600' : 'text-amber-600',
      dot: redisUp ? 'bg-emerald-500' : 'bg-amber-500',
    },
  ]
})
const logStats = ref<{
  total_files?: number
  total_bytes?: number
  compressed_files?: number
} | null>(null)
const opsActionBusy = ref(false)
const traceStorage = ref<
  Array<{
    project_id: number
    project_code: string
    domain_code: string
    stage: string
    trace_retention_days: number
    files: number
    size_bytes: number
  }>
>([])

async function loadTraceStorage(): Promise<void> {
  try {
    const data = await api.ops.storageSummary()
    traceStorage.value = data.items ?? []
  } catch {
    traceStorage.value = []
  }
}

function formatWorkerTraceWait(item: WorkerInfo): string {
  const value = Number(item.trace_write_wait_ms_avg ?? 0)
  return Number.isFinite(value) ? value.toFixed(1) : '0.0'
}

async function loadWorkers(): Promise<void> {
  workerLoading.value = true
  try {
    const [data, health, logs] = await Promise.all([
      api.ops.workers().catch(() => ({ items: [] as WorkerInfo[], online: 0, draining: 0, app_version: '', total_capacity: 0, total_in_flight: 0 })),
      auth.isAdmin || canPlatform('ops:platform:read') ? api.ops.health().catch(() => null) : Promise.resolve(null),
      auth.isAdmin || canPlatform('ops:platform:read') ? api.ops.logStats().catch(() => null) : Promise.resolve(null),
    ])
    workers.value = data.items ?? []
    workerPool.online = data.online
    workerPool.draining = data.draining
    workerPool.app_version = data.app_version
    workerPool.total_capacity = data.total_capacity ?? 0
    workerPool.total_in_flight = data.total_in_flight ?? 0
    platformHealth.value = health
    logStats.value = logs
    await loadTraceStorage()
  } finally {
    workerLoading.value = false
  }
}

async function triggerLogCleanup(dryRun: boolean): Promise<void> {
  if (!dryRun) {
    const ok = await confirm({
      title: '清理过期日志',
      message: '确定按当前保留策略压缩或清理过期日志文件吗？',
      confirmText: '确认清理',
    })
    if (!ok) return
  }
  opsActionBusy.value = true
  try {
    await api.ops.cleanupLogs({ dry_run: dryRun })
    toast.success(dryRun ? '日志清理预演完成' : '日志清理完成')
    await loadWorkers()
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    opsActionBusy.value = false
  }
}

async function triggerPlatformCleanup(dryRun: boolean): Promise<void> {
  if (!dryRun) {
    const ok = await confirm({
      title: '全平台数据清理',
      message: '确定提交全平台范围的过期数据清理任务（包含已停用项目）？',
      confirmText: '确认提交',
      icon: 'trash',
    })
    if (!ok) return
  }
  opsActionBusy.value = true
  try {
    const res = await api.ops.runPlatformCleanup({ dry_run: dryRun })
    toast.info(res.message || (dryRun ? '全平台预演清理已提交' : '全平台清理任务已提交'))
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    opsActionBusy.value = false
  }
}

async function drainWorker(workerId: string): Promise<void> {
  if (!(await confirm({ title: '软排空 Worker', message: `确认让 ${workerId} 停止抢占并等待在途用例自然结束？` }))) return
  try {
    await api.ops.drainWorker(workerId)
    toast.success('已写入 DRAINING 信号')
    await loadWorkers()
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

async function drainOldWorkers(): Promise<void> {
  if (!workerPool.app_version) return
  if (!(await confirm({ title: '排空旧版本 Worker', message: `将排空所有版本不等于 ${workerPool.app_version} 的 Worker？` }))) return
  try {
    const result = await api.ops.drainOld(workerPool.app_version)
    toast.success(`已排空 ${(result as { drained?: string[] }).drained?.length ?? 0} 个旧 Worker`)
    await loadWorkers()
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

// ---------------------------------------------------------------- 行内与更多操作
function caliberRowActions(item: Caliber): RowActionItem[] {
  const items: RowActionItem[] = []
  const canWrite = canInProject('caliber:write')

  if (canWrite) {
    items.push({
      key: 'edit',
      label: '编辑',
      tone: 'primary',
      disabled: loading.value,
      onSelect: () => startEditCaliber(item),
    })
  }
  items.push({
    key: 'impact',
    label: '引用情况',
    onSelect: () => void assetImpact('calibers', item),
  })
  if (item.scope_type !== 'STAGE' && canWrite) {
    items.push({
      key: 'fork',
      label: '复制到本团队',
      disabled: assetBusy.value === item.id,
      onSelect: () => void assetFork('calibers', item),
    })
  }
  if (item.scope_type === 'STAGE' && item.forked_from_id && canWrite) {
    items.push({
      key: 'sync',
      label: '同步更新',
      disabled: assetBusy.value === item.id,
      onSelect: () => void assetSyncUpstream('calibers', item),
    })
  }
  if (
    item.scope_type === 'STAGE' &&
    canWrite &&
    canManageDomain.value &&
    !isAssetPending('calibers', item.id)
  ) {
    items.push({
      key: 'publish',
      label: '共享到项目',
      disabled: assetBusy.value === item.id,
      onSelect: () => void assetPublish('calibers', item),
    })
  }
  if (
    item.scope_type === 'STAGE' &&
    canWrite &&
    !canManageDomain.value &&
    !isAssetPending('calibers', item.id)
  ) {
    items.push({
      key: 'request_publish',
      label: '申请项目共享',
      onSelect: () => void assetRequestPublish('calibers', item),
    })
  }
  if (item.scope_type === 'DOMAIN' && auth.isAdmin && !isAssetPending('calibers', item.id)) {
    items.push({
      key: 'promote',
      label: '共享到平台',
      onSelect: () => void assetPromote('calibers', item),
    })
  }
  if (item.scope_type !== 'STAGE' && canWrite) {
    items.push({
      key: 'deprecate',
      label: '下线停用',
      onSelect: () => void assetDeprecate('calibers', item),
    })
  }
  if (canWrite) {
    items.push({
      key: 'remove',
      label: '删除',
      danger: true,
      dividerBefore: true,
      disabled: loading.value,
      onSelect: () => void removeCaliber(item),
    })
  }
  return items
}

function sourceRowActions(item: DataSource): RowActionItem[] {
  const items: RowActionItem[] = []
  const canWrite = canInProject('capability:write')

  if (canInProject('capability:execute')) {
    items.push({
      key: 'probe',
      label: '探活',
      tone: 'primary',
      disabled: loading.value,
      onSelect: () => void probeSource(item),
    })
  }
  if (canWrite) {
    items.push({
      key: 'edit',
      label: '编辑',
      onSelect: () => startEditSource(item),
    })
    items.push({
      key: 'toggle',
      label: item.is_active ? '停用' : '启用',
      disabled: loading.value,
      onSelect: () => void toggleSource(item),
    })
  }
  items.push({
    key: 'impact',
    label: '引用情况',
    onSelect: () => void assetImpact('data-sources', item),
  })
  if (item.scope_type !== 'STAGE' && canWrite) {
    items.push({
      key: 'fork',
      label: '复制到本团队',
      disabled: assetBusy.value === item.id,
      onSelect: () => void assetFork('data-sources', item),
    })
    items.push({
      key: 'deprecate',
      label: '下线停用',
      onSelect: () => void assetDeprecate('data-sources', item),
    })
  }
  if (canWrite) {
    items.push({
      key: 'remove',
      label: '删除',
      danger: true,
      dividerBefore: true,
      disabled: loading.value,
      onSelect: () => void removeSource(item),
    })
  }
  return items
}

function capabilityRowActions(item: Capability): RowActionItem[] {
  const items: RowActionItem[] = []
  const canWrite = canInProject('capability:write')

  if (canWrite) {
    items.push({
      key: 'edit',
      label: '编辑',
      tone: 'primary',
      disabled: loading.value,
      onSelect: () => startEditCapability(item),
    })
  }
  items.push({
    key: 'impact',
    label: '引用情况',
    onSelect: () => void assetImpact('capabilities', item),
  })
  if (canWrite) {
    items.push({
      key: 'certify',
      label: '认证',
      disabled: loading.value || item.status === 'CERTIFIED',
      onSelect: () => void certifyCapability(item),
    })
  }
  if (item.scope_type !== 'STAGE' && canWrite) {
    items.push({
      key: 'fork',
      label: '复制到本团队',
      disabled: assetBusy.value === item.id,
      onSelect: () => void assetFork('capabilities', item),
    })
  }
  if (item.scope_type === 'STAGE' && item.forked_from_id && canWrite) {
    items.push({
      key: 'sync',
      label: '同步更新',
      disabled: assetBusy.value === item.id,
      onSelect: () => void assetSyncUpstream('capabilities', item),
    })
  }
  if (
    item.scope_type === 'STAGE' &&
    canWrite &&
    canManageDomain.value &&
    !isAssetPending('capabilities', item.id)
  ) {
    items.push({
      key: 'publish',
      label: '共享到项目',
      disabled: assetBusy.value === item.id,
      onSelect: () => void assetPublish('capabilities', item),
    })
  }
  if (
    item.scope_type === 'STAGE' &&
    canWrite &&
    !canManageDomain.value &&
    !isAssetPending('capabilities', item.id)
  ) {
    items.push({
      key: 'request_publish',
      label: '申请项目共享',
      onSelect: () => void assetRequestPublish('capabilities', item),
    })
  }
  if (item.scope_type === 'DOMAIN' && auth.isAdmin && !isAssetPending('capabilities', item.id)) {
    items.push({
      key: 'promote',
      label: '共享到平台',
      onSelect: () => void assetPromote('capabilities', item),
    })
  }
  if (item.scope_type !== 'STAGE' && canWrite) {
    items.push({
      key: 'deprecate',
      label: '下线停用',
      onSelect: () => void assetDeprecate('capabilities', item),
    })
  }
  if (canWrite) {
    items.push({
      key: 'remove',
      label: '删除',
      danger: true,
      dividerBefore: true,
      disabled: loading.value,
      onSelect: () => void removeCapability(item),
    })
  }
  return items
}

function workerRowActions(item: WorkerInfo): RowActionItem[] {
  if (item.status === 'DRAINING') return []
  if (!auth.isAdmin && !canPlatform('ops:workers:drain')) return []
  return [
    {
      key: 'drain',
      label: '停机排空',
      onSelect: () => void drainWorker(item.worker_id),
    },
  ]
}

function factRowActions(item: FactAtomView): RowActionItem[] {
  if (!canInProject('case:update')) return []
  const status = factStatus(item)
  return [
    {
      key: 'verified',
      label: '通过',
      tone: 'primary',
      disabled: loading.value || status === 'VERIFIED',
      onSelect: () => openFactDialog(item, 'VERIFIED'),
    },
    {
      key: 'waived',
      label: '豁免',
      disabled: loading.value || status === 'WAIVED',
      onSelect: () => openFactDialog(item, 'WAIVED'),
    },
    {
      key: 'pending',
      label: '退回',
      disabled: loading.value || status === 'PENDING',
      onSelect: () => openFactDialog(item, 'PENDING'),
    },
  ]
}

function candidateRowActions(item: CaseCandidate): RowActionItem[] {
  const items: RowActionItem[] = []
  const terminal = item.status === 'PROMOTED' || item.status === 'REJECTED'
  const canTriage = canInProject('candidate:triage')
  const canPromote = canInProject('candidate:promote')
  const isQa = workspace.currentProject?.stage === 'QA'

  if (item.status === 'NEW') {
    if (canTriage) {
      items.push({
        key: 'triage',
        label: '确认有效',
        tone: 'primary',
        disabled: loading.value,
        onSelect: () => void triageCandidate(item),
      })
    }
    if (canPromote) {
      items.push({
        key: 'promote',
        label: '转为用例',
        disabled: loading.value,
        onSelect: () => void promoteCandidate(item),
      })
    }
    if (isQa && canPromote) {
      items.push({
        key: 'transfer',
        label: '转交 DEV',
        disabled: loading.value,
        onSelect: () => void transferCandidateToDev(item),
      })
    }
    if (canTriage) {
      items.push({
        key: 'reject',
        label: '拒绝',
        tone: 'danger',
        danger: true,
        dividerBefore: true,
        disabled: loading.value,
        onSelect: () => void rejectCandidate(item),
      })
    }
    return items
  }

  // 已确认/终态行将「转为用例」「拒绝」优先置前，避免已失活的「确认有效」占住外放槽位
  if (canPromote) {
    items.push({
      key: 'promote',
      label: '转为用例',
      tone: 'primary',
      disabled: loading.value || terminal,
      onSelect: () => void promoteCandidate(item),
    })
  }
  if (canTriage) {
    items.push({
      key: 'reject',
      label: '拒绝',
      tone: 'danger',
      danger: true,
      disabled: loading.value || terminal,
      onSelect: () => void rejectCandidate(item),
    })
  }
  if (isQa && canPromote) {
    items.push({
      key: 'transfer',
      label: '转交 DEV',
      disabled: loading.value || item.status === 'REJECTED',
      onSelect: () => void transferCandidateToDev(item),
    })
  }
  if (canTriage) {
    items.push({
      key: 'triage',
      label: '确认有效',
      disabled: true,
      onSelect: () => void triageCandidate(item),
    })
  }
  return items
}

// ---------------------------------------------------------------- 加载调度
async function loadActive(): Promise<boolean> {
  loading.value = true
  try {
    if (tab.value === 'workers') await loadWorkers()
    else if (tab.value === 'stats') await loadStats()
    else if (tab.value === 'facts') await loadFactCases()
    else if (tab.value === 'candidates') await loadCandidates()
    else if (tab.value === 'grader') await loadEvals()
    else if (tab.value === 'calibers') await loadCalibers()
    else if (tab.value === 'sources') await loadSources()
    else {
      await ensureSources()
      await loadCapabilities()
      await loadGoldQueries()
    }
    return true
  } catch (exc) {
    toast.error(errorMessage(exc))
    return false
  } finally {
    loading.value = false
  }
}

async function refreshActive(): Promise<void> {
  if (loading.value) return
  if (await loadActive()) toast.success('刷新成功')
}

watch(tab, (value) => {
  void loadActive()
  if (route.query.tab !== value) {
    void router.replace({ query: { ...route.query, tab: value } })
  }
})

watch(
  () => route.query.tab,
  (value) => {
    const next = resolveTab(value)
    if (next !== tab.value) tab.value = next
  },
)

onMounted(() => {
  // 拆分后可能出现「某入口没有任何可展示 Tab」：项目内只持平台权限的成员回到平台运维，
  // 其余无权限场景交给 403，避免落到空页面或直接打无权限接口。
  if (!TABS.value.length) {
    void router.replace(isPlatformOps.value ? '/403' : '/admin/ops')
    return
  }
  void loadActive()
  if (workspace.currentProject) {
    void loadProbeEnvironments()
  }
})

const headerMeta = computed(() =>
  isPlatformOps.value
    ? {
        eyebrow: 'Ops · 平台运维',
        title: '平台运维与算力池',
        description: '平台 Worker 算力池、组件健康与判分器自检。',
      }
    : {
        eyebrow: 'Ops · 运营后台',
        title: '运营与取数资产',
        description: '事实统计、候选转正、业务口径与取数能力。',
      },
)

const topFacts = computed(() => factStats.value.filter((item) => item.passed < item.total).slice(0, 8))
</script>

<template>
  <div class="space-y-4">
    <PageHeader
      :eyebrow="headerMeta.eyebrow"
      :title="headerMeta.title"
      :description="headerMeta.description"
    >
      <template #actions>
        <button
          class="btn-ghost min-w-[4.5rem]"
          :disabled="loading || workerLoading"
          :aria-busy="loading || workerLoading"
          @click="refreshActive"
        >
          <span
            v-if="loading || workerLoading"
            class="h-3 w-3 animate-spin rounded-full border-2 border-brand-edge border-t-brand"
            aria-hidden="true"
          />
          刷新
        </button>
      </template>
    </PageHeader>

    <div class="inline-flex flex-wrap items-center gap-1 rounded-tile border border-line bg-white p-1 shadow-tile">
      <button
        v-for="item in TABS"
        :key="item.value"
        class="tab-btn"
        :class="{ 'tab-btn-active': tab === item.value }"
        @click="tab = item.value"
      >
        {{ item.label }}
      </button>
    </div>

    <!-- ------------------------------------------------------- 平台运维与算力池 -->
    <div v-if="tab === 'workers'" class="space-y-4">
      <div class="grid gap-3 sm:grid-cols-2 xl:grid-cols-5">
        <div class="card p-4">
          <p class="text-xs text-slate-500">在线 Worker</p>
          <p class="mt-1 text-2xl font-semibold text-ink">{{ workerPool.online }}</p>
        </div>
        <div class="card p-4">
          <p class="text-xs text-slate-500">排空中</p>
          <p class="mt-1 text-2xl font-semibold text-amber-600">{{ workerPool.draining }}</p>
        </div>
        <div class="card p-4">
          <p class="text-xs text-slate-500">平台总容量 / 在途</p>
          <p class="mt-1 text-2xl font-semibold text-ink">
            {{ workerPool.total_capacity }}<span class="text-sm text-slate-400"> / {{ workerPool.total_in_flight }}</span>
          </p>
        </div>
        <div class="card p-4">
          <p class="text-xs text-slate-500">当前版本</p>
          <p
            class="mt-1 truncate text-2xl font-semibold text-ink"
            :title="workerPool.app_version || '—'"
          >
            {{ workerPool.app_version || '—' }}
          </p>
        </div>
        <div class="card p-4">
          <p class="text-xs text-slate-500">组件健康状态</p>
          <div
            v-if="healthItems.length"
            class="mt-1 flex min-h-8 flex-wrap items-center gap-x-2.5 gap-y-1 text-base font-semibold"
          >
            <span
              v-for="item in healthItems"
              :key="item.name"
              class="inline-flex items-center gap-1 whitespace-nowrap"
              :title="`${item.name} ${item.label}`"
              :aria-label="`${item.name} ${item.label}`"
            >
              <span class="h-1.5 w-1.5 shrink-0 rounded-full" :class="item.dot" aria-hidden="true" />
              <span :class="item.tone">{{ item.name }}</span>
            </span>
          </div>
          <p v-else class="mt-1 flex min-h-8 items-center text-base font-semibold text-slate-300">—</p>
        </div>
      </div>

      <div
        v-if="logStats || auth.isAdmin || canPlatform('ops:cleanup') || canPlatform('ops:workers:drain')"
        class="card flex flex-wrap items-center justify-between gap-3 p-4 text-xs"
      >
        <div class="flex flex-wrap items-center gap-4 text-slate-600">
          <span class="font-semibold text-ink">日志与全平台数据清理</span>
          <span v-if="logStats">日志文件 {{ logStats.total_files ?? 0 }} 个 · 占用 {{ (((logStats.total_bytes ?? 0) / 1024 / 1024)).toFixed(1) }} MB</span>
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <button
            v-if="auth.isAdmin || canPlatform('ops:workers:drain')"
            class="btn-ghost btn-xs"
            @click="drainOldWorkers"
          >
            排空旧版
          </button>
          <template v-if="auth.isAdmin || canPlatform('ops:cleanup')">
            <button class="btn-ghost btn-xs" :disabled="opsActionBusy" @click="triggerLogCleanup(true)">预演日志清理</button>
            <button class="btn-ghost btn-xs" :disabled="opsActionBusy" @click="triggerLogCleanup(false)">清理过期日志</button>
            <button class="btn-danger btn-xs" :disabled="opsActionBusy" @click="triggerPlatformCleanup(false)">全平台清理</button>
          </template>
        </div>
      </div>

      <div class="card overflow-hidden">
        <div class="border-b border-line px-4 py-3 text-sm font-medium text-ink">
          团队级 Trace 磁盘与留存策略
        </div>
        <div class="overflow-x-auto">
          <table class="table-shell min-w-[560px]">
            <thead>
              <tr>
                <th class="th w-[34%]">项目 / 团队</th>
                <th class="th w-[14%]">类型</th>
                <th class="th w-[16%]">留存天数</th>
                <th class="th w-[16%]">文件数</th>
                <th class="th w-[20%]">占用</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="item in traceStorage" :key="item.project_id">
                <td class="td text-xs">{{ item.domain_code }} / {{ item.project_code }}</td>
                <td class="td text-xs">{{ item.stage }}</td>
                <td class="td text-xs">{{ item.trace_retention_days }} 天</td>
                <td class="td text-xs">{{ item.files }}</td>
                <td class="td text-xs">{{ (item.size_bytes / 1024 / 1024).toFixed(2) }} MB</td>
              </tr>
              <tr v-if="!traceStorage.length">
                <td class="td text-xs text-slate-500" colspan="5">暂无 Trace 存储数据</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>

      <div class="card overflow-hidden">
        <div class="border-b border-line px-4 py-3 text-sm font-medium text-ink">
          在线 Worker 列表
        </div>
        <div class="overflow-x-auto">
          <table class="table-shell min-w-[820px]">
            <thead>
              <tr>
                <th class="th w-[13%]">Worker</th>
                <th class="th w-[8%]">状态</th>
                <th class="th w-[8%]">算力池</th>
                <th class="th w-[9%]">版本</th>
                <th class="th w-[9%]">容量</th>
                <th class="th w-[8%]">在途任务</th>
                <th class="th w-[8%]">利用率</th>
                <th class="th w-[9%]">来源</th>
                <th class="th w-[9%]">Trace 写入</th>
                <th class="th w-[11%]">最后心跳</th>
                <th class="th w-[8%] text-right">操作</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="item in workers" :key="item.worker_id">
                <td class="td font-mono text-xs">{{ item.worker_id }}</td>
                <td class="td">
                  <span
                    class="inline-flex rounded-full px-2 py-0.5 text-[11px] font-medium"
                    :class="item.status === 'DRAINING' ? 'bg-amber-50 text-amber-700' : 'bg-emerald-50 text-emerald-700'"
                  >
                    {{ item.status === 'DRAINING' ? '排空中' : '运行中' }}
                  </span>
                </td>
                <td class="td text-xs">{{ item.stage === 'QA' ? '测试' : item.stage === 'DEV' ? '开发' : '全部' }}</td>
                <td class="td font-mono text-xs">{{ item.version || '—' }}</td>
                <td class="td text-xs">{{ item.effective_capacity || 0 }} / {{ item.max_concurrency || 0 }}</td>
                <td class="td text-xs">{{ item.in_flight }}</td>
                <td
                  class="td text-xs"
                  :class="
                    (item.effective_capacity || 0) > 0 &&
                    item.in_flight / (item.effective_capacity || 1) > 0.85
                      ? 'font-semibold text-amber-600'
                      : 'text-slate-600'
                  "
                >
                  {{
                    (item.effective_capacity || 0) > 0
                      ? `${Math.round((item.in_flight / (item.effective_capacity || 1)) * 100)}%`
                      : '—'
                  }}
                </td>
                <td class="td text-xs text-slate-600">{{ item.capacity_source || '—' }}</td>
                <td class="td text-xs text-slate-600">
                  {{ item.trace_write_inflight ?? 0 }} 在途 ·
                  {{ formatWorkerTraceWait(item) }}ms
                </td>
                <td class="td text-xs text-slate-500">{{ item.heartbeat_at ? formatDateTime(item.heartbeat_at) : '—' }}</td>
                <td class="td whitespace-nowrap text-right">
                  <RowActions :items="workerRowActions(item)" empty-text="—" />
                </td>
              </tr>
              <tr v-if="!workers.length">
                <td colspan="11" class="py-8 text-center text-xs text-slate-400">
                  暂无在线 Worker
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </div>

    <!-- ------------------------------------------------------- 事实统计 -->
    <div v-if="tab === 'stats'" class="space-y-4">
      <div class="flex flex-wrap items-center gap-2">
        <span class="text-xs text-slate-500">统计时间窗</span>
        <div class="inline-flex items-center gap-1 rounded-xl border border-line bg-white p-1">
          <button
            v-for="item in STATS_WINDOWS"
            :key="item.value"
            class="tab-btn !py-1"
            :class="{ 'tab-btn-active': statsWindow === item.value }"
            @click="statsWindow = item.value"
          >
            {{ item.label }}
          </button>
        </div>
      </div>
      <div class="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
        <div class="card p-4">
          <p class="text-xs text-slate-500">契约执行数</p>
          <p class="mt-1 text-2xl font-semibold text-slate-900">
            {{ overview?.execution_total ?? 0 }}
          </p>
        </div>
        <div class="card p-4">
          <p class="text-xs text-slate-500">通过率</p>
          <p class="mt-1 text-2xl font-semibold text-emerald-600">
            {{ overview?.pass_rate ?? 0 }}%
          </p>
        </div>
        <div class="card p-4">
          <p class="text-xs text-slate-500">事实通过率</p>
          <p class="mt-1 text-2xl font-semibold text-indigo-600">
            {{ overview?.fact_pass_rate ?? 0 }}%
          </p>
        </div>
        <div class="card p-4">
          <p class="text-xs text-slate-500">幸运通过</p>
          <p class="mt-1 text-2xl font-semibold text-amber-600">
            {{ overview?.lucky_pass ?? 0 }}
          </p>
        </div>
      </div>

      <div class="grid gap-4 xl:grid-cols-2">
        <div class="card overflow-hidden">
          <div class="border-b border-slate-200 px-4 py-3 text-sm font-medium text-slate-700">
            失败最多的事实
          </div>
          <div class="overflow-x-auto">
            <table class="table-shell min-w-[420px]">
              <thead>
                <tr>
                  <th class="th w-[50%]">事实</th>
                  <th class="th w-[25%]">通过 / 总数</th>
                  <th class="th w-[25%]">通过率</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="item in topFacts" :key="item.fact_id">
                  <td class="td">
                    <p class="text-sm text-slate-800">{{ item.label || item.fact_id }}</p>
                    <p class="font-mono text-[11px] text-slate-500">{{ item.fact_id }}</p>
                  </td>
                  <td class="td text-xs">{{ item.passed }} / {{ item.total }}</td>
                  <td class="td text-xs text-rose-600">{{ item.pass_rate }}%</td>
                </tr>
                <tr v-if="!topFacts.length">
                  <td class="td text-xs text-slate-500" colspan="3">暂无失败事实</td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>

        <div class="card overflow-hidden">
          <div class="border-b border-slate-200 px-4 py-3 text-sm font-medium text-slate-700">
            数据集分布
          </div>
          <div class="overflow-x-auto">
            <table class="table-shell min-w-[420px]">
              <thead>
                <tr>
                  <th class="th w-[28%]">版本</th>
                  <th class="th w-[26%]">判分方式</th>
                  <th class="th w-[26%]">评审状态</th>
                  <th class="th w-[20%]">用例数</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="(item, index) in datasets" :key="index">
                  <td class="td text-xs">{{ item.dataset_version || '—' }}</td>
                  <td class="td text-xs">{{ enumLabel(GRADING_MODE_LABELS, item.grading_mode) }}</td>
                  <td class="td text-xs">{{ enumLabel(REVIEW_STATUS_LABELS, item.review_status) }}</td>
                  <td class="td text-xs">{{ item.total }}</td>
                </tr>
                <tr v-if="!datasets.length">
                  <td class="td text-xs text-slate-500" colspan="4">暂无数据</td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>
      </div>
    </div>

    <!-- ------------------------------------------------------- 事实验收 -->
    <div v-if="tab === 'facts'" class="space-y-4">
      <div class="card space-y-3 p-4">
        <div class="flex flex-wrap items-end justify-between gap-3">
          <div class="min-w-[280px] flex-1">
            <label class="label">契约用例</label>
            <select v-model.number="factCaseId" class="input" @change="loadCaseFacts">
              <SelectButton />
              <option :value="null">选择契约用例</option>
              <option v-for="item in factCases" :key="item.id" :value="item.id">
                {{ item.name }} · {{ item.code }}
              </option>
            </select>
          </div>
          <div class="flex items-center gap-2">
            <span
              v-if="pendingMustCount"
              class="rounded-full bg-amber-50 px-2 py-1 text-[11px] font-medium text-amber-700"
            >
              {{ pendingMustCount }} 条 Must 事实待取证
            </span>
            <span
              v-else-if="factRows.length"
              class="rounded-full bg-emerald-50 px-2 py-1 text-[11px] font-medium text-emerald-700"
            >
              Must 事实均已取证
            </span>
            <button class="btn-ghost btn-xs" :disabled="loading" @click="refreshFactCases">
              刷新
            </button>
          </div>
        </div>
        <p class="text-[11px] text-slate-500">
          Must 事实必须全部「已取证」或「已豁免」后，用例才能评审通过并冻结进数据集。
          这里登记的结论会记录操作人与时间，并自动退回已通过的用例重新评审。
        </p>
      </div>

      <div class="card overflow-hidden">
        <div class="overflow-x-auto">
          <table class="table-shell min-w-[780px]">
          <thead>
            <tr>
              <th class="th w-[9%]">分区</th>
              <th class="th w-[22%]">事实</th>
              <th class="th w-[21%]">期望值</th>
              <th class="th w-[11%]">取证状态</th>
              <th class="th w-[16%]">证据 / 备注</th>
              <th class="th w-[11%]">操作人 / 时间</th>
              <th class="th w-[10%] text-right">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="item in factRows" :key="`${item.section}-${item.id}`">
              <td class="td">
                <span
                  class="rounded-full px-1.5 py-0.5 text-[10px] font-medium"
                  :class="factSectionMeta(item.section).className"
                >
                  {{ factSectionMeta(item.section).label }}
                </span>
              </td>
              <td class="td">
                <p class="text-sm text-slate-800">{{ item.label || item.id }}</p>
                <p class="break-all font-mono text-[11px] text-slate-500">{{ item.id }}</p>
              </td>
              <td class="td text-xs text-slate-700">
                {{ factExpected(item) }}
              </td>
              <td class="td">
                <span
                  class="rounded-full px-1.5 py-0.5 text-[10px] font-medium"
                  :class="factStatusMeta(factStatus(item)).className"
                >
                  {{ factStatusMeta(factStatus(item)).label }}
                </span>
              </td>
              <td class="td text-[11px] text-slate-600">
                <p class="truncate" :title="item.evidence_ref ?? ''">
                  {{ item.evidence_ref || '无证据引用' }}
                </p>
                <p v-if="item.verification_note" class="truncate" :title="item.verification_note">
                  {{ item.verification_note }}
                </p>
              </td>
              <td class="td text-[11px] text-slate-600">
                <p>{{ item.verified_by || '—' }}</p>
                <p class="text-slate-500">{{ item.verified_at ? formatDateTime(item.verified_at) : '—' }}</p>
              </td>
              <td class="td whitespace-nowrap text-right">
                <RowActions :items="factRowActions(item)" />
              </td>
            </tr>
            <tr v-if="!factRows.length">
              <td class="td text-xs text-slate-500" colspan="7">
                请选择契约用例，或该用例尚未配置答案包络。
              </td>
            </tr>
          </tbody>
          </table>
        </div>
      </div>
    </div>

    <!-- ------------------------------------------------------- 候选池 -->
    <div v-if="tab === 'candidates'" class="space-y-4">
      <div v-if="canInProject('candidate:triage')" class="card space-y-3 p-4">
        <div class="grid gap-2 sm:grid-cols-2">
          <input v-model="candidateForm.raw_question" class="input" placeholder="候选问题原文" />
          <select v-model="candidateForm.source" class="input">
            <SelectButton />
            <option value="MANUAL">手工录入</option>
            <option value="PRODUCTION">生产日志</option>
            <option value="TRACE">执行轨迹</option>
            <option value="LLM">模型生成</option>
          </select>
        </div>
        <input v-model="candidateForm.note" class="input" placeholder="备注（可留空）" />
        <div class="flex justify-end">
          <button class="btn-primary btn-xs" :disabled="loading" @click="createCandidate">
            登记候选
          </button>
        </div>
      </div>

      <div class="flex flex-wrap items-center gap-2">
        <select v-model="candidateFilter.status" class="input w-36" @change="loadCandidates">
          <SelectButton />
          <option value="">全部状态</option>
          <option value="NEW">待分诊</option>
          <option value="TRIAGED">已分诊</option>
          <option value="PROMOTED">已转正</option>
          <option value="REJECTED">已拒绝</option>
        </select>
        <select v-model="candidateFilter.source" class="input w-36" @change="loadCandidates">
          <SelectButton />
          <option value="">全部来源</option>
          <option value="MANUAL">手工录入</option>
          <option value="PRODUCTION">生产日志</option>
          <option value="TRACE">执行轨迹</option>
          <option value="LLM">模型生成</option>
        </select>
        <span class="text-[11px] text-slate-500">共 {{ candidateTotal }} 条</span>
      </div>

      <div class="card overflow-hidden">
        <div class="overflow-x-auto">
          <table class="table-shell min-w-[640px]">
          <thead>
            <tr>
              <th class="th w-[44%]">候选问题</th>
              <th class="th w-[12%]">来源</th>
              <th class="th w-[12%]">状态</th>
              <th class="th w-[12%]">关联用例</th>
              <th class="th w-[20%] text-right">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="item in candidates" :key="item.id">
              <td class="td">
                <p class="truncate text-sm text-slate-800" :title="item.raw_question">
                  {{ item.raw_question }}
                </p>
                <p v-if="item.note" class="text-[11px] text-slate-500">{{ item.note }}</p>
              </td>
              <td class="td text-xs text-slate-600">{{ enumLabel(CANDIDATE_SOURCE_LABELS, item.source) }}</td>
              <td class="td">
                <span
                  class="rounded-full px-1.5 py-0.5 text-[10px] font-medium"
                  :class="candidateMeta(item.status).className"
                >
                  {{ candidateMeta(item.status).label }}
                </span>
              </td>
              <td class="td text-xs text-slate-600">{{ item.promoted_case_id ?? '—' }}</td>
              <td class="td whitespace-nowrap text-right">
                <RowActions :items="candidateRowActions(item)" />
              </td>
            </tr>
            <tr v-if="!candidates.length">
              <td class="td text-xs text-slate-500" colspan="5">暂无候选</td>
            </tr>
          </tbody>
          </table>
        </div>
      </div>
    </div>

    <!-- ------------------------------------------------------- 判分器自检 -->
    <div v-if="tab === 'grader'" class="space-y-4">
      <div class="card flex flex-wrap items-center justify-between gap-3 p-4">
        <div>
          <p class="text-sm font-medium text-slate-800">内置变异集自检</p>
          <p class="mt-1 text-[11px] text-slate-500">
            对同一份正确用例做定点变异，必须全部识别，且正确基线不能被误杀。
          </p>
        </div>
        <button
          v-if="auth.isAdmin || canPlatform('grader:run')"
          class="btn-primary btn-xs"
          :disabled="loading"
          @click="runEvals"
        >
          运行自检
        </button>
      </div>

      <div v-if="lastEval" class="card grid gap-3 p-4 sm:grid-cols-4">
        <div>
          <p class="text-xs text-slate-500">判分器版本</p>
          <p class="mt-1 font-mono text-xs text-slate-800">{{ lastEval.grader_version }}</p>
        </div>
        <div>
          <p class="text-xs text-slate-500">变异识别</p>
          <p class="mt-1 text-lg font-semibold text-emerald-600">
            {{ lastEval.detected }} / {{ lastEval.total }}
          </p>
        </div>
        <div>
          <p class="text-xs text-slate-500">误杀</p>
          <p class="mt-1 text-lg font-semibold text-rose-600">{{ lastEval.false_kills }}</p>
        </div>
        <div>
          <p class="text-xs text-slate-500">运行时间</p>
          <p class="mt-1 text-xs text-slate-800">{{ formatDateTime(lastEval.run_at) }}</p>
        </div>
      </div>

      <div v-if="graderMutants.length" class="card p-4">
        <p class="panel-title">内置变异样本集（{{ graderMutants.length }} 项）</p>
        <div class="mt-2.5 flex flex-wrap gap-1.5">
          <span
            v-for="(mutant, idx) in graderMutants"
            :key="String(mutant.id ?? mutant.code ?? idx)"
            class="tag"
            :title="String(mutant.description ?? '')"
          >
            {{ String(mutant.name ?? mutant.code ?? mutant.id ?? `变异 #${idx + 1}`) }}
          </span>
        </div>
      </div>

      <div class="card overflow-hidden">
        <div class="overflow-x-auto">
          <table class="table-shell min-w-[520px]">
          <thead>
            <tr>
              <th class="th w-[30%]">运行时间</th>
              <th class="th w-[26%]">版本</th>
              <th class="th w-[22%]">识别 / 总数</th>
              <th class="th w-[22%]">误杀</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="item in evals" :key="item.id">
              <td class="td text-xs text-slate-600">{{ formatDateTime(item.run_at) }}</td>
              <td class="td font-mono text-xs">{{ item.grader_version }}</td>
              <td class="td text-xs">{{ item.detected }} / {{ item.total }}</td>
              <td class="td text-xs" :class="item.false_kills ? 'text-rose-600' : 'text-slate-600'">
                {{ item.false_kills }}
              </td>
            </tr>
            <tr v-if="!evals.length">
              <td class="td text-xs text-slate-500" colspan="4">暂无自检记录</td>
            </tr>
          </tbody>
          </table>
        </div>
      </div>
    </div>

    <!-- ------------------------------------------------------- 业务口径 -->
    <div v-if="tab === 'calibers'" class="space-y-4">
      <div class="card space-y-3 p-4">
        <div class="grid gap-2 sm:grid-cols-2">
          <input
            v-model="caliberForm.key"
            class="input"
            :disabled="editingCaliberId !== null"
            placeholder="口径键，如 report_period"
          />
          <input v-model="caliberForm.name" class="input" placeholder="口径名称" />
          <select v-model="caliberForm.canonical_source" class="input">
            <SelectButton />
            <option value="BUSINESS_UI">业务界面</option>
            <option value="BUSINESS_SYSTEM">业务系统</option>
            <option value="CRM">CRM</option>
            <option value="DATA_WAREHOUSE">数据仓库</option>
          </select>
          <UserSearchSelect v-model="caliberForm.owner" placeholder="搜索姓名 / 用户名，或输入自定义名称" />
          <ScopeSelect v-if="editingCaliberId === null" v-model="caliberForm.scope" />
          <div v-else class="flex items-center gap-2">
            <ScopeBadge :scope="caliberForm.scope" />
            <span class="text-[10px] text-slate-500">作用域创建后不可更改</span>
          </div>
        </div>
        <textarea
          v-model="caliberForm.definition"
          class="input min-h-16"
          placeholder="口径定义，如：账期按自然月，金额含税"
        />
        <div class="flex justify-end gap-2">
          <button
            v-if="editingCaliberId !== null"
            class="btn-ghost btn-xs"
            :disabled="loading"
            @click="resetCaliberForm"
          >
            取消编辑
          </button>
          <button
            v-if="canInProject('caliber:write')"
            class="btn-primary btn-xs"
            :disabled="loading"
            @click="submitCaliber"
          >
            {{ editingCaliberId !== null ? '保存修改' : '新增口径' }}
          </button>
        </div>
      </div>

      <div class="card overflow-hidden">
        <div class="overflow-x-auto">
          <table class="table-shell min-w-[640px]">
          <thead>
            <tr>
              <th class="th w-[46%]">口径</th>
              <th class="th w-[18%]">基准来源</th>
              <th class="th w-[14%]">责任人</th>
              <th class="th w-[22%] text-right">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="item in calibers" :key="item.id">
              <td class="td">
                <p class="text-sm text-slate-800">{{ item.name }}</p>
                <p class="font-mono text-[11px] text-slate-500">{{ item.key }}</p>
                <div class="mt-1"><ScopeBadge :scope="item.scope_type" /></div>
                <p v-if="item.definition" class="text-[11px] text-slate-500">
                  {{ item.definition }}
                </p>
              </td>
              <td class="td text-xs text-slate-600">{{ enumLabel(CALIBER_SOURCE_LABELS, item.canonical_source) }}</td>
              <td class="td text-xs text-slate-600">{{ item.owner || '—' }}</td>
              <td class="td whitespace-nowrap text-right">
                <div class="inline-flex flex-wrap items-center justify-end gap-1.5">
                  <span v-if="item.upstream_updated" class="rounded-full bg-amber-50 px-1.5 py-0.5 text-[9px] font-semibold text-amber-700" :title="upstreamBadge(item)">上游已更新</span>
                  <span v-if="isAssetPending('calibers', item.id)" class="rounded-full bg-sky-50 px-1.5 py-0.5 text-[9px] font-semibold text-sky-700">审批中</span>
                  <RowActions :items="caliberRowActions(item)" />
                </div>
              </td>
            </tr>
            <tr v-if="!calibers.length">
              <td class="td text-xs text-slate-500" colspan="4">暂无口径</td>
            </tr>
          </tbody>
          </table>
        </div>
      </div>
    </div>

    <!-- ------------------------------------------------------- 数据源 -->
    <div v-if="tab === 'sources'" class="space-y-4">
      <div class="card space-y-3 p-4">
        <div class="grid gap-2 sm:grid-cols-2">
          <input
            v-model="sourceForm.code"
            class="input"
            :disabled="editingSourceId !== null"
            placeholder="数据源编码，如 cypher-prod"
          />
          <input v-model="sourceForm.name" class="input" placeholder="数据源名称" />
          <select v-model="sourceForm.kind" class="input">
            <SelectButton />
            <option value="CYPHER_TOOL">Cypher 执行器工具</option>
            <option value="SQL_DB">只读 SQL</option>
            <option value="HTTP_API">业务查询接口</option>
          </select>
          <input v-model="sourceForm.endpoint_url" class="input" placeholder="Endpoint URL" />
          <div>
            <label class="label">超时秒数</label>
            <input
              v-model.number="sourceForm.timeout_seconds"
              class="input"
              type="number"
              step="1"
              placeholder="如 10"
            />
          </div>
          <div>
            <label class="label">最大返回行数</label>
            <input
              v-model.number="sourceForm.max_rows"
              class="input"
              type="number"
              step="1"
              placeholder="如 200"
            />
          </div>
          <ScopeSelect v-if="editingSourceId === null" v-model="sourceForm.scope" />
          <div v-else class="flex items-center gap-2">
            <ScopeBadge :scope="sourceForm.scope" />
            <span class="text-[10px] text-slate-500">作用域创建后不可更改</span>
          </div>
        </div>
        <input v-model="sourceForm.description" class="input" placeholder="说明（可选）" />
        <textarea
          v-model="sourceForm.authText"
          class="input min-h-16 font-mono text-xs"
          :placeholder="
            editingSourceId !== null
              ? sourceForm.authText
                ? '鉴权配置 JSON（已回显原值，可直接修改）'
                : '鉴权配置 JSON（留空则保持不变）'
              : '鉴权配置 JSON（可选），如 {&quot;headers&quot;: {&quot;Authorization&quot;: &quot;Bearer ...&quot;}}'
          "
        />
        <div class="flex justify-end gap-2">
          <button
            v-if="editingSourceId !== null"
            class="btn-ghost btn-xs"
            :disabled="loading"
            @click="resetSourceForm"
          >
            取消编辑
          </button>
          <button
            v-if="canInProject('capability:write')"
            class="btn-primary btn-xs"
            :disabled="loading"
            @click="submitSource"
          >
            {{ editingSourceId !== null ? '保存修改' : '新增数据源' }}
          </button>
        </div>
      </div>

      <div class="flex flex-wrap items-center gap-2 rounded-xl border border-line bg-white px-3 py-2 text-xs text-slate-600">
        <span class="font-medium text-slate-700">探活环境</span>
        <select v-model.number="probeEnvironmentId" class="input !w-64 !py-1 text-xs">
          <SelectButton />
          <option :value="null">不注入环境变量</option>
          <option v-for="env in probeEnvironments" :key="env.id" :value="env.id">
            {{ env.name }}（{{ env.code }}）
          </option>
        </select>
        <span class="text-[11px] text-slate-500">
          数据源地址/鉴权含 <code v-pre>{{VAR}}</code> 时，用所选环境变量渲染后再探活。
        </span>
      </div>

      <div class="card overflow-hidden">
        <div class="overflow-x-auto">
          <table class="table-shell min-w-[640px]">
          <thead>
            <tr>
              <th class="th w-[48%]">数据源</th>
              <th class="th w-[14%]">类型</th>
              <th class="th w-[16%]">探活</th>
              <th class="th w-[22%] text-right">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="item in sources" :key="item.id">
              <td class="td">
                <p class="text-sm text-slate-800">{{ item.name }}</p>
                <p class="font-mono text-[11px] text-slate-500">{{ item.code }}</p>
                <div class="mt-1"><ScopeBadge :scope="item.scope_type" /></div>
                <p class="truncate text-[11px] text-slate-500">{{ item.endpoint_url || '未配置地址' }}</p>
                <span
                  v-if="item.has_auth"
                  class="mt-1 inline-block rounded-full bg-sky-50 px-1.5 py-0.5 text-[10px] text-sky-700"
                >
                  已配置鉴权
                </span>
              </td>
              <td class="td text-xs text-slate-600">{{ enumLabel(DATA_SOURCE_KIND_LABELS, item.kind) }}</td>
              <td class="td text-xs">
                <span
                  class="rounded-full px-1.5 py-0.5 text-[10px] font-medium"
                  :class="
                    item.last_probe_status === 'OK'
                      ? 'bg-emerald-50 text-emerald-700'
                      : item.last_probe_status
                        ? 'bg-rose-50 text-rose-700'
                        : 'bg-slate-100 text-slate-600'
                  "
                >
                  {{ item.last_probe_status ? enumLabel(PROBE_STATUS_LABELS, item.last_probe_status) : '未探活' }}
                </span>
                <p v-if="item.last_probe_latency_ms !== null" class="mt-1 text-[11px] text-slate-500">
                  {{ item.last_probe_latency_ms }} ms
                </p>
              </td>
              <td class="td whitespace-nowrap text-right">
                <div class="inline-flex flex-wrap items-center justify-end gap-1.5">
                  <!-- ARCH-009：DataSource 物理库强绑定，彻底裁撤发布 / 提升 / 同步上游，仅保留 Fork / 影响面 / 软废弃 -->
                  <span v-if="item.upstream_updated" class="rounded-full bg-amber-50 px-1.5 py-0.5 text-[9px] font-semibold text-amber-700" :title="upstreamBadge(item)">上游已更新</span>
                  <RowActions :items="sourceRowActions(item)" />
                </div>
              </td>
            </tr>
            <tr v-if="!sources.length">
              <td class="td text-xs text-slate-500" colspan="4">暂无数据源</td>
            </tr>
          </tbody>
          </table>
        </div>
      </div>
    </div>

    <!-- ------------------------------------------------------- 取数能力 -->
    <div v-if="tab === 'capabilities'" class="space-y-4">
      <div class="card space-y-3 p-4">
        <div class="grid gap-2 sm:grid-cols-2">
          <input
            v-model="capabilityForm.key"
            class="input"
            :disabled="editingCapabilityId !== null"
            placeholder="能力键，如 bill_order_detail"
          />
          <input v-model="capabilityForm.name" class="input" placeholder="能力名称" />
          <select v-model.number="capabilityForm.source_id" class="input">
            <SelectButton />
            <option :value="null">未绑定数据源</option>
            <option v-for="item in sources" :key="item.id" :value="item.id">
              {{ item.name }}（{{ item.code }}）
            </option>
          </select>
          <input
            v-model="capabilityForm.param_binding"
            class="input"
            placeholder='参数映射 JSON，如 {"order_no":"order_no"}'
          />
          <ScopeSelect v-if="editingCapabilityId === null" v-model="capabilityForm.scope" />
          <div v-else class="flex items-center gap-2">
            <ScopeBadge :scope="capabilityForm.scope" />
            <span class="text-[10px] text-slate-500">作用域创建后不可更改</span>
          </div>
        </div>
        <textarea
          v-model="capabilityForm.query_text"
          class="input min-h-20 font-mono text-xs"
          placeholder="只读 Cypher 模板，如 MATCH (b:Bill {order_no: $order_no}) RETURN b.amount AS amount"
        />
        <input v-model="capabilityForm.description" class="input" placeholder="能力说明（可选）" />
        <div class="flex justify-end gap-2">
          <button
            v-if="editingCapabilityId !== null"
            class="btn-ghost btn-xs"
            :disabled="loading"
            @click="resetCapabilityForm"
          >
            取消编辑
          </button>
          <button
            v-if="canInProject('capability:write')"
            class="btn-primary btn-xs"
            :disabled="loading"
            @click="submitCapability"
          >
            {{ editingCapabilityId !== null ? '保存修改' : '新增能力' }}
          </button>
        </div>
      </div>

      <div class="card overflow-hidden">
        <div class="flex items-center justify-between border-b border-line-soft px-4 py-2.5 text-xs text-slate-600">
          <span class="font-medium text-ink">取数能力列表（{{ capabilities.length }}）</span>
          <label class="flex items-center gap-1.5">
            <input v-model="showInactiveCapabilities" type="checkbox" @change="loadCapabilities" />
            显示已停用 / 已废弃能力
          </label>
        </div>
        <div class="overflow-x-auto">
          <table class="table-shell min-w-[640px]">
          <thead>
            <tr>
              <th class="th w-[50%]">能力</th>
              <th class="th w-[10%]">版本</th>
              <th class="th w-[14%]">状态</th>
              <th class="th w-[26%] text-right">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="item in capabilities" :key="item.id">
              <td class="td">
                <p class="text-sm text-slate-800">{{ item.name }}</p>
                <p class="font-mono text-[11px] text-slate-500">{{ item.key }}</p>
                <div class="mt-1"><ScopeBadge :scope="item.scope_type" /></div>
                <p class="truncate font-mono text-[11px] text-slate-500">
                  {{ item.query_text || '未配置查询模板' }}
                </p>
              </td>
              <td class="td text-xs">v{{ item.version }}</td>
              <td class="td">
                <span
                  class="rounded-full px-1.5 py-0.5 text-[10px] font-medium"
                  :class="
                    item.status === 'CERTIFIED'
                      ? 'bg-emerald-50 text-emerald-700'
                      : 'bg-amber-50 text-amber-700'
                  "
                >
                  {{ enumLabel(CAPABILITY_STATUS_LABELS, item.status) }}
                </span>
              </td>
              <td class="td whitespace-nowrap text-right">
                <div class="inline-flex flex-wrap items-center justify-end gap-1.5">
                  <!-- Phase 2 协作：影响面 / Fork / 发布至域 / 同步上游 / 软废弃（按 source_code 跨阶段路由，不绑定物理库） -->
                  <span v-if="item.upstream_updated" class="rounded-full bg-amber-50 px-1.5 py-0.5 text-[9px] font-semibold text-amber-700" :title="upstreamBadge(item)">上游已更新</span>
                  <span v-if="isAssetPending('capabilities', item.id)" class="rounded-full bg-sky-50 px-1.5 py-0.5 text-[9px] font-semibold text-sky-700">审批中</span>
                  <RowActions :items="capabilityRowActions(item)" />
                </div>
              </td>
            </tr>
            <tr v-if="!capabilities.length">
              <td class="td text-xs text-slate-500" colspan="4">暂无能力</td>
            </tr>
          </tbody>
          </table>
        </div>
      </div>

      <div class="card space-y-3 p-4">
        <p class="text-sm font-medium text-slate-800">执行取证（生成 GoldQuery）</p>
        <div class="grid gap-2 sm:grid-cols-2 xl:grid-cols-[1fr_110px_1fr_1fr_auto]">
          <select v-model.number="evidenceForm.capability_id" class="input">
            <SelectButton />
            <option :value="null">选择能力</option>
            <option v-for="item in capabilities" :key="item.id" :value="item.id">
              {{ item.name }}
            </option>
          </select>
          <input
            v-model.number="evidenceForm.case_id"
            class="input"
            type="number"
            placeholder="用例 ID"
          />
          <select v-model.number="evidenceForm.environment_id" class="input">
            <SelectButton />
            <option :value="null">沿用用例环境</option>
            <option v-for="env in probeEnvironments" :key="env.id" :value="env.id">
              {{ env.name }}（{{ env.code }}）
            </option>
          </select>
          <input v-model="evidenceForm.factIdsText" class="input" placeholder="事实 ID，逗号分隔" />
          <button
            v-if="canInProject('capability:execute')"
            class="btn-primary btn-xs"
            :disabled="loading"
            @click="runEvidence"
          >
            执行取证
          </button>
        </div>
        <textarea
          v-model="evidenceForm.paramsText"
          class="input min-h-16 font-mono text-xs"
          placeholder='绑定参数 JSON，如 {"order_no": "A2024001"}'
        />
        <pre
          v-if="lastEvidence"
          class="max-h-64 overflow-auto rounded-lg bg-slate-900 p-3 text-[11px] text-slate-100"
        >{{ JSON.stringify(lastEvidence, null, 2) }}</pre>
      </div>

      <div class="card overflow-hidden">
        <div class="flex flex-wrap items-center justify-between gap-2 border-b border-slate-200 px-4 py-3">
          <div>
            <p class="text-sm font-medium text-slate-800">取证记录（GoldQuery）</p>
            <p class="mt-0.5 text-[11px] text-slate-500">
              共 {{ goldQueryTotal }} 条，展示最近 50 条；查询结果受数据源最大行数限制。
            </p>
          </div>
          <button class="btn-ghost btn-xs" :disabled="loading" @click="refreshGoldQueries">刷新</button>
        </div>
        <div class="overflow-x-auto">
          <table class="table-shell min-w-[640px]">
            <thead>
              <tr>
                <th class="th w-[10%]">用例</th>
                <th class="th w-[34%]">能力</th>
                <th class="th w-[18%]">来源</th>
                <th class="th w-[14%]">行数</th>
                <th class="th w-[24%]">执行时间</th>
              </tr>
            </thead>
            <tbody>
              <template v-for="item in goldQueries" :key="item.id">
                <tr
                  class="cursor-pointer"
                  @click="expandedGoldId = expandedGoldId === item.id ? null : item.id"
                >
                  <td class="td text-xs text-slate-700">#{{ item.case_id }}</td>
                  <td class="td text-xs">
                    <p class="truncate text-slate-800" :title="capabilityName(item.capability_id)">
                      {{ capabilityName(item.capability_id) }}
                    </p>
                    <p class="font-mono text-[11px] text-slate-500">
                      v{{ item.capability_version ?? '—' }}
                    </p>
                  </td>
                  <td class="td text-xs text-slate-600">
                    {{ enumLabel(GOLD_ORIGIN_LABELS, item.origin) }}
                  </td>
                  <td class="td text-xs">
                    {{ item.row_count }}
                    <span v-if="item.truncated" class="text-amber-600">（已截断）</span>
                  </td>
                  <td class="td text-xs text-slate-600">{{ formatDateTime(item.executed_at) }}</td>
                </tr>
                <tr v-if="expandedGoldId === item.id">
                  <td class="td bg-slate-50" colspan="5">
                    <div class="grid gap-3 lg:grid-cols-2">
                      <div>
                        <p class="text-[11px] font-medium text-slate-600">查询模板</p>
                        <pre class="mt-1 max-h-48 overflow-auto rounded-lg bg-slate-900 p-3 text-[11px] text-slate-100">{{ item.query_text || '—' }}</pre>
                      </div>
                      <div>
                        <p class="text-[11px] font-medium text-slate-600">绑定参数 / 结果行</p>
                        <pre class="mt-1 max-h-48 overflow-auto rounded-lg bg-slate-900 p-3 text-[11px] text-slate-100">{{ JSON.stringify({ params: item.template_params, columns: item.columns, rows: item.rows }, null, 2) }}</pre>
                      </div>
                    </div>
                  </td>
                </tr>
              </template>
              <tr v-if="!goldQueries.length">
                <td class="td text-xs text-slate-500" colspan="5">暂无取证记录</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </div>

    <BaseModal
      v-model="factDialogOpen"
      :title="FACT_ACTION_META[factAction].title"
      :subtitle="factTarget ? `${factTarget.label || factTarget.id} · ${factTarget.id}` : ''"
      width="md"
    >
      <div class="space-y-3">
        <p class="text-xs text-slate-500">{{ FACT_ACTION_META[factAction].hint }}</p>
        <label v-if="factAction !== 'PENDING'" class="space-y-1">
          <span class="text-[11px] text-slate-500">
            {{ factAction === 'WAIVED' ? '豁免原因（必填）' : '证据引用（可选）' }}
          </span>
          <textarea
            v-if="factAction === 'WAIVED'"
            v-model="factNote"
            class="input min-h-20"
            placeholder="如：历史数据不可回溯，由业务确认豁免"
          />
          <input
            v-else
            v-model="factEvidence"
            class="input"
            placeholder="如 gold_query:12、capability:bill_order_detail"
          />
        </label>
        <label v-if="factAction === 'VERIFIED'" class="space-y-1">
          <span class="text-[11px] text-slate-500">备注（可选）</span>
          <input v-model="factNote" class="input" placeholder="补充说明" />
        </label>
        <div class="rounded-lg bg-slate-50 px-3 py-2 text-[11px] text-slate-600">
          当前状态：
          <span class="font-medium">{{ factStatusMeta(factStatus(factTarget ?? ({} as FactAtomView))).label }}</span>
          · 操作人将记录为当前登录账号，并写入用例修改历史。
        </div>
      </div>
      <template #footer>
        <button class="btn-ghost btn-xs" :disabled="loading" @click="factDialogOpen = false">
          取消
        </button>
        <button
          v-if="canInProject('case:update')"
          class="btn-primary btn-xs"
          :disabled="loading"
          @click="submitFactDialog"
        >
          {{ FACT_ACTION_META[factAction].confirm }}
        </button>
      </template>
    </BaseModal>
  </div>
</template>
