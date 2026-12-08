<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { api } from '../../api'
import type { CaseImportAction, CaseImportConflict, CaseImportResult } from '../../api'
import ActionMenu from '../../components/ActionMenu.vue'
import type { ActionMenuItem } from '../../components/ActionMenu.vue'
import RowActions from '../../components/RowActions.vue'
import type { RowActionItem } from '../../components/RowActions.vue'
import BaseModal from '../../components/BaseModal.vue'
import EmptyState from '../../components/EmptyState.vue'
import PageHeader from '../../components/PageHeader.vue'
import PaginationBar from '../../components/PaginationBar.vue'
import ScheduleField from '../../components/ScheduleField.vue'
import StatusPill from '../../components/StatusPill.vue'
import TestCaseDrawer from '../components/TestCaseDrawer.vue'
import type {
  ApprovalPendingMapItem,
  CaseFlowSubmitResult,
  CasePayload,
  Environment,
  ModelConfig,
  PromptListItem,
  TestCase,
  UpstreamDiffResult,
  UpstreamUpdateItem,
} from '../../types'
import { errorMessage } from '../../utils/errors'
import { fetchAllPages, readPageSize, savePageSize } from '../../utils/pagination'
import {
  caseTypeLabel,
  formatDateTime,
  truncate,
} from '../../utils/format'
import {
  defaultSchedule,
  normalizeSchedule,
  schedulePayload,
  scheduleSummary,
  scheduleValidationError,
} from '../../utils/schedule'
import { useAuthStore } from '../../stores/auth'
import { useDebugStore } from '../../stores/debug'
import { useToastStore } from '../../stores/toast'
import { useWorkspaceStore } from '../../stores/workspace'
import { useCaseWorkbenchStore } from '../../stores/caseWorkbench'
import { caseWorkbenchApi } from '../../api/caseWorkbench'
import CaseExplorerSidebar from './CaseExplorerSidebar.vue'
import CaseWorkbenchToolbar from './CaseWorkbenchToolbar.vue'
import CaseInspectorAside from './CaseInspectorAside.vue'
import CaseCardWall from './CaseCardWall.vue'
import CaseFieldDrawer from './CaseFieldDrawer.vue'
import CaseSavedViewModal from './CaseSavedViewModal.vue'
import CaseCategoryModal from './CaseCategoryModal.vue'
import type {
  CaseCategory,
  CaseFieldDefinitionPayload,
  CaseSavedView,
} from '../../types'
import SelectButton from '../../components/SelectButton.vue'
import { usePermissions } from '../../composables/usePermissions'
import { useConfirm } from '../../composables/useConfirm'
import { isAbortError, useLatestRequest } from '../../composables/useLatestRequest'

const router = useRouter()
const toast = useToastStore()
const confirm = useConfirm()
const { canInProject } = usePermissions()
const auth = useAuthStore()
const debugStore = useDebugStore()
const workspace = useWorkspaceStore()
const workbench = useCaseWorkbenchStore()

const canUpdateCase = computed(() => canInProject('case:update') || workspace.can('case:update'))
const inspectorCase = ref<TestCase | null>(null)
const fieldDrawerOpen = ref(false)
const savedViewOpen = ref(false)
const categoryModalOpen = ref(false)
const categoryModalMode = ref<'create' | 'edit' | 'delete'>('create')
const categoryEditing = ref<CaseCategory | null>(null)
const categoryDefaultParent = ref<number | null>(null)

const isDevProject = computed(() => workspace.currentProject?.stage === 'DEV')
const isQaProject = computed(() => workspace.currentProject?.stage === 'QA')
const canPull = computed(() => canInProject('case_flow:pull') || workspace.can('case_flow:pull'))
const canSubmitPromotion = computed(
  () => canInProject('case_flow:promote_submit') || workspace.can('case_flow:promote_submit'),
)
const canMarkGolden = computed(
  () => canInProject('case:tier_golden') || workspace.can('case:tier_golden'),
)

const cases = ref<TestCase[]>([])
const total = ref(0)
const page = ref(1)
const PAGE_SIZE_OPTIONS = [20, 50, 100]
const pageSize = ref(readPageSize('cases.pageSize', 20, PAGE_SIZE_OPTIONS))
const keyword = ref('')
const tag = ref('')
const owner = ref('')
const caseType = ref('')
const status = ref('')
const gradingMode = ref('')
const reviewStatus = ref('')
const loading = ref(false)

const REVIEW_STATUS_META: Record<string, { label: string; className: string }> = {
  NOT_REQUIRED: { label: '无需评审', className: 'bg-slate-100 text-slate-600' },
  PENDING: { label: '待评审', className: 'bg-amber-50 text-amber-700' },
  APPROVED: { label: '已通过', className: 'bg-emerald-50 text-emerald-700' },
  REJECTED: { label: '已驳回', className: 'bg-rose-50 text-rose-700' },
}

function reviewMeta(status?: string | null): { label: string; className: string } {
  return REVIEW_STATUS_META[status ?? ''] ?? {
    label: status || '未设置',
    className: 'bg-slate-100 text-slate-600',
  }
}



const environments = ref<Environment[]>([])
const templates = ref<PromptListItem[]>([])
const models = ref<ModelConfig[]>([])

const drawerOpen = ref(false)
const copySource = ref<TestCase | null>(null)
const saving = ref(false)
const importInput = ref<HTMLInputElement | null>(null)
const importOpen = ref(false)
const importFile = ref<File | null>(null)
const importPreviewing = ref(false)
const importRunning = ref(false)
const importConflict = ref<CaseImportConflict>('upsert')
const importPreview = ref<CaseImportResult | null>(null)

const IMPORT_CONFLICT_OPTIONS: Array<{
  value: CaseImportConflict
  label: string
  hint: string
}> = [
  { value: 'upsert', label: '覆盖更新', hint: '编号已存在时按文件内容更新（推荐）' },
  { value: 'skip', label: '跳过', hint: '编号已存在时保持库里的记录不动' },
  { value: 'error', label: '报错', hint: '编号已存在时整条判为失败，只导入新用例' },
]

const IMPORT_ACTION_META: Record<
  CaseImportAction,
  { label: string; className: string }
> = {
  created: { label: '新增', className: 'bg-emerald-50 text-emerald-700' },
  updated: { label: '更新', className: 'bg-indigo-50 text-indigo-700' },
  skipped: { label: '跳过', className: 'bg-amber-50 text-amber-700' },
  failed: { label: '失败', className: 'bg-rose-50 text-rose-700' },
}

const importBusy = computed(() => importPreviewing.value || importRunning.value)
const importConflictHint = computed(
  () => IMPORT_CONFLICT_OPTIONS.find((option) => option.value === importConflict.value)?.hint ?? '',
)
const importStats = computed(() => {
  const preview = importPreview.value
  if (!preview) return []
  return [
    { label: '文件条数', value: preview.total, className: 'text-ink' },
    { label: '新增', value: preview.created, className: 'text-emerald-600' },
    { label: '更新', value: preview.updated, className: 'text-indigo-600' },
    { label: '跳过', value: preview.skipped, className: 'text-amber-600' },
    {
      label: '失败',
      value: preview.failed,
      className: preview.failed ? 'text-rose-600' : 'text-slate-400',
    },
  ]
})
const importHasWrites = computed(() => {
  const preview = importPreview.value
  return !!preview && preview.created + preview.updated > 0
})

// ---------------------------------------------------------------- Phase 4 流转
const upstreamUpdates = ref<Record<number, UpstreamUpdateItem>>({})
const pendingMap = ref<Record<number, ApprovalPendingMapItem>>({})

const diffOpen = ref(false)
const diffLoading = ref(false)
const diffData = ref<UpstreamDiffResult | null>(null)
const diffSyncing = ref(false)
const diffIgnoreReason = ref('')

const flowOpen = ref(false)
const flowDirection = ref<'DEV_TO_QA' | 'QA_TO_DEV'>('DEV_TO_QA')
const flowSubmitting = ref(false)
const flowNote = ref('')
const flowTraceUid = ref('')
const flowTargetIds = ref<number[]>([])
const flowSkippedSummary = ref({ inFlight: 0, statusInvalid: 0 })
const flowResultOpen = ref(false)
const flowResults = ref<CaseFlowSubmitResult[]>([])
const flowResultDirection = ref<'DEV_TO_QA' | 'QA_TO_DEV'>('DEV_TO_QA')

const upstreamUpdateList = computed(() => Object.values(upstreamUpdates.value))

const FLOW_BADGE_META: Record<string, { label: string; className: string }> = {
  PENDING: { label: '审批中', className: 'bg-indigo-50 text-indigo-700 border border-indigo-200' },
  CHANGES_REQUESTED: { label: '退回修改', className: 'bg-orange-50 text-orange-700 border border-orange-200' },
  STALE: { label: '源已漂移', className: 'bg-fuchsia-50 text-fuchsia-700 border border-fuchsia-200' },
}

function flowBadgeFor(item: TestCase): {
  label: string
  className: string
  flow: ApprovalPendingMapItem
} | null {
  const flow = pendingMap.value[item.id]
  if (!flow) return null
  if (flow.status === 'PENDING') {
    return {
      label: flow.kind === 'CASE_TRANSFER' ? '下发审批中' : '晋级审批中',
      className: FLOW_BADGE_META.PENDING.className,
      flow,
    }
  }
  const meta = FLOW_BADGE_META[flow.status] ?? {
    label: flow.status,
    className: 'bg-slate-100 text-slate-600',
  }
  return { ...meta, flow }
}

function openFlowApproval(flow: ApprovalPendingMapItem): void {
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

async function loadPendingMap(items: TestCase[]): Promise<void> {
  const ids = items.map((item) => item.id)
  if (!ids.length) return
  try {
    const data = await api.approvals.pendingMap('test_case', ids, { includeActionable: true })
    const next = { ...pendingMap.value }
    for (const id of ids) delete next[id]
    for (const [key, value] of Object.entries(data.items ?? {})) {
      next[Number(key)] = value
    }
    pendingMap.value = next
  } catch {
    // 在途状态获取失败不阻断列表展示
  }
}

function isFlowStatusEligible(direction: 'DEV_TO_QA' | 'QA_TO_DEV', caseStatus?: string | null): boolean {
  const normalized = String(caseStatus || 'ACTIVE').toUpperCase()
  return direction === 'DEV_TO_QA' ? normalized === 'ACTIVE' : normalized !== 'DISABLED'
}

function hasUpstreamUpdate(item: TestCase): boolean {
  return !!upstreamUpdates.value[item.id]
}

async function loadUpstreamUpdates(): Promise<void> {
  upstreamUpdates.value = {}
  if (!isDevProject.value || !canPull.value) return
  try {
    const rows = await api.caseFlow.upstreamUpdates()
    upstreamUpdates.value = Object.fromEntries(rows.map((row) => [row.dev_case_id, row]))
  } catch {
    // 上游版本检查失败不阻塞用例列表。
  }
}

async function openUpstreamDiffById(caseId: number): Promise<void> {
  diffOpen.value = true
  diffLoading.value = true
  diffData.value = null
  diffIgnoreReason.value = ''
  try {
    diffData.value = await api.caseFlow.upstreamDiff(caseId)
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    diffLoading.value = false
  }
}

async function openUpstreamDiff(item: TestCase): Promise<void> {
  await openUpstreamDiffById(item.id)
}

async function ignoreUpstreamVersion(): Promise<void> {
  const data = diffData.value
  if (!data) return
  try {
    await api.caseFlow.ignoreUpstream(data.dev_case_id, diffIgnoreReason.value)
    toast.success('已忽略该上游版本，本地调测稿保持不变')
    diffOpen.value = false
    diffIgnoreReason.value = ''
    await loadUpstreamUpdates()
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

function openFlowModal(direction: 'DEV_TO_QA' | 'QA_TO_DEV', item?: TestCase): void {
  const rawIds = item ? [item.id] : [...selectedIds.value]
  if (!rawIds.length) {
    toast.error(direction === 'DEV_TO_QA' ? '请先勾选要提交到 QA 的 Dev 用例' : '请先勾选要下发到 DEV 的 QA 用例')
    return
  }
  const statusMap: Record<number, string> = { ...selectedStatus.value }
  if (item) statusMap[item.id] = item.status
  for (const row of cases.value) {
    if (!statusMap[row.id]) statusMap[row.id] = row.status
  }

  let inFlight = 0
  let statusInvalid = 0
  const eligible: number[] = []
  for (const id of rawIds) {
    if (pendingMap.value[id]) {
      inFlight += 1
      continue
    }
    if (!isFlowStatusEligible(direction, statusMap[id])) {
      statusInvalid += 1
      continue
    }
    eligible.push(id)
  }
  if (!eligible.length) {
    const reasons: string[] = []
    if (inFlight) reasons.push(`${inFlight} 条已在流转审批中`)
    if (statusInvalid) {
      reasons.push(
        direction === 'DEV_TO_QA'
          ? `${statusInvalid} 条非启用（ACTIVE）状态`
          : `${statusInvalid} 条已停用（DISABLED）`,
      )
    }
    toast.error(`没有可提交流转的用例：${reasons.join('，')}`)
    return
  }
  flowDirection.value = direction
  flowTargetIds.value = eligible
  flowSkippedSummary.value = { inFlight, statusInvalid }
  flowNote.value = ''
  flowTraceUid.value = ''
  flowResults.value = []
  flowOpen.value = true
}

async function submitFlow(): Promise<void> {
  flowSubmitting.value = true
  const direction = flowDirection.value
  try {
    const payload = {
      source_case_ids: flowTargetIds.value,
      note: flowNote.value.trim() || null,
      attached_trace_uid: flowTraceUid.value.trim() || null,
    }
    const results =
      direction === 'DEV_TO_QA'
        ? await api.caseFlow.submitPromotions(payload)
        : await api.caseFlow.submitTransfer(payload)
    flowResults.value = results
    flowResultDirection.value = direction
    flowOpen.value = false
    flowResultOpen.value = true
    clearSelection()
    await Promise.all([loadCases(), loadUpstreamUpdates()])
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    flowSubmitting.value = false
  }
}

async function copyFromFlowResult(res: CaseFlowSubmitResult): Promise<void> {
  const sourceId = res.source_case_id
  if (!sourceId) return
  const existing = cases.value.find((row) => row.id === sourceId)
  try {
    const target = existing ?? (await api.cases.get(sourceId))
    flowResultOpen.value = false
    openCopy(target)
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

function hasCodeDuplicateIssue(res: CaseFlowSubmitResult): boolean {
  return (res.gate_report?.gates ?? []).some(
    (gate) => !gate.passed && Boolean(gate.details?.code_duplicate),
  )
}

async function toggleGolden(item: TestCase): Promise<void> {
  const target = item.case_tier === 'QA_GOLDEN' ? 'QA_BASELINE' : 'QA_GOLDEN'
  try {
    await api.cases.setTier(item.id, target)
    toast.success(target === 'QA_GOLDEN' ? '已标记为黄金集' : '已恢复为基准集')
    await loadCases()
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

function tierLabel(tier?: string | null): string {
  if (tier === 'QA_GOLDEN') return '黄金集'
  if (tier === 'QA_BASELINE') return '基准集'
  return '开发稿'
}

function tierClass(tier?: string | null): string {
  if (tier === 'QA_GOLDEN') return 'bg-amber-50 text-amber-700'
  if (tier === 'QA_BASELINE') return 'bg-sky-50 text-sky-700'
  return 'bg-slate-100 text-slate-600'
}

const selectedIds = ref<number[]>([])
// 记录已选用例的状态：勾选现在对所有状态开放（方便批量删除），
// 批量执行只取其中启用（ACTIVE）的用例。
const selectedStatus = ref<Record<number, string>>({})
const batchDeleting = ref(false)
const batchOpen = ref(false)
const batchCreating = ref(false)
const allActiveCount = ref(0)
const allActiveLoading = ref(false)
const batchForm = reactive({
  name: '',
  environment_id: null as number | null,
  scope: 'SELECTED' as 'SELECTED' | 'ALL_ACTIVE',
  concurrency: 3,
  qps_limit: 5,
  retry_on_error: true,
  max_error_retries: 2,
  retry_backoff_seconds: 3,
  enable_self_check: false,
  auto_start: true,
  schedule: defaultSchedule(),
})

const selectedActiveIds = computed(() =>
  selectedIds.value.filter((id) => (selectedStatus.value[id] ?? 'ACTIVE') === 'ACTIVE'),
)

const selectedNonExecutableCount = computed(
  () => selectedIds.value.length - selectedActiveIds.value.length,
)

const batchScopeCount = computed(() =>
  batchForm.scope === 'ALL_ACTIVE' ? allActiveCount.value : selectedActiveIds.value.length,
)

const pageAllSelected = computed(
  () =>
    cases.value.length > 0 &&
    cases.value.every((item) => selectedIds.value.includes(item.id)),
)

const pageSelectableCount = computed(() => cases.value.length)

const pageCount = computed(() => Math.max(1, Math.ceil(total.value / pageSize.value)))

const typeCount = computed(() => ({
  single: cases.value.filter((item) => item.case_type === 'SINGLE').length,
  static: cases.value.filter((item) => item.case_type === 'STATIC_MULTI').length,
  dynamic: cases.value.filter((item) => item.case_type === 'DYNAMIC_MULTI').length,
}))

/** 首次加载时先渲染骨架行（按每页条数占位），避免表格从 0 行突变导致布局跳动。 */
const skeletonRowCount = computed(() => Math.min(pageSize.value, 10))

async function loadOptions(): Promise<void> {
  try {
    const [envPage, templatePage, modelPage] = await Promise.all([
      canInProject('environment:read')
        ? api.environments.list({ page_size: 200 }).catch(() => ({ items: [] as Environment[] }))
        : Promise.resolve({ items: [] as Environment[] }),
      canInProject('prompt:read')
        ? api.prompts.list({ page_size: 200 }).catch(() => ({ items: [] as PromptListItem[] }))
        : Promise.resolve({ items: [] as PromptListItem[] }),
      canInProject('model:read')
        ? api.models.list({ page_size: 200 }).catch(() => ({ items: [] as ModelConfig[] }))
        : Promise.resolve({ items: [] as ModelConfig[] }),
    ])
    environments.value = envPage.items
    templates.value = templatePage.items
    models.value = modelPage.items
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

const casesLatest = useLatestRequest()

async function loadCases(): Promise<boolean> {
  const run = casesLatest.begin()
  loading.value = true
  try {
    const pageData = await api.cases.list(
      {
        page: page.value,
        page_size: pageSize.value,
        keyword: keyword.value.trim() || workbench.config.filters.keyword.trim() || undefined,
        tag: tag.value.trim() || undefined,
        owner: owner.value.trim() || undefined,
        case_type: caseType.value || undefined,
        status: status.value || undefined,
        grading_mode: gradingMode.value || undefined,
        review_status: reviewStatus.value || undefined,
        category_id: workbench.config.filters.categoryId ?? undefined,
        include_descendants: workbench.config.filters.includeDescendants,
        uncategorized: workbench.config.filters.uncategorized || undefined,
        case_tier: workbench.config.filters.caseTier || undefined,
        risk_level: workbench.config.filters.riskLevel || undefined,
        exec_env_id: workbench.config.filters.execEnvId ?? undefined,
        exec_status: workbench.config.filters.execStatus || undefined,
        lucky_pass_only: workbench.config.filters.luckyPassOnly || undefined,
        custom_filters:
          Object.keys(workbench.config.filters.customFilters).length > 0
            ? JSON.stringify(workbench.config.filters.customFilters)
            : undefined,
        sort_by: workbench.config.sortBy,
        sort_dir: workbench.config.sortDir,
      },
      run.signal,
    )
    if (!run.isLatest()) return false
    cases.value = pageData.items
    total.value = pageData.total
    rememberSelectedStatus(pageData.items)
    void loadPendingMap(pageData.items)
    if (cases.value.length === 0 && page.value > 1) {
      page.value -= 1
      await loadCases()
    }
    return true
  } catch (exc) {
    if (!run.isLatest() || isAbortError(exc)) return false
    toast.error(errorMessage(exc))
    return false
  } finally {
    if (run.isLatest()) loading.value = false
  }
}

function rememberSelectedStatus(items: TestCase[]): void {
  if (!selectedIds.value.length) return
  const selected = new Set(selectedIds.value)
  const next = { ...selectedStatus.value }
  for (const item of items) {
    if (selected.has(item.id)) next[item.id] = item.status
  }
  selectedStatus.value = next
}

async function refreshCases(): Promise<void> {
  if (await loadCases()) toast.success('刷新成功')
}

function applyFilters(): void {
  clearSelection()
  page.value = 1
  void loadCases()
}

function filterByTag(value: string): void {
  tag.value = value
  clearSelection()
  page.value = 1
  void loadCases()
}

function filterByOwner(value: string): void {
  owner.value = value
  clearSelection()
  page.value = 1
  void loadCases()
}

function clearTagFilter(): void {
  tag.value = ''
  clearSelection()
  page.value = 1
  void loadCases()
}

function resetFilters(): void {
  keyword.value = ''
  tag.value = ''
  owner.value = ''
  caseType.value = ''
  status.value = ''
  gradingMode.value = ''
  reviewStatus.value = ''
  clearSelection()
  page.value = 1
  void loadCases()
}

function openCreate(): void {
  copySource.value = null
  drawerOpen.value = true
}

function openCopy(item: TestCase): void {
  copySource.value = item
  drawerOpen.value = true
}

function openDetail(item: TestCase): void {
  void router.push({ name: 'case-detail', params: { id: String(item.id) } })
}

async function submitCase(payload: CasePayload): Promise<void> {
  saving.value = true
  try {
    const created = await api.cases.create(payload)
    toast.success(`用例 ${created.code} 已创建`)
    drawerOpen.value = false
    copySource.value = null
    await loadCases()
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    saving.value = false
  }
}

function debugCase(item: TestCase): void {
  // 请求生命周期归全局 debug store：跨页面保持「调试中」防重复发起；
  // 完成时仍在本页 → 自动跳转 trace；已离开 → 底部胶囊常驻提示
  void debugStore.run({
    id: item.id,
    code: item.code,
    environmentId: item.environment_id,
  })
}

function caseRowActions(item: TestCase): RowActionItem[] {
  const items: RowActionItem[] = []
  const flow = pendingMap.value[item.id]

  if (canInProject('case:debug')) {
    const running = debugStore.isRunning(item.id)
    items.push({
      key: 'debug',
      label: running ? '调试中…' : '调试',
      tone: 'primary',
      disabled: running,
      onSelect: () => debugCase(item),
    })
  }

  if (canInProject('case:create')) {
    items.push({
      key: 'copy',
      label: '复制',
      onSelect: () => openCopy(item),
    })
  }

  if (isQaProject.value && canMarkGolden.value) {
    items.push({
      key: 'golden',
      label: item.case_tier === 'QA_GOLDEN' ? '取消黄金集' : '设为黄金集',
      onSelect: () => void toggleGolden(item),
    })
  }

  if (isDevProject.value && canPull.value && item.upstream_case_id) {
    items.push({
      key: 'upstream_diff',
      label: '对比 QA 变更',
      onSelect: () => void openUpstreamDiff(item),
    })
  }

  if (flow) {
    items.push({
      key: 'view_flow',
      label: flow.status === 'PENDING' ? '查看流转单' : '查看退回/漂移单',
      disabled: flow.can_open === false,
      title:
        flow.can_open === false
          ? `由 ${flow.requested_by_name ?? '团队成员'} 发起审批中`
          : flow.title,
      onSelect: () => openFlowApproval(flow),
    })
  }

  if (isDevProject.value && canSubmitPromotion.value) {
    const eligible = !flow && isFlowStatusEligible('DEV_TO_QA', item.status)
    items.push({
      key: 'promotion',
      label: '提交到 QA',
      disabled: !eligible,
      title: flow
        ? '该用例已有在途或待处理流转单，不能重复提交'
        : !isFlowStatusEligible('DEV_TO_QA', item.status)
          ? '仅启用（ACTIVE）用例可提交到 QA'
          : '提交至 QA 团队审批（先运行五道门禁）',
      onSelect: () => openFlowModal('DEV_TO_QA', item),
    })
  }

  if (isQaProject.value && canSubmitPromotion.value) {
    const eligible = !flow && isFlowStatusEligible('QA_TO_DEV', item.status)
    items.push({
      key: 'transfer_to_dev',
      label: '下发到 DEV',
      disabled: !eligible,
      title: flow
        ? '该用例已有在途或待处理流转单，不能重复提交'
        : !isFlowStatusEligible('QA_TO_DEV', item.status)
          ? '已停用（DISABLED）用例不可下发'
          : '下发至 DEV 团队等待审批合入',
      onSelect: () => openFlowModal('QA_TO_DEV', item),
    })
  }

  return items
}

/** 页头「跨团队流转」菜单：把原先平铺的流转按钮收敛为二级入口，避免页头堆满按钮。 */
const flowMenuItems = computed<ActionMenuItem[]>(() => {
  const items: ActionMenuItem[] = []
  const selectedCount = selectedIds.value.length

  if (isQaProject.value && canSubmitPromotion.value) {
    items.push({
      key: 'transfer_to_dev',
      label: selectedCount ? `下发到 DEV（${selectedCount}）` : '下发到 DEV',
      disabled: !selectedCount,
      title: selectedCount
        ? '将选中的 QA 用例下发至 DEV 团队，等待审批合入'
        : '请先勾选要下发到 DEV 的 QA 用例',
      onSelect: () => openFlowModal('QA_TO_DEV'),
    })
  }

  if (isDevProject.value && canSubmitPromotion.value) {
    items.push({
      key: 'promotion',
      label: selectedCount ? `提交到 QA（${selectedCount}）` : '提交到 QA',
      disabled: !selectedCount,
      title: selectedCount
        ? '将选中的 DEV 用例提交 QA 评审（先跑五道门禁）'
        : '请先勾选要提交到 QA 的 DEV 用例',
      onSelect: () => openFlowModal('DEV_TO_QA'),
    })
  }

  return items
})

/** 页头「导入 / 导出」菜单。 */
const ioMenuItems = computed<ActionMenuItem[]>(() => {
  const items: ActionMenuItem[] = []
  if (canInProject('case:import')) {
    items.push({ key: 'import', label: '导入 Excel', onSelect: triggerImport })
  }
  if (canInProject('case:export')) {
    items.push({ key: 'export', label: '导出 Excel', onSelect: () => void exportCases() })
  }
  return items
})

function triggerImport(): void {
  importInput.value?.click()
}

async function onImport(event: Event): Promise<void> {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  // 先清空，允许用户再次选择同一个文件
  input.value = ''
  if (!file) return
  importFile.value = file
  importConflict.value = 'upsert'
  importPreview.value = null
  importOpen.value = true
  await previewImport()
}

async function previewImport(): Promise<void> {
  const file = importFile.value
  if (!file) return
  importPreviewing.value = true
  try {
    importPreview.value = await api.cases.importFile(file, {
      dryRun: true,
      onConflict: importConflict.value,
    })
  } catch (exc) {
    importPreview.value = null
    toast.error(errorMessage(exc))
  } finally {
    importPreviewing.value = false
  }
}

async function changeConflict(value: CaseImportConflict): Promise<void> {
  if (importConflict.value === value) return
  importConflict.value = value
  await previewImport()
}

function importActionMeta(action: CaseImportAction): { label: string; className: string } {
  return IMPORT_ACTION_META[action]
}

async function confirmImport(): Promise<void> {
  const file = importFile.value
  if (!file) return
  importRunning.value = true
  try {
    const result = await api.cases.importFile(file, {
      dryRun: false,
      onConflict: importConflict.value,
    })
    const parts = [`新增 ${result.created}`, `更新 ${result.updated}`]
    if (result.skipped) parts.push(`跳过 ${result.skipped}`)
    parts.push(`失败 ${result.failed}`)
    toast.success(`导入完成：${parts.join('，')}`)
    if (result.errors.length) {
      toast.error(
        result.errors
          .slice(0, 3)
          .map((item) => `第 ${item.row} 条：${item.message}`)
          .join('\n'),
      )
    }
    importOpen.value = false
    await loadCases()
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    importRunning.value = false
  }
}

async function exportCases(): Promise<void> {
  try {
    await api.cases.export({
      case_type: caseType.value || undefined,
      status: status.value || undefined,
      tag: tag.value.trim() || undefined,
      grading_mode: gradingMode.value || undefined,
      review_status: reviewStatus.value || undefined,
      owner: owner.value.trim() || undefined,
      keyword: keyword.value.trim() || undefined,
    })
    toast.success('已导出当前筛选结果（Excel）')
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

// ---------------------------------------------------------------- 批量执行
function setSelectedStatus(ids: number[], status: string | null): void {
  const next = { ...selectedStatus.value }
  for (const id of ids) {
    if (status) next[id] = status
    else delete next[id]
  }
  selectedStatus.value = next
}

function toggleSelect(item: TestCase): void {
  const index = selectedIds.value.indexOf(item.id)
  if (index >= 0) {
    selectedIds.value.splice(index, 1)
    setSelectedStatus([item.id], null)
    return
  }
  selectedIds.value.push(item.id)
  setSelectedStatus([item.id], item.status)
}

async function togglePageSelection(): Promise<void> {
  // 标题栏复选框代表“当前筛选结果”：勾选即跨分页全选，取消则清空全部选择。
  if (pageAllSelected.value) {
    clearSelection()
    return
  }
  await selectAllFiltered()
}

const selectingAll = ref(false)

async function selectAllFiltered(): Promise<void> {
  if (selectingAll.value) return
  selectingAll.value = true
  try {
    const batchSize = 200
    const query = {
      keyword: keyword.value.trim() || undefined,
      tag: tag.value.trim() || undefined,
      owner: owner.value.trim() || undefined,
      case_type: caseType.value || undefined,
      status: status.value || undefined,
      grading_mode: gradingMode.value || undefined,
      review_status: reviewStatus.value || undefined,
    }
    // 剩余页分批并行拉取（原先 while 循环逐页串行）。
    const all = await fetchAllPages(
      (page) => api.cases.list({ page, page_size: batchSize, ...query }),
      batchSize,
    )
    const ids = all.map((item) => item.id)
    selectedIds.value = Array.from(new Set([...selectedIds.value, ...ids]))
    const next = { ...selectedStatus.value }
    for (const item of all) next[item.id] = item.status
    selectedStatus.value = next
    toast.success(`已选中 ${ids.length} 条筛选结果（批量执行仅会执行其中启用用例）`)
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    selectingAll.value = false
  }
}

function clearSelection(): void {
  selectedIds.value = []
  selectedStatus.value = {}
}

async function batchDeleteCases(): Promise<void> {
  const count = selectedIds.value.length
  if (!count) return
  const ok = await confirm({
    title: '批量删除用例',
    message: `确定删除选中的 ${count} 条用例吗？`,
    detail: '删除为软删除，历史执行记录会保留；删除后无法在用例列表中恢复。',
    confirmText: '删除',
    icon: 'trash',
  })
  if (!ok) return
  batchDeleting.value = true
  try {
    const result = await api.cases.batchDelete({ ids: [...selectedIds.value] })
    toast.success(result.message)
    clearSelection()
    await loadCases()
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    batchDeleting.value = false
  }
}

async function loadAllActiveCount(): Promise<void> {
  allActiveLoading.value = true
  try {
    const data = await api.cases.list({ page: 1, page_size: 1, status: 'ACTIVE' })
    allActiveCount.value = data.total
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    allActiveLoading.value = false
  }
}

function openBatch(): void {
  if (selectedIds.value.length > 0 && selectedActiveIds.value.length === 0) {
    toast.error('已选用例均未启用，无法批量执行；请改选启用用例或使用「全部启用用例」')
    return
  }
  const stamp = new Date()
  batchForm.name = `批量执行 ${stamp.getMonth() + 1}/${stamp.getDate()} ${String(stamp.getHours()).padStart(2, '0')}:${String(stamp.getMinutes()).padStart(2, '0')}`
  batchForm.environment_id = null
  batchForm.scope = selectedActiveIds.value.length > 0 ? 'SELECTED' : 'ALL_ACTIVE'
  batchForm.concurrency = 3
  batchForm.qps_limit = 5
  batchForm.retry_on_error = true
  batchForm.max_error_retries = 2
  batchForm.retry_backoff_seconds = 3
  batchForm.enable_self_check = false
  batchForm.auto_start = true
  batchForm.schedule = defaultSchedule()
  batchOpen.value = true
  void loadAllActiveCount()
}

async function submitBatch(): Promise<void> {
  if (!batchForm.name.trim()) {
    toast.error('请填写任务名称')
    return
  }
  if (batchForm.scope === 'SELECTED' && selectedActiveIds.value.length === 0) {
    toast.error('请先勾选启用用例，或将执行范围切换为「全部启用用例」')
    return
  }
  if (batchForm.scope === 'ALL_ACTIVE' && allActiveCount.value === 0) {
    toast.error('用例库中没有启用用例，无法批量执行')
    return
  }
  const scheduleError = scheduleValidationError(batchForm.schedule)
  if (scheduleError) {
    toast.error(scheduleError)
    return
  }
  batchCreating.value = true
  try {
    const normalizedSchedule = normalizeSchedule(batchForm.schedule)
    const created = await api.tasks.create({
      name: batchForm.name.trim(),
      environment_id: batchForm.environment_id,
      case_scope: batchForm.scope,
      case_ids: batchForm.scope === 'SELECTED' ? [...selectedActiveIds.value] : [],
      concurrency: batchForm.concurrency,
      qps_limit: batchForm.qps_limit,
      retry_on_env_error: batchForm.retry_on_error,
      max_env_retries: batchForm.max_error_retries,
      retry_on_error: batchForm.retry_on_error,
      max_error_retries: batchForm.max_error_retries,
      retry_backoff_seconds: batchForm.retry_backoff_seconds,
      enable_self_check: batchForm.enable_self_check,
      repeat_rounds: normalizedSchedule.repeatRounds,
      ...schedulePayload(normalizedSchedule),
      auto_start: normalizedSchedule.type === 'IMMEDIATE' && batchForm.auto_start,
    })
    const scheduled = created.schedule_type !== 'IMMEDIATE'
    toast.success(
      scheduled
        ? `定时任务 ${created.code} 已登记：${scheduleSummary(normalizedSchedule)}，共 ${created.total_cases} 条用例`
        : `批量任务 ${created.code} 已创建，共 ${created.total_cases} 条用例`,
    )
    batchOpen.value = false
    clearSelection()
    await router.push({ name: 'task-detail', params: { id: String(created.id) } })
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    batchCreating.value = false
  }
}

function goPage(next: number): void {
  if (next < 1 || next > pageCount.value) return
  page.value = next
  void loadCases()
}

function changePageSize(size: number): void {
  pageSize.value = size
  savePageSize('cases.pageSize', size)
  page.value = 1
  void loadCases()
}

// ---------------------------------------------------------------- ARCH-010 工作台
function reloadWorkbench(): void {
  page.value = 1
  void loadCases()
}

function onCategorySelect(categoryId: number | null, uncategorized = false): void {
  workbench.selectCategory(categoryId, uncategorized)
  reloadWorkbench()
}

function openCategoryCreate(parentId: number | null = null): void {
  categoryModalMode.value = 'create'
  categoryEditing.value = null
  categoryDefaultParent.value = parentId
  categoryModalOpen.value = true
}

function openCategoryEdit(category: CaseCategory): void {
  categoryModalMode.value = 'edit'
  categoryEditing.value = category
  categoryModalOpen.value = true
}

function openCategoryDelete(category: CaseCategory): void {
  categoryModalMode.value = 'delete'
  categoryEditing.value = category
  categoryModalOpen.value = true
}

async function refreshWorkbenchMeta(): Promise<void> {
  await workbench.loadMeta()
  reloadWorkbench()
}

async function submitCategory(payload: Record<string, unknown>): Promise<void> {
  try {
    if (categoryModalMode.value === 'create') {
      await caseWorkbenchApi.createCategory({
        name: String(payload.name ?? ''),
        parent_id: (payload.parent_id as number | null | undefined) ?? null,
        color: (payload.color as string | null | undefined) ?? null,
      })
      toast.success('分类已创建')
    } else if (categoryModalMode.value === 'edit' && categoryEditing.value) {
      await caseWorkbenchApi.updateCategory(categoryEditing.value.id, {
        name: String(payload.name ?? ''),
        color: (payload.color as string | null | undefined) ?? null,
      })
      toast.success('分类已更新')
    }
    categoryModalOpen.value = false
    await refreshWorkbenchMeta()
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

async function deleteCategory(payload: {
  strategy: 'uncategorize' | 'move_parent' | 'move_target'
  target_category_id: number | null
}): Promise<void> {
  if (!categoryEditing.value) return
  try {
    const result = await caseWorkbenchApi.deleteCategory(categoryEditing.value.id, payload)
    toast.success(`分类已删除，迁移用例 ${result.moved_cases} 条`)
    categoryModalOpen.value = false
    if (workbench.config.filters.categoryId === categoryEditing.value.id) {
      workbench.selectCategory(null, false)
    }
    await refreshWorkbenchMeta()
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

async function moveCategory(categoryId: number, targetParentId: number | null): Promise<void> {
  try {
    await caseWorkbenchApi.moveCategory(categoryId, targetParentId)
    await refreshWorkbenchMeta()
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

function onFilterPatch(patch: Partial<typeof workbench.config.filters>): void {
  Object.assign(workbench.config.filters, patch)
  reloadWorkbench()
}

function onConfigPatch(patch: Partial<typeof workbench.config>): void {
  Object.assign(workbench.config, patch)
  if (patch.sortBy || patch.sortDir) reloadWorkbench()
}

function resetWorkbenchFilters(): void {
  Object.assign(workbench.config.filters, {
    keyword: '',
    categoryId: null,
    includeDescendants: true,
    uncategorized: false,
    caseTier: '',
    riskLevel: '',
    execEnvId: null,
    execStatus: '',
    luckyPassOnly: false,
    customFilters: {},
  })
  reloadWorkbench()
}

function applySavedView(view: CaseSavedView): void {
  workbench.applyView(view)
  savedViewOpen.value = false
  reloadWorkbench()
}

async function saveWorkbenchView(payload: {
  name: string
  scope: 'PERSONAL' | 'TEAM'
  description?: string | null
}): Promise<void> {
  try {
    await workbench.saveView(payload)
    toast.success('视图已保存')
    savedViewOpen.value = false
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

async function copySavedView(id: number): Promise<void> {
  try {
    await workbench.copyView(id)
    toast.success('视图已复制')
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

async function removeSavedView(id: number): Promise<void> {
  try {
    await workbench.deleteView(id)
    toast.success('视图已删除')
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

async function setDefaultSavedView(id: number | null): Promise<void> {
  try {
    await workbench.setDefaultView(id)
    toast.success(id ? '已设为默认视图' : '已清除默认视图')
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

async function exportSavedView(id: number): Promise<void> {
  try {
    const data = await caseWorkbenchApi.exportView(id)
    const blob = new Blob([JSON.stringify(data.payload, null, 2)], { type: 'application/json' })
    const url = URL.createObjectURL(blob)
    const link = document.createElement('a')
    link.href = url
    link.download = `case-view-${id}.json`
    link.click()
    URL.revokeObjectURL(url)
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

async function importSavedView(
  payload: Record<string, unknown>,
  scope: 'PERSONAL' | 'TEAM',
): Promise<void> {
  try {
    await workbench.importView(payload, scope)
    toast.success('视图已导入')
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

async function createCustomField(payload: CaseFieldDefinitionPayload): Promise<void> {
  try {
    await caseWorkbenchApi.createField(payload)
    toast.success('自定义字段已创建')
    await refreshWorkbenchMeta()
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

async function removeCustomField(id: number): Promise<void> {
  try {
    await caseWorkbenchApi.deleteField(id)
    toast.success('自定义字段已软删除')
    await refreshWorkbenchMeta()
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

function inspectCase(item: TestCase): void {
  inspectorCase.value = item
}

function closeInspector(): void {
  inspectorCase.value = null
}

function openCaseFromInspector(item: TestCase): void {
  void router.push(`/cases/${item.id}`)
}

function traceFromInspector(executionId: number): void {
  void router.push(`/trace?execution=${executionId}`)
}

watch(
  () => [
    workbench.config.filters.categoryId,
    workbench.config.filters.uncategorized,
    workbench.config.filters.execEnvId,
    workbench.config.filters.execStatus,
    workbench.config.filters.caseTier,
    workbench.config.filters.riskLevel,
    workbench.config.sortBy,
    workbench.config.sortDir,
  ],
  () => {
    page.value = 1
    void loadCases()
  },
)

onMounted(async () => {
  void loadOptions()
  await workbench.loadMeta().catch(() => undefined)
  void loadCases()
  void loadUpstreamUpdates()
})
</script>

<template>
  <div class="case-workbench-shell">
    <CaseExplorerSidebar
      :categories="workbench.categories"
      :views="workbench.views"
      :active-category-id="workbench.config.filters.categoryId"
      :uncategorized="workbench.config.filters.uncategorized"
      :active-view-id="workbench.activeViewId"
      :default-view-id="workbench.defaultViewId"
      :can-update="canUpdateCase"
      :visible="workbench.config.sidebarVisible"
      :width="workbench.config.sidebarWidth"
      @select-category="onCategorySelect"
      @create-category="openCategoryCreate"
      @edit-category="openCategoryEdit"
      @delete-category="openCategoryDelete"
      @move-category="moveCategory"
      @select-view="applySavedView"
      @save-view="savedViewOpen = true"
      @set-default-view="setDefaultSavedView"
    />
    <div class="case-workbench-main">
      <div class="space-y-4">
        <CaseWorkbenchToolbar
          :config="workbench.config"
          :environments="environments"
          :dirty="workbench.dirty"
          :sidebar-visible="workbench.config.sidebarVisible"
          :can-update="canUpdateCase"
          @update-filters="onFilterPatch"
          @update-config="onConfigPatch"
          @toggle-sidebar="workbench.config.sidebarVisible = !workbench.config.sidebarVisible"
          @save-view="savedViewOpen = true"
          @open-fields="fieldDrawerOpen = true"
          @create-case="openCreate"
          @import="importInput?.click()"
          @export="exportCases"
          @open-batch="openBatch"
          @reset-filters="resetWorkbenchFilters"
        />
    <PageHeader
      eyebrow="Assets · 用例库"
      title="用例资产"
      description="单轮 / 静态多轮 / 动态多轮三类用例，支持批量执行与批量删除、版本快照、字段 Diff、回滚、导入导出与单条调试。"
    >
      <template #actions>
        <input ref="importInput" type="file" accept=".xlsx,.xlsm" class="hidden" @change="onImport" />
        <ActionMenu
          v-if="flowMenuItems.length"
          :items="flowMenuItems"
          label="跨团队流转"
          size="sm"
        />
        <ActionMenu
          v-if="ioMenuItems.length"
          :items="ioMenuItems"
          label="导入 / 导出"
          size="sm"
        />
        <button
          v-if="canInProject('task:create')"
          class="btn-ghost"
          title="选择当前页、跨页筛选结果或全部启用用例执行"
          @click="openBatch"
        >
          <svg class="h-4 w-4" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
            <path stroke-linecap="round" stroke-linejoin="round" d="m5 13 4 4L19 7" />
          </svg>
          批量执行<span v-if="selectedActiveIds.length">（{{ selectedActiveIds.length }}）</span>
        </button>
        <button v-if="canInProject('case:create')" class="btn-primary" @click="openCreate">
          <svg class="h-4 w-4" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
            <path stroke-linecap="round" d="M12 5v14M5 12h14" />
          </svg>
          新建用例
        </button>
      </template>
    </PageHeader>

    <div class="card flex flex-wrap items-end gap-3 px-4 py-3">
      <div class="min-w-[220px] flex-1">
        <label class="label">关键词</label>
        <input
          v-model="keyword"
          class="input"
          placeholder="搜索编号 / 名称 / 描述 / 标签 / 责任人（分号分隔多词）"
          @keyup.enter="applyFilters"
        />
      </div>
      <div class="w-40">
        <label class="label">用例类型</label>
        <select v-model="caseType" class="input" @change="applyFilters">
          <SelectButton />
          <option value="">全部类型</option>
          <option value="SINGLE">单轮</option>
          <option value="STATIC_MULTI">静态多轮</option>
          <option value="DYNAMIC_MULTI">动态多轮</option>
        </select>
      </div>
      <div class="w-32">
        <label class="label">状态</label>
        <select v-model="status" class="input" @change="applyFilters">
          <SelectButton />
          <option value="">全部</option>
          <option value="ACTIVE">启用</option>
          <option value="DRAFT">草稿</option>
          <option value="DISABLED">停用</option>
        </select>
      </div>
      <div class="w-36">
        <label class="label">判分方式</label>
        <select v-model="gradingMode" class="input" @change="applyFilters">
          <SelectButton />
          <option value="">全部</option>
          <option value="LEGACY">4 维评分</option>
          <option value="ANSWER_CONTRACT">答案契约</option>
        </select>
      </div>
      <div class="w-32">
        <label class="label">评审状态</label>
        <select v-model="reviewStatus" class="input" @change="applyFilters">
          <SelectButton />
          <option value="">全部</option>
          <option value="PENDING">待评审</option>
          <option value="APPROVED">已通过</option>
          <option value="REJECTED">已驳回</option>
          <option value="NOT_REQUIRED">无需评审</option>
        </select>
      </div>
      <button class="btn-ghost" @click="applyFilters">查询</button>
      <button class="btn-ghost" @click="resetFilters">重置</button>
    </div>

    <div
      v-if="isDevProject && canPull && upstreamUpdateList.length"
      class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-amber-200 bg-amber-50/70 px-4 py-2.5 text-xs text-amber-900"
    >
      <div class="flex flex-wrap items-center gap-2">
        <span class="h-2 w-2 rounded-full bg-amber-500" aria-hidden="true" />
        <span class="font-semibold">检测到 {{ upstreamUpdateList.length }} 条 QA 上游基线更新</span>
        <span class="text-amber-700">点击可直接对比 Diff 并同步：</span>
        <button
          v-for="up in upstreamUpdateList.slice(0, 6)"
          :key="up.dev_case_id"
          type="button"
          class="rounded-full border border-amber-300 bg-white px-2.5 py-0.5 font-mono text-[11px] font-medium text-amber-800 transition hover:border-amber-500 hover:bg-amber-100"
          @click="openUpstreamDiffById(up.dev_case_id)"
        >
          {{ up.dev_case_code }} (v{{ up.upstream_version }})
        </button>
        <span v-if="upstreamUpdateList.length > 6" class="text-[11px] text-amber-700">
          等 {{ upstreamUpdateList.length }} 条
        </span>
      </div>
      <button class="btn-ghost btn-xs" @click="loadUpstreamUpdates">刷新基线</button>
    </div>

    <div class="card overflow-hidden">
      <div class="flex flex-wrap items-center justify-between gap-2 border-b border-slate-200 px-4 py-3">
        <div class="flex flex-wrap items-center gap-2 text-[11px] text-slate-500">
          <span>当前页：单轮 {{ typeCount.single }} · 静态 {{ typeCount.static }} · 动态 {{ typeCount.dynamic }}</span>
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <span v-if="selectedIds.length" class="text-[11px] text-indigo-600">
            已选 {{ selectedIds.length }} 条
            <span v-if="selectedNonExecutableCount" class="text-slate-400">
              （其中 {{ selectedNonExecutableCount }} 条未启用，仅用于删除/流转）
            </span>
          </span>
          <button
            v-if="selectedIds.length && canInProject('case:delete')"
            class="btn-danger btn-xs"
            :disabled="batchDeleting"
            @click="batchDeleteCases"
          >
            {{ batchDeleting ? '删除中…' : '批量删除' }}
          </button>
          <button v-if="selectedIds.length" class="btn-ghost btn-xs" @click="clearSelection">
            清空选择
          </button>
          <button
            v-if="tag"
            type="button"
            class="inline-flex items-center gap-1 rounded-full border border-indigo-200 bg-indigo-50 px-2 py-0.5 text-[11px] font-medium text-indigo-700 transition hover:border-indigo-300 hover:bg-indigo-100"
            title="清除标签筛选"
            @click="clearTagFilter"
          >
            标签：{{ tag }}
            <span aria-hidden="true">×</span>
          </button>
          <button class="btn-ghost btn-xs" @click="refreshCases">
            刷新
          </button>
        </div>
      </div>

      <div
        v-if="workbench.config.layout !== 'CARD'"
        class="overflow-auto [scrollbar-gutter:stable]"
        style="height: clamp(360px, calc(100vh - 24rem), 900px)"
      >
        <table class="table-shell">
          <thead>
            <tr>
              <th class="th sticky top-0 z-20 w-10 bg-white">
                <input
                  type="checkbox"
                  class="h-4 w-4 rounded-sm border-slate-300 bg-white"
                  :checked="pageAllSelected"
                  :disabled="pageSelectableCount === 0"
                  title="全选当前筛选结果"
                  @change="togglePageSelection"
                />
              </th>
              <th class="th sticky top-0 z-20 bg-white">用例</th>
              <th class="th sticky top-0 z-20 bg-white">责任人</th>
              <th class="th sticky top-0 z-20 bg-white">关联配置</th>
              <th class="th sticky top-0 z-20 bg-white">更新时间</th>
              <th class="th sticky right-0 top-0 z-30 bg-white text-right">操作</th>
            </tr>
          </thead>
          <tbody>
            <template v-if="loading && cases.length === 0">
              <tr v-for="n in skeletonRowCount" :key="`skeleton-${n}`" class="animate-pulse">
                <td class="td">
                  <div class="h-4 w-4 rounded-sm bg-slate-200" />
                </td>
                <td class="td max-w-[380px]">
                  <div class="flex items-center gap-2">
                    <div class="h-3 w-16 rounded-sm bg-slate-200" />
                    <div class="h-3 w-10 rounded-sm bg-slate-100" />
                    <div class="h-3 w-12 rounded-sm bg-slate-100" />
                  </div>
                  <div class="mt-2 h-3.5 w-2/3 rounded-sm bg-slate-200" />
                  <div class="mt-2 h-2.5 w-1/2 rounded-sm bg-slate-100" />
                </td>
                <td class="td">
                  <div class="h-3 w-14 rounded-sm bg-slate-100" />
                </td>
                <td class="td">
                  <div class="h-3 w-24 rounded-sm bg-slate-100" />
                  <div class="mt-1.5 h-2.5 w-20 rounded-sm bg-slate-100" />
                </td>
                <td class="td">
                  <div class="h-3 w-24 rounded-sm bg-slate-100" />
                </td>
                <td class="td sticky right-0 z-10 bg-white">
                  <div class="ml-auto h-6 w-16 rounded-sm bg-slate-100" />
                </td>
              </tr>
            </template>
            <tr
              v-for="item in cases"
              :key="item.id"
              class="group cursor-pointer"
              @click="inspectCase(item)"
              @dblclick="openDetail(item)"
            >
              <td class="td" @click.stop>
                <input
                  type="checkbox"
                  class="h-4 w-4 rounded-sm border-slate-300 bg-white"
                  :checked="selectedIds.includes(item.id)"
                  :title="
                    item.status === 'ACTIVE'
                      ? '选择该用例'
                      : '选择该用例（未启用，批量执行会自动忽略）'
                  "
                  @change="toggleSelect(item)"
                />
              </td>
              <td class="td max-w-[380px]">
                <div class="flex flex-wrap items-center gap-x-2 gap-y-1">
                  <span class="font-mono text-xs text-indigo-600">
                    {{ item.code }}
                  </span>
                  <span class="rounded-sm bg-slate-100 px-1.5 py-0.5 text-[10px] text-slate-600">
                    {{ caseTypeLabel(item.case_type) }}
                  </span>
                  <StatusPill :status="item.status" size="sm" />
                  <span class="font-mono text-[10px] text-slate-500">v{{ item.current_version }}</span>
                  <span class="rounded-sm bg-slate-100 px-1 py-0.5 text-[10px] text-slate-500">{{ item.priority }}</span>
                  <span
                    v-if="isQaProject"
                    class="rounded-full px-1.5 py-0.5 text-[10px] font-medium"
                    :class="tierClass(item.case_tier)"
                  >
                    {{ tierLabel(item.case_tier) }}
                  </span>
                  <span
                    v-if="hasUpstreamUpdate(item)"
                    class="rounded-full bg-amber-50 px-1.5 py-0.5 text-[10px] font-medium text-amber-700"
                    title="QA 上游已有新版本，可查看字段级 Diff 后忽略或等待 QA 下发"
                  >
                    上游有更新
                  </span>
                  <button
                    v-if="flowBadgeFor(item)"
                    type="button"
                    class="rounded-full px-1.5 py-0.5 text-[10px] font-medium transition hover:opacity-80"
                    :class="flowBadgeFor(item)!.className"
                    :title="flowBadgeFor(item)!.flow.title"
                    @click.stop="openFlowApproval(flowBadgeFor(item)!.flow)"
                  >
                    {{ flowBadgeFor(item)!.label }}
                  </button>
                </div>
                <span
                  class="mt-1 block max-w-full truncate text-left text-sm text-slate-800"
                  :title="item.name"
                >
                  {{ item.name }}
                </span>
                <p class="mt-0.5 text-[11px] text-slate-500" :title="item.description ?? ''">
                  {{ truncate(item.description, 48) }}
                </p>
                <div class="mt-1 flex flex-wrap items-center gap-1">
                  <button
                    v-for="itemTag in item.tags ?? []"
                    :key="itemTag"
                    type="button"
                    class="tag cursor-pointer transition hover:border-indigo-300 hover:bg-indigo-50 hover:text-indigo-700"
                    :title="`按标签「${itemTag}」筛选`"
                    @click.stop="filterByTag(itemTag)"
                  >
                    {{ itemTag }}
                  </button>
                </div>
                <div class="mt-1 flex flex-wrap items-center gap-1">
                  <span
                    class="rounded-full px-1.5 py-0.5 text-[10px] font-medium"
                    :class="
                      item.grading_mode === 'ANSWER_CONTRACT'
                        ? 'bg-indigo-50 text-indigo-700'
                        : 'bg-slate-100 text-slate-600'
                    "
                  >
                    {{ item.grading_mode === 'ANSWER_CONTRACT' ? '答案契约' : '4 维评分' }}
                  </span>
                  <span
                    v-if="item.review_status && item.review_status !== 'NOT_REQUIRED'"
                    class="rounded-full px-1.5 py-0.5 text-[10px] font-medium"
                    :class="reviewMeta(item.review_status).className"
                    :title="item.reviewed_by ? `评审人：${item.reviewed_by}` : undefined"
                  >
                    {{ reviewMeta(item.review_status).label }}
                  </span>
                </div>
              </td>
              <td class="td max-w-[160px] text-xs">
                <button
                  v-if="item.owner"
                  type="button"
                  class="max-w-[150px] truncate text-left text-slate-700 underline decoration-dotted underline-offset-2 transition hover:text-indigo-600"
                  :title="`按责任人「${item.owner}」筛选`"
                  @click.stop="filterByOwner(String(item.owner))"
                >
                  {{ item.owner }}
                </button>
                <span v-else class="text-slate-400">未分配</span>
              </td>
              <td class="td max-w-[220px] text-[11px] text-slate-500">
                <p class="truncate text-slate-600">{{ item.environment_name || '未绑定环境' }}</p>
                <p class="truncate">模拟：{{ item.simulator_template_name || '—' }}</p>
                <p class="truncate">裁判：{{ item.judge_template_name || '—' }}</p>
              </td>
              <td class="td text-xs text-slate-500">{{ formatDateTime(item.updated_at) }}</td>
              <td
                class="td sticky right-0 z-10 whitespace-nowrap bg-white text-right group-hover:bg-slate-50/90"
                @click.stop
              >
                <RowActions :items="caseRowActions(item)" />
              </td>
            </tr>
          </tbody>
        </table>
        <EmptyState
          v-if="!loading && cases.length === 0"
          title="没有匹配的用例"
          description="调整筛选条件，或新建一条用例开始测试。"
        >
          <button
            v-if="canInProject('case:create')"
            class="btn-primary btn-xs mt-2"
            @click="openCreate"
          >
            新建用例
          </button>
        </EmptyState>
      </div>

      <CaseCardWall
        v-else
        :cases="cases"
        @inspect="inspectCase"
        @open="openDetail"
      />

      <PaginationBar
        :total="total"
        :page="page"
        :page-size="pageSize"
        :page-size-options="PAGE_SIZE_OPTIONS"
        :loading="loading"
        unit="条用例"
        @update:page="goPage"
        @update:page-size="changePageSize"
      >
        <template #extra>
          <span
            v-if="selectedIds.length"
            class="inline-flex items-center rounded-full border border-brand-edge bg-brand-soft px-2 py-0.5 text-[10px] font-medium text-brand-deep"
          >
            已选 {{ selectedIds.length }} 条
          </span>
        </template>
      </PaginationBar>
    </div>

    <BaseModal
      v-model="batchOpen"
      title="批量执行用例"
      subtitle="选择执行方式（立即 / 指定时间 / 每天 / 每周）并设置并发、QPS 与重试策略"
      width="lg"
    >
      <div class="space-y-4">
        <div class="space-y-2 rounded-xl border border-slate-200 bg-slate-50 p-3">
          <p class="text-xs font-medium text-slate-700">执行范围</p>
          <label
            class="flex cursor-pointer items-start gap-2 rounded-lg border p-2.5 transition"
            :class="
              batchForm.scope === 'SELECTED'
                ? 'border-indigo-200 bg-indigo-50'
                : 'border-slate-200 hover:bg-slate-100/70'
            "
          >
            <input
              v-model="batchForm.scope"
              type="radio"
              value="SELECTED"
              class="mt-1 h-4 w-4 border-slate-300 bg-white"
            />
            <span class="min-w-0 text-sm text-slate-800">
              已选用例（{{ selectedActiveIds.length }} 条启用）
              <span class="block text-[11px] text-slate-500">
                标题栏复选框可跨分页全选当前筛选结果，也可手动勾选启用用例。
                <template v-if="selectedNonExecutableCount">
                  另有 {{ selectedNonExecutableCount }} 条未启用用例会被自动忽略。
                </template>
              </span>
            </span>
          </label>
          <label
            class="flex cursor-pointer items-start gap-2 rounded-lg border p-2.5 transition"
            :class="
              batchForm.scope === 'ALL_ACTIVE'
                ? 'border-indigo-200 bg-indigo-50'
                : 'border-slate-200 hover:bg-slate-100/70'
            "
          >
            <input
              v-model="batchForm.scope"
              type="radio"
              value="ALL_ACTIVE"
              class="mt-1 h-4 w-4 border-slate-300 bg-white"
            />
            <span class="min-w-0 text-sm text-slate-800">
              全部启用用例（{{ allActiveLoading ? '统计中…' : `${allActiveCount} 条` }}）
              <span class="block text-[11px] text-slate-500">
                自动跨分页执行用例库中所有启用用例，不受当前筛选与分页影响，适合全量回归。
              </span>
            </span>
          </label>
        </div>
        <div class="rounded-xl border border-indigo-200 bg-indigo-50 px-3 py-2 text-xs text-indigo-700">
          本次将执行 <span class="font-semibold">{{ batchScopeCount }}</span> 条用例，执行进度可在「测试大盘」实时查看。
        </div>
        <div class="grid gap-3 sm:grid-cols-2">
          <div>
            <label class="label">任务名称</label>
            <input v-model="batchForm.name" class="input" placeholder="例如：账单全量回归" />
          </div>
          <div>
            <label class="label">执行环境</label>
            <select v-model="batchForm.environment_id" class="input">
              <SelectButton />
              <option :value="null">不绑定环境（使用用例配置）</option>
              <option v-for="env in environments" :key="env.id" :value="env.id">
                {{ env.name }}（{{ env.code }}）
              </option>
            </select>
          </div>
        </div>
        <ScheduleField v-model="batchForm.schedule" :disabled="batchCreating" />
        <div class="grid gap-3 sm:grid-cols-2">
          <div>
            <label class="label">并发数</label>
            <input v-model.number="batchForm.concurrency" class="input" type="number" min="1" max="200" />
            <p class="mt-1 text-[10px] text-slate-500">同时执行的用例数上限，建议不超过被测服务承载能力。</p>
            <p v-if="Number(batchForm.concurrency) > 20" class="mt-1 text-[10px] text-amber-600">
              已超过 20：实际受目标环境并发与项目并发约束，请确认对端容量。
            </p>
          </div>
          <div>
            <label class="label">QPS 上限</label>
            <input v-model.number="batchForm.qps_limit" class="input" type="number" min="0.1" max="100" step="0.5" />
            <p class="mt-1 text-[10px] text-slate-500">任务整体每秒请求上限，重试请求同样受限。</p>
          </div>
        </div>
        <div class="space-y-3 rounded-xl border border-slate-200 bg-slate-50 p-3">
          <label class="flex items-start gap-2 text-sm text-slate-700">
            <input
              v-model="batchForm.retry_on_error"
              type="checkbox"
              class="mt-0.5 h-4 w-4 rounded-sm border-slate-300 bg-white"
            />
            <span>
              异常失败自动重试
              <span class="block text-[11px] text-slate-500">
                仅重试环境故障、模型调用/裁决异常等执行异常；规则判定失败、轮次超限、配置或模板错误不会重试。
              </span>
            </span>
          </label>
          <div
            class="grid gap-3 sm:grid-cols-2"
            :class="batchForm.retry_on_error ? '' : 'pointer-events-none opacity-40'"
          >
            <div>
              <label class="label">最大重试次数</label>
              <input
                v-model.number="batchForm.max_error_retries"
                class="input"
                type="number"
                min="0"
                max="10"
                :disabled="!batchForm.retry_on_error"
              />
            </div>
            <div>
              <label class="label">基础退避（秒）</label>
              <input
                v-model.number="batchForm.retry_backoff_seconds"
                class="input"
                type="number"
                min="0"
                max="60"
                step="0.5"
                :disabled="!batchForm.retry_on_error"
              />
            </div>
          </div>
        </div>
        <label class="flex items-start gap-2 text-sm text-slate-700">
          <input
            v-model="batchForm.enable_self_check"
            type="checkbox"
            class="mt-0.5 h-4 w-4 rounded-sm border-slate-300 bg-white"
          />
          <span>
            失败追问自检
            <span class="block text-[11px] text-slate-500">
              LLM 裁决判失败的用例，会在同一会话内追加一轮追问，让 Agent
              自查错误原因并留存自检结论。
            </span>
          </span>
        </label>
        <label
          v-if="batchForm.schedule.type === 'IMMEDIATE'"
          class="flex items-center gap-2 text-sm text-slate-700"
        >
          <input
            v-model="batchForm.auto_start"
            type="checkbox"
            class="h-4 w-4 rounded-sm border-slate-300 bg-white"
          />
          创建后立即启动
        </label>
      </div>

      <template #footer>
        <button class="btn-ghost" @click="batchOpen = false">取消</button>
        <button class="btn-primary" :disabled="batchCreating" @click="submitBatch">
          {{
            batchCreating
              ? '创建中…'
              : batchForm.schedule.type === 'IMMEDIATE'
                ? `创建并执行（${batchScopeCount} 条）`
                : `创建定时任务（${batchScopeCount} 条）`
          }}
        </button>
      </template>
    </BaseModal>

    <BaseModal
      v-model="importOpen"
      title="导入用例"
      :subtitle="importFile ? importFile.name : ''"
      width="lg"
    >
      <div class="space-y-4">
        <div class="space-y-1.5">
          <span class="label">编号已存在时的处理策略</span>
          <div class="flex flex-wrap gap-2">
            <button
              v-for="option in IMPORT_CONFLICT_OPTIONS"
              :key="option.value"
              class="rounded-xl border px-3 py-1.5 text-xs font-medium transition disabled:cursor-not-allowed disabled:opacity-60"
              :class="
                importConflict === option.value
                  ? 'border-brand bg-brand/5 text-ink'
                  : 'border-line bg-white text-slate-500 hover:border-slate-300'
              "
              :disabled="importBusy"
              :title="option.hint"
              @click="changeConflict(option.value)"
            >
              {{ option.label }}
            </button>
          </div>
          <p class="hint">{{ importConflictHint }}</p>
        </div>

        <div
          v-if="importPreviewing"
          class="rounded-xl border border-line bg-slate-50 px-4 py-6 text-center text-xs text-slate-500"
        >
          正在预检文件…
        </div>
        <template v-else-if="importPreview">
          <div class="grid grid-cols-2 gap-2 sm:grid-cols-5">
            <div
              v-for="stat in importStats"
              :key="stat.label"
              class="rounded-xl border border-line bg-white px-3 py-2"
            >
              <p class="text-[11px] text-slate-500">{{ stat.label }}</p>
              <p class="text-lg font-semibold" :class="stat.className">{{ stat.value }}</p>
            </div>
          </div>
          <p class="text-[11px] text-slate-500">
            以上只是预检结果，确认之前不会写入数据库。成功导入的用例会按内容变更记录版本。
          </p>
          <div class="max-h-72 overflow-auto rounded-xl border border-line">
            <table class="table-shell">
              <thead>
                <tr>
                  <th class="th w-16">序号</th>
                  <th class="th">用例编号</th>
                  <th class="th w-20">动作</th>
                  <th class="th">说明</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="item in importPreview.items" :key="`${item.row}-${item.code ?? ''}`">
                  <td class="td text-xs">{{ item.row }}</td>
                  <td class="td font-mono text-xs">{{ item.code || '—' }}</td>
                  <td class="td">
                    <span
                      class="rounded-full px-1.5 py-0.5 text-[11px] font-medium"
                      :class="importActionMeta(item.action).className"
                    >
                      {{ importActionMeta(item.action).label }}
                    </span>
                  </td>
                  <td class="td text-xs text-slate-500">{{ item.message || '—' }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <div
            v-if="importPreview.warnings.length"
            class="rounded-xl border border-amber-200 bg-amber-50 p-3 text-[11px] text-amber-800"
          >
            <p class="font-medium">文件级提示</p>
            <ul class="mt-1 list-disc space-y-0.5 pl-4">
              <li v-for="(warning, index) in importPreview.warnings" :key="index">
                {{ warning }}
              </li>
            </ul>
          </div>
        </template>
        <div
          v-else
          class="rounded-xl border border-dashed border-line px-4 py-6 text-center text-xs text-slate-500"
        >
          没有可预览的内容，请重新选择文件。
        </div>
      </div>

      <template #footer>
        <button class="btn-ghost" :disabled="importRunning" @click="importOpen = false">
          取消
        </button>
        <button
          class="btn-primary"
          :disabled="importBusy || !importHasWrites"
          @click="confirmImport"
        >
          {{ importRunning ? '导入中…' : `确认导入（${importPreview?.created ?? 0} 新增 / ${importPreview?.updated ?? 0} 更新）` }}
        </button>
      </template>
    </BaseModal>

    <BaseModal
      v-model="diffOpen"
      title="上游字段级 Diff"
      :subtitle="diffData ? `${diffData.dev_case_code} ← QA ${diffData.upstream_case_id} v${diffData.upstream_version}` : ''"
      width="xl"
    >
      <div v-if="diffLoading" class="py-10 text-center text-sm text-slate-500">正在比对上游版本…</div>
      <EmptyState
        v-else-if="!diffData || diffData.changes.length === 0"
        title="没有字段差异"
        description="本地用例已与 QA 最新版本一致。"
      />
      <div v-else class="max-h-[480px] overflow-auto rounded-xl border border-line">
        <table class="table-shell">
          <thead>
            <tr>
              <th class="th w-48">字段</th>
              <th class="th">本地当前值</th>
              <th class="th">QA 最新值</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="change in diffData.changes" :key="change.path">
              <td class="td text-xs">
                <p class="font-medium text-slate-700">{{ change.label }}</p>
                <p class="font-mono text-[10px] text-slate-400">{{ change.path }}</p>
              </td>
              <td class="td max-w-[260px] whitespace-pre-wrap break-all text-xs text-rose-700">
                {{ change.old == null ? '—' : JSON.stringify(change.old, null, 2) }}
              </td>
              <td class="td max-w-[260px] whitespace-pre-wrap break-all text-xs text-emerald-700">
                {{ change.new == null ? '—' : JSON.stringify(change.new, null, 2) }}
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <template #footer>
        <input
          v-model="diffIgnoreReason"
          class="input mr-auto max-w-xs text-xs"
          maxlength="200"
          placeholder="忽略原因（可选，记入审计）"
        />
        <button class="btn-ghost" @click="diffOpen = false">关闭</button>
        <button class="btn-ghost" :disabled="diffSyncing || !diffData" @click="ignoreUpstreamVersion">
          忽略此版本
        </button>
        <span class="text-[11px] text-slate-500">直接覆盖已停用，请由 QA 发起「下发到 DEV」。</span>
      </template>
    </BaseModal>

    <BaseModal
      v-model="flowOpen"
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
          本次将提交 <span class="font-semibold">{{ flowTargetIds.length }}</span> 条{{ flowDirection === 'DEV_TO_QA' ? ' DEV 用例' : ' QA 用例' }}；门禁失败会直接拦截并保留审计记录，不会通知审批人。
        </div>
        <div
          v-if="flowSkippedSummary.inFlight || flowSkippedSummary.statusInvalid"
          class="rounded-xl border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-800"
        >
          已自动跳过不可流转用例：
          <span v-if="flowSkippedSummary.inFlight">在途/待处理流转中 {{ flowSkippedSummary.inFlight }} 条</span>
          <span v-if="flowSkippedSummary.inFlight && flowSkippedSummary.statusInvalid">，</span>
          <span v-if="flowSkippedSummary.statusInvalid">状态不符合条件 {{ flowSkippedSummary.statusInvalid }} 条</span>
          。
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
            placeholder="填入执行记录的 trace_uid，审批人可在抽屉中受控查看脱敏详情"
          />
        </div>
      </div>
      <template #footer>
        <button class="btn-ghost" @click="flowOpen = false">取消</button>
        <button class="btn-primary" :disabled="flowSubmitting" @click="submitFlow">
          {{ flowSubmitting ? '门禁检查中…' : flowDirection === 'DEV_TO_QA' ? '确认提交' : '确认下发' }}
        </button>
      </template>
    </BaseModal>

    <BaseModal
      v-model="flowResultOpen"
      :title="flowResultDirection === 'DEV_TO_QA' ? '五道门禁体检结果' : '三道前置体检结果'"
      subtitle="逐条查看通过 / 失败原因；通过门禁的单据已进入审批中心"
      width="xl"
    >
      <div class="max-h-[520px] space-y-3 overflow-auto">
        <div
          v-for="item in flowResults"
          :key="item.id"
          class="rounded-xl border p-3"
          :class="item.status === 'PENDING' ? 'border-emerald-200 bg-emerald-50/40' : 'border-rose-200 bg-rose-50/40'"
        >
          <div class="flex flex-wrap items-center gap-2">
            <span class="font-mono text-xs text-indigo-600">流转单 #{{ item.id }}</span>
            <span class="text-xs font-medium text-slate-700">{{ item.title }}</span>
            <span
              class="rounded-full px-2 py-0.5 text-[11px] font-medium"
              :class="item.status === 'PENDING' ? 'bg-emerald-100 text-emerald-700' : 'bg-rose-100 text-rose-700'"
            >
              {{ item.status === 'PENDING' ? '已进入评审' : '门禁未通过' }}
            </span>
            <span class="text-[11px] text-slate-500">
              {{ item.action_type === 'UPDATE' ? '更新既有用例' : '新建用例' }}
            </span>
            <button
              v-if="item.status === 'PENDING'"
              class="btn-ghost btn-xs ml-auto"
              @click="flowResultOpen = false; router.push(`/approvals?category=CASE&box=outgoing&id=${item.id}`)"
            >
              查看审批单
            </button>
            <button
              v-else-if="hasCodeDuplicateIssue(item) && item.source_case_id && canInProject('case:create')"
              class="btn-ghost btn-xs ml-auto"
              @click="copyFromFlowResult(item)"
            >
              复制为新用例
            </button>
          </div>
          <div class="mt-2 grid gap-2 sm:grid-cols-2">
            <div
              v-for="gate in item.gate_report?.gates ?? []"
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
        <button
          v-if="flowResults.some((item) => item.status === 'PENDING')"
          class="btn-ghost mr-auto"
          @click="flowResultOpen = false; router.push('/approvals?category=CASE&box=outgoing')"
        >
          前往「我发起的」审批列表
        </button>
        <button class="btn-primary" @click="flowResultOpen = false">知道了</button>
      </template>
    </BaseModal>

    <TestCaseDrawer
      v-model="drawerOpen"
      :case-data="null"
      :copy-from="copySource"
      :environments="environments"
      :templates="templates"
      :models="models"
      :saving="saving"
      @submit="submitCase"
    />
      </div>
    </div>
    <CaseInspectorAside
      :item="inspectorCase"
      :environment-name="inspectorCase?.environment_name ?? null"
      @close="closeInspector"
      @open="openCaseFromInspector"
      @debug="debugCase"
      @copy="openCopy"
      @review="openCaseFromInspector"
      @flow="(item) => openFlowModal('DEV_TO_QA', item)"
      @trace="traceFromInspector"
    />
    <CaseFieldDrawer
      v-if="fieldDrawerOpen"
      :fields="workbench.fields"
      :columns="workbench.columnCatalog()"
      :can-update="canUpdateCase"
      @close="fieldDrawerOpen = false"
      @toggle-column="workbench.toggleColumn"
      @pin-column="workbench.pinColumn"
      @reorder-column="workbench.reorderColumn"
      @create-field="createCustomField"
      @delete-field="removeCustomField"
    />
    <CaseSavedViewModal
      v-if="savedViewOpen"
      :views="workbench.views"
      :active-view-id="workbench.activeViewId"
      :default-view-id="workbench.defaultViewId"
      :dirty="workbench.dirty"
      @close="savedViewOpen = false"
      @apply="applySavedView"
      @save="saveWorkbenchView"
      @copy="copySavedView"
      @delete="removeSavedView"
      @set-default="setDefaultSavedView"
      @export="exportSavedView"
      @import="importSavedView"
    />
    <CaseCategoryModal
      v-if="categoryModalOpen"
      :mode="categoryModalMode"
      :category="categoryEditing"
      :categories="workbench.categories"
      :default-parent-id="categoryDefaultParent"
      @close="categoryModalOpen = false"
      @create="submitCategory"
      @update="submitCategory"
      @delete="deleteCategory"
    />
  </div>
</template>
