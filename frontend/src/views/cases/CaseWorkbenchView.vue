<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { api } from '../../api'
import { ApiError } from '../../api/client'
import type { CaseImportAction, CaseImportConflict, CaseImportResult } from '../../api'
import ActionMenu from '../../components/ActionMenu.vue'
import type { ActionMenuItem } from '../../components/ActionMenu.vue'
import RowActions from '../../components/RowActions.vue'
import type { RowActionItem } from '../../components/RowActions.vue'
import BaseModal from '../../components/BaseModal.vue'
import EmptyState from '../../components/EmptyState.vue'
import PageHeader from '../../components/PageHeader.vue'
import ScheduleField from '../../components/ScheduleField.vue'
import SelectButton from '../../components/SelectButton.vue'
import TestCaseDrawer from '../components/TestCaseDrawer.vue'
import type {
  ApprovalPendingMapItem,
  CaseFacets,
  CaseFieldDefinition,
  CaseFieldDefinitionPayload,
  CaseFlowSubmitResult,
  CasePayload,
  CaseSavedView,
  CaseWorkbenchConfig,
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
  applyFacetSelection,
  emptyRuntimeFilters,
  formatFacetValue,
  toCaseListQuery,
} from '../../utils/caseWorkbench'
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
import CaseRuntimeSearchBar from './CaseRuntimeSearchBar.vue'
import CaseCardWall from './CaseCardWall.vue'
import CaseDataTable from './CaseDataTable.vue'
import CaseSplitView from './CaseSplitView.vue'
import CaseFieldDrawer from './CaseFieldDrawer.vue'
import CaseViewSettingsDrawer from './CaseViewSettingsDrawer.vue'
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
const canCreateCase = computed(() => canInProject('case:create') || workspace.can('case:create'))
const canImportCase = computed(() => canInProject('case:import') || workspace.can('case:import'))
const canExportCase = computed(() => canInProject('case:export') || workspace.can('case:export'))
const canBatchTask = computed(() => canInProject('task:create') || workspace.can('task:create'))
const canDebugCase = computed(() => canInProject('case:debug') || workspace.can('case:debug'))
const canPull = computed(() => canInProject('case_flow:pull') || workspace.can('case_flow:pull'))
const canSubmitPromotion = computed(
  () => canInProject('case_flow:promote_submit') || workspace.can('case_flow:promote_submit'),
)
const canMarkGolden = computed(
  () => canInProject('case:tier_golden') || workspace.can('case:tier_golden'),
)
const isDevProject = computed(() => workspace.currentProject?.stage === 'DEV')
const isQaProject = computed(() => workspace.currentProject?.stage === 'QA')

const cases = ref<TestCase[]>([])
const total = ref(0)
const page = ref(1)
const PAGE_SIZE_OPTIONS = [20, 50, 100]
const pageSize = ref(readPageSize('cases.pageSize', 20, PAGE_SIZE_OPTIONS))
const loading = ref(false)
const runtimeFilters = reactive(emptyRuntimeFilters())
const facets = ref<CaseFacets | null>(null)
const facetsLoading = ref(false)
const splitSelectedId = ref<number | null>(null)

const drawerOpen = ref(false)
const fieldDrawerOpen = ref(false)
const environments = ref<Environment[]>([])
const templates = ref<PromptListItem[]>([])
const models = ref<ModelConfig[]>([])
const saving = ref(false)

const activeView = computed(
  () => workbench.views.find((view) => view.id === workbench.activeViewId) ?? null,
)
const effective = computed<CaseWorkbenchConfig>(() => workbench.effectiveConfig)
const previewing = computed(() => workbench.draftDirty)
const activeViewName = computed(
  () =>
    (workbench.draftDirty ? workbench.effectiveIdentity.name : activeView.value?.name) ??
    workbench.effectiveIdentity.name ??
    '默认视图',
)
const layoutLabel = computed(() =>
  effective.value.layout === 'CARD' ? '卡片墙' : effective.value.layout === 'SPLIT' ? '分栏' : '表格',
)
const showExplorer = computed(
  () =>
    effective.value.explorer.visible &&
    (effective.value.explorer.showTags || facetOptions.value.length > 0),
)
const facetOptions = computed(() =>
  workbench.columnCatalog.filter((descriptor) => descriptor.supportsFacet),
)
const facetLabel = computed(
  () =>
    facetOptions.value.find((descriptor) => descriptor.key === effective.value.explorer.facetField)
      ?.label ?? '分类维度',
)
const orderedColumns = computed(() => {
  const byKey = new Map(workbench.columnCatalog.map((descriptor) => [descriptor.key, descriptor]))
  return effective.value.columns
    .map((column) => {
      const descriptor = byKey.get(column.key)
      if (!descriptor) return null
      return { ...descriptor, visible: column.visible, pinned: column.pinned }
    })
    .filter((item): item is NonNullable<typeof item> => item !== null)
})
const visibleColumns = computed(() => orderedColumns.value.filter((column) => column.visible))
const searchDescriptors = computed(() => {
  const envOptions = [
    { value: '', label: '全正式环境汇总' },
    ...environments.value.map((env) => ({ value: String(env.id), label: env.name })),
  ]
  return effective.value.searchFields
    .map((key) => workbench.filterCatalog.find((descriptor) => descriptor.key === key) ?? null)
    .filter((item): item is NonNullable<typeof item> => item !== null)
    .map((descriptor) =>
      descriptor.key === 'exec_env_id' ? { ...descriptor, options: envOptions } : descriptor,
    )
})
const presetPills = computed(() =>
  effective.value.presetRules
    .filter((rule) => rule.value !== '')
    .map((rule) => ({
      label:
        workbench.filterCatalog.find((descriptor) => descriptor.key === rule.field)?.label ??
        rule.field,
      value: formatFacetValue(rule.field, rule.value),
    })),
)
const activeFacetValue = computed(() => {
  const field = effective.value.explorer.facetField
  if (field === 'case_tier') return runtimeFilters.caseTier
  if (field === 'status') return runtimeFilters.status
  if (field === 'priority') return runtimeFilters.priority
  if (field === 'exec_status') return runtimeFilters.execStatus
  if (field === 'owner') return runtimeFilters.owner
  if (field.startsWith('custom:')) {
    const value = runtimeFilters.customFilters[field.slice(7)]
    return value === null || value === undefined ? '' : String(value)
  }
  return ''
})
const hasRuntimeInput = computed(
  () =>
    Boolean(runtimeFilters.keyword.trim()) ||
    runtimeFilters.execEnvId !== null ||
    Boolean(runtimeFilters.execStatus) ||
    Boolean(runtimeFilters.caseTier) ||
    Boolean(runtimeFilters.priority) ||
    Boolean(runtimeFilters.status) ||
    Boolean(runtimeFilters.owner.trim()) ||
    Boolean(runtimeFilters.riskLevel) ||
    Boolean(runtimeFilters.tag.trim()) ||
    Object.keys(runtimeFilters.customFilters).length > 0,
)
const pageCount = computed(() => Math.max(1, Math.ceil(total.value / pageSize.value)))

const fieldDefinitions = computed(() => workbench.fields)
const customEditFields = computed(() =>
  [...fieldDefinitions.value].sort((left, right) => left.sort_order - right.sort_order),
)

// ------------------------------------------------------------------ //
// 列表 / 聚合
// ------------------------------------------------------------------ //
const casesLatest = useLatestRequest()
const facetsLatest = useLatestRequest()

async function loadCases(): Promise<boolean> {
  const run = casesLatest.begin()
  loading.value = true
  try {
    const pageData = await api.cases.list(
      toCaseListQuery(effective.value, runtimeFilters, page.value, pageSize.value) as Parameters<
        typeof api.cases.list
      >[0],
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
    if (!splitSelectedId.value || !cases.value.some((item) => item.id === splitSelectedId.value)) {
      splitSelectedId.value = cases.value[0]?.id ?? null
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

async function loadFacets(): Promise<void> {
  if (!effective.value.explorer.visible) {
    facets.value = null
    return
  }
  const run = facetsLatest.begin()
  facetsLoading.value = true
  try {
    const data = await caseWorkbenchApi.facets(effective.value.explorer.facetField)
    if (!run.isLatest()) return
    facets.value = data
  } catch (exc) {
    if (!run.isLatest() || isAbortError(exc)) return
    facets.value = null
  } finally {
    if (run.isLatest()) facetsLoading.value = false
  }
}

function reloadWorkbench(): void {
  page.value = 1
  void loadCases()
}

function reloadAll(): void {
  void Promise.all([loadCases(), loadFacets()])
}

function clearSelection(): void {
  selectionLatest.cancel()
  selectingAll.value = false
  allFilteredToken.value = false
  selectedIds.value = []
  selectedStatus.value = {}
}

function onRuntimeField(key: string, value: string | string[]): void {
  clearSelection()
  page.value = 1
  if (key === 'keyword') {
    runtimeFilters.keyword = String(value)
    scheduleKeywordLoad()
    return
  }
  if (key === 'exec_env_id') {
    const parsed = Number(value)
    runtimeFilters.execEnvId = Number.isFinite(parsed) && parsed > 0 ? parsed : null
  } else if (key === 'exec_status') {
    runtimeFilters.execStatus = String(value) as typeof runtimeFilters.execStatus
  } else if (key === 'case_tier') runtimeFilters.caseTier = String(value)
  else if (key === 'priority') runtimeFilters.priority = String(value)
  else if (key === 'status') runtimeFilters.status = String(value)
  else if (key === 'owner') runtimeFilters.owner = String(value)
  else if (key === 'risk_level') runtimeFilters.riskLevel = String(value)
  else if (key === 'tag') runtimeFilters.tag = String(value)
  else if (key === 'case_type') {
    if (value) runtimeFilters.customFilters.case_type = value
    else delete runtimeFilters.customFilters.case_type
  } else if (key.startsWith('custom:')) {
    const customKey = key.slice(7)
    if (Array.isArray(value)) {
      if (value.length) runtimeFilters.customFilters[customKey] = value
      else delete runtimeFilters.customFilters[customKey]
    } else if (value) {
      runtimeFilters.customFilters[customKey] = value
    } else {
      delete runtimeFilters.customFilters[customKey]
    }
  }
  // 文本型条件（含自定义 TEXT）复用 keyword 防抖，避免逐字符请求风暴。
  if (isDebouncedTextField(key)) scheduleKeywordLoad()
  else void loadCases()
}

function isDebouncedTextField(key: string): boolean {
  if (key === 'keyword') return true
  const descriptor = workbench.filterCatalog.find((item) => item.key === key)
  return descriptor?.control === 'text'
}

function clearRuntimeFilters(): void {
  Object.assign(runtimeFilters, emptyRuntimeFilters())
  clearSelection()
  reloadWorkbench()
}

function onFacetSelect(value: string): void {
  Object.assign(
    runtimeFilters,
    applyFacetSelection(runtimeFilters, effective.value.explorer.facetField, value),
  )
  clearSelection()
  reloadWorkbench()
}

function onTagSelect(tag: string): void {
  runtimeFilters.tag = tag
  clearSelection()
  reloadWorkbench()
}

let keywordTimer: ReturnType<typeof setTimeout> | null = null
function scheduleKeywordLoad(): void {
  if (keywordTimer !== null) clearTimeout(keywordTimer)
  keywordTimer = setTimeout(() => {
    keywordTimer = null
    void loadCases()
  }, 300)
}

function filterByTag(value: string): void {
  runtimeFilters.tag = value
  clearSelection()
  reloadWorkbench()
}

function openDetail(item: TestCase): void {
  void router.push({ name: 'case-detail', params: { id: String(item.id) } })
}

// ------------------------------------------------------------------ //
// 视图设置抽屉 / 保存视图
// ------------------------------------------------------------------ //
function openSettings(): void {
  workbench.beginDraft()
  drawerOpen.value = true
}

function onDrawerMinimize(): void {
  drawerOpen.value = false
  workbench.minimizeDraft()
}

function onDrawerUpdate(next: CaseWorkbenchConfig): void {
  workbench.setDraft(next)
}

function onDrawerIdentity(patch: {
  name?: string
  description?: string | null
  scope?: 'PERSONAL' | 'TEAM'
}): void {
  workbench.setDraftIdentity(patch)
}

function onDrawerDiscard(): void {
  workbench.discardDraft()
  clearSelection()
  reloadAll()
}

function onDrawerNewView(next: CaseWorkbenchConfig): void {
  workbench.startNewView(next)
}

async function confirmDiscardDraft(target: string): Promise<boolean> {
  if (!workbench.draftDirty) return true
  return confirm({
    title: '放弃未保存的视图草稿？',
    message: `切换到「${target}」会丢弃当前未保存的布局 / 列 / 筛选调整。`,
    detail: '可先点击「保存并生效」或「另存为新视图」，再切换。',
    confirmText: '放弃草稿并切换',
    cancelText: '继续编辑',
  })
}

async function onSelectView(view: CaseSavedView): Promise<void> {
  if (!(await confirmDiscardDraft(view.name))) return
  workbench.applyView(view)
  clearSelection()
  page.value = 1
  reloadAll()
}

async function onSelectSystem(): Promise<void> {
  if (!(await confirmDiscardDraft('默认视图（系统）'))) return
  workbench.applySystemDefault()
  clearSelection()
  page.value = 1
  reloadAll()
}

async function onSaveView(payload: {
  name: string
  scope: 'PERSONAL' | 'TEAM'
  description: string | null
  forceCreate: boolean
  applyScope: boolean
  makeDefault: boolean
}): Promise<void> {
  saving.value = true
  try {
    const view = await workbench.saveDraft(payload)
    if (payload.makeDefault) await workbench.setDefaultView(view.id)
    drawerOpen.value = false
    clearSelection()
    page.value = 1
    toast.success(`视图「${view.name}」已保存并立即生效`)
    reloadAll()
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    saving.value = false
  }
}

async function onSetDefault(viewId: number | null): Promise<void> {
  try {
    await workbench.setDefaultView(viewId)
    toast.success(viewId ? '已设为默认视图' : '已清除默认视图')
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

async function onDeleteView(viewId: number): Promise<void> {
  const view = workbench.views.find((item) => item.id === viewId)
  const ok = await confirm({
    title: '删除保存视图',
    message: `确定删除视图「${view?.name ?? viewId}」吗？`,
    detail: '删除后无法恢复，但不会影响任何用例数据。',
    confirmText: '删除',
    icon: 'trash',
  })
  if (!ok) return
  try {
    await workbench.deleteView(viewId)
    toast.success('视图已删除')
    reloadAll()
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

async function onCopyView(viewId: number): Promise<void> {
  try {
    await workbench.copyView(viewId)
    toast.success('视图已复制')
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

async function onExportView(viewId: number): Promise<void> {
  try {
    const data = await caseWorkbenchApi.exportView(viewId)
    const blob = new Blob([JSON.stringify(data.payload, null, 2)], { type: 'application/json' })
    const url = URL.createObjectURL(blob)
    const link = document.createElement('a')
    link.href = url
    link.download = `case-view-${viewId}.json`
    link.click()
    URL.revokeObjectURL(url)
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

async function onImportView(payload: Record<string, unknown>, scope: 'PERSONAL' | 'TEAM'): Promise<void> {
  if (!payload || !Object.keys(payload).length) {
    toast.error('导入文件不是合法 JSON')
    return
  }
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
    await workbench.loadMeta()
    reloadAll()
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

async function updateCustomField(entry: {
  id: number
  payload: Partial<CaseFieldDefinitionPayload>
}): Promise<void> {
  try {
    await caseWorkbenchApi.updateField(entry.id, entry.payload)
    toast.success('自定义字段已更新')
    await workbench.loadMeta()
    reloadAll()
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

async function removeCustomField(id: number): Promise<void> {
  try {
    await caseWorkbenchApi.deleteField(id)
    toast.success('自定义字段已软删除')
    await workbench.loadMeta()
    reloadAll()
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

// ------------------------------------------------------------------ //
// 新建 / 调试 / 行操作
// ------------------------------------------------------------------ //
const drawerOpenCase = ref(false)
const copySource = ref<TestCase | null>(null)

function openCreate(): void {
  copySource.value = null
  drawerOpenCase.value = true
}

function openCopy(item: TestCase): void {
  copySource.value = item
  drawerOpenCase.value = true
}

async function submitCase(payload: CasePayload): Promise<void> {
  saving.value = true
  try {
    const created = await api.cases.create(payload)
    toast.success(`用例 ${created.code} 已创建`)
    drawerOpenCase.value = false
    copySource.value = null
    await Promise.all([loadCases(), loadFacets()])
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    saving.value = false
  }
}

function debugCase(item: TestCase): void {
  void debugStore.run({ id: item.id, code: item.code, environmentId: item.environment_id })
}

const upstreamUpdates = ref<Record<number, UpstreamUpdateItem>>({})
const pendingMap = ref<Record<number, ApprovalPendingMapItem>>({})
let pendingSeq = 0
const upstreamUpdateList = computed(() => Object.values(upstreamUpdates.value))

async function loadPendingMap(items: TestCase[]): Promise<void> {
  const ids = items.map((item) => item.id)
  if (!ids.length) return
  const token = ++pendingSeq
  try {
    const data = await api.approvals.pendingMap('test_case', ids, { includeActionable: true })
    // 快速切项目时，旧请求不得写入新列表的 pending 状态。
    if (token !== pendingSeq) return
    const next = { ...pendingMap.value }
    for (const id of ids) delete next[id]
    for (const [key, value] of Object.entries(data.items ?? {})) next[Number(key)] = value
    pendingMap.value = next
  } catch {
    // 在途状态获取失败不阻断列表展示
  }
}

function openFlowApproval(flow: ApprovalPendingMapItem): void {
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

const diffOpen = ref(false)
const diffLoading = ref(false)
const diffData = ref<UpstreamDiffResult | null>(null)
const diffSyncing = ref(false)
const diffIgnoreReason = ref('')

async function openUpstreamDiff(item: TestCase): Promise<void> {
  diffOpen.value = true
  diffLoading.value = true
  diffData.value = null
  diffIgnoreReason.value = ''
  try {
    diffData.value = await api.caseFlow.upstreamDiff(item.id)
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    diffLoading.value = false
  }
}

async function openUpstreamDiffById(caseId: number): Promise<void> {
  const item =
    cases.value.find((row) => row.id === caseId) ?? (await api.cases.get(caseId))
  await openUpstreamDiff(item)
}

async function ignoreUpstreamVersion(): Promise<void> {
  const data = diffData.value
  if (!data) return
  try {
    await api.caseFlow.ignoreUpstream(data.dev_case_id, diffIgnoreReason.value)
    toast.success('已忽略该上游版本，本地调测稿保持不变')
    diffOpen.value = false
    await loadUpstreamUpdates()
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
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

function isFlowStatusEligible(direction: 'DEV_TO_QA' | 'QA_TO_DEV', status?: string | null): boolean {
  const normalized = String(status || 'ACTIVE').toUpperCase()
  return direction === 'DEV_TO_QA' ? normalized === 'ACTIVE' : normalized !== 'DISABLED'
}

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

function openFlowModal(direction: 'DEV_TO_QA' | 'QA_TO_DEV', item?: TestCase): void {
  const rawIds = item ? [item.id] : [...selectedIds.value]
  if (!rawIds.length) {
    toast.error(direction === 'DEV_TO_QA' ? '请先勾选要提交到 QA 的 Dev 用例' : '请先勾选要下发到 DEV 的 QA 用例')
    return
  }
  const statusMap: Record<number, string> = { ...selectedStatus.value }
  if (item) statusMap[item.id] = item.status
  for (const row of cases.value) if (!statusMap[row.id]) statusMap[row.id] = row.status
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
    if (statusInvalid) reasons.push(`${statusInvalid} 条状态不符合条件`)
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
    flowResults.value =
      direction === 'DEV_TO_QA'
        ? await api.caseFlow.submitPromotions(payload)
        : await api.caseFlow.submitTransfer(payload)
    flowResultDirection.value = direction
    flowOpen.value = false
    flowResultOpen.value = true
    clearSelection()
    await Promise.all([loadCases(), loadUpstreamUpdates(), loadFacets()])
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    flowSubmitting.value = false
  }
}

function hasCodeDuplicateIssue(res: CaseFlowSubmitResult): boolean {
  return (res.gate_report?.gates ?? []).some(
    (gate) => !gate.passed && Boolean(gate.details?.code_duplicate),
  )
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

function caseRowActions(item: TestCase): RowActionItem[] {
  const items: RowActionItem[] = []
  const flow = pendingMap.value[item.id]
  if (canDebugCase.value) {
    const running = debugStore.isRunning(item.id)
    items.push({
      key: 'debug',
      label: running ? '调试中…' : '调试',
      tone: 'primary',
      disabled: running,
      onSelect: () => debugCase(item),
    })
  }
  if (canCreateCase.value) {
    items.push({ key: 'copy', label: '复制', onSelect: () => openCopy(item) })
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
      title: flow.can_open === false ? `由 ${flow.requested_by_name ?? '团队成员'} 发起审批中` : flow.title,
      onSelect: () => openFlowApproval(flow),
    })
  }
  if (isDevProject.value && canSubmitPromotion.value) {
    items.push({
      key: 'promotion',
      label: '提交到 QA',
      disabled: Boolean(flow) || !isFlowStatusEligible('DEV_TO_QA', item.status),
      onSelect: () => openFlowModal('DEV_TO_QA', item),
    })
  }
  if (isQaProject.value && canSubmitPromotion.value) {
    items.push({
      key: 'transfer_to_dev',
      label: '下发到 DEV',
      disabled: Boolean(flow) || !isFlowStatusEligible('QA_TO_DEV', item.status),
      onSelect: () => openFlowModal('QA_TO_DEV', item),
    })
  }
  return items
}

const flowMenuItems = computed<ActionMenuItem[]>(() => {
  const items: ActionMenuItem[] = []
  const selectedCount = selectedIds.value.length
  if (isQaProject.value && canSubmitPromotion.value) {
    items.push({
      key: 'transfer_to_dev',
      label: selectedCount ? `下发到 DEV（${selectedCount}）` : '下发到 DEV',
      disabled: !selectedCount,
      onSelect: () => openFlowModal('QA_TO_DEV'),
    })
  }
  if (isDevProject.value && canSubmitPromotion.value) {
    items.push({
      key: 'promotion',
      label: selectedCount ? `提交到 QA（${selectedCount}）` : '提交到 QA',
      disabled: !selectedCount,
      onSelect: () => openFlowModal('DEV_TO_QA'),
    })
  }
  return items
})

// ------------------------------------------------------------------ //
// 导入 / 导出
// ------------------------------------------------------------------ //
const importInput = ref<HTMLInputElement | null>(null)
const importOpen = ref(false)
const importFile = ref<File | null>(null)
const importPreviewing = ref(false)
const importRunning = ref(false)
const importConflict = ref<CaseImportConflict>('upsert')
const importPreview = ref<CaseImportResult | null>(null)
const IMPORT_CONFLICT_OPTIONS: Array<{ value: CaseImportConflict; label: string; hint: string }> = [
  { value: 'upsert', label: '覆盖更新', hint: '编号已存在时按文件内容更新（推荐）' },
  { value: 'skip', label: '跳过', hint: '编号已存在时保持库里的记录不动' },
  { value: 'error', label: '报错', hint: '编号已存在时整条判为失败，只导入新用例' },
]
const IMPORT_ACTION_META: Record<CaseImportAction, { label: string; className: string }> = {
  created: { label: '新增', className: 'text-emerald-600' },
  updated: { label: '更新', className: 'text-indigo-600' },
  skipped: { label: '跳过', className: 'text-amber-600' },
  failed: { label: '失败', className: 'text-rose-600' },
}
const importBusy = computed(() => importPreviewing.value || importRunning.value)
const importStats = computed(() => {
  const preview = importPreview.value
  if (!preview) return []
  return [
    { label: '文件条数', value: preview.total, className: 'text-slate-700' },
    { label: '新增', value: preview.created, className: 'text-emerald-600' },
    { label: '更新', value: preview.updated, className: 'text-indigo-600' },
    { label: '跳过', value: preview.skipped, className: 'text-amber-600' },
    { label: '失败', value: preview.failed, className: 'text-rose-600' },
  ]
})
const importHasWrites = computed(
  () => !!importPreview.value && importPreview.value.created + importPreview.value.updated > 0,
)

const ioMenuItems = computed<ActionMenuItem[]>(() => {
  const items: ActionMenuItem[] = []
  if (canImportCase.value) items.push({ key: 'import', label: '导入 Excel', onSelect: triggerImport })
  if (canExportCase.value) items.push({ key: 'export', label: '导出 Excel', onSelect: () => void exportCases() })
  return items
})

function triggerImport(): void {
  importInput.value?.click()
}

async function onImport(event: Event): Promise<void> {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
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
      toast.error(result.errors.slice(0, 3).map((item) => `第 ${item.row} 条：${item.message}`).join('\n'))
    }
    importOpen.value = false
    await Promise.all([loadCases(), loadFacets()])
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    importRunning.value = false
  }
}

async function exportCases(): Promise<void> {
  try {
    const query: Record<string, unknown> = {
      ...toCaseListQuery(effective.value, runtimeFilters, 1, pageSize.value),
    }
    delete query.page
    delete query.page_size
    await api.cases.export(query as Parameters<typeof api.cases.export>[0])
    toast.success(`已按当前筛选导出，共 ${total.value} 条匹配用例（Excel）`)
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

// ------------------------------------------------------------------ //
// 选择 / 批量操作
// ------------------------------------------------------------------ //
const selectedIds = ref<number[]>([])
const selectedStatus = ref<Record<number, string>>({})
const selectingAll = ref(false)
const selectionLatest = useLatestRequest()
const MAX_SELECTION = 10000
const allFilteredToken = ref(false)
const allFilteredSelected = computed(
  () => allFilteredToken.value && total.value > 0 && selectedIds.value.length >= total.value,
)

class SelectionLimitError extends Error {
  constructor(count: number) {
    super(`当前筛选结果 ${count} 条，超过单次全选上限 ${MAX_SELECTION}`)
  }
}

async function selectAllFiltered(): Promise<void> {
  if (selectingAll.value) return
  const run = selectionLatest.begin()
  selectingAll.value = true
  try {
    const batchSize = 200
    let filterTotal = total.value
    const all = await fetchAllPages(async (nextPage) => {
      const response = await api.cases.list(
        toCaseListQuery(effective.value, runtimeFilters, nextPage, batchSize) as Parameters<
          typeof api.cases.list
        >[0],
        run.signal,
      )
      if (!run.isLatest()) throw new Error('stale selection request')
      if (response.total > MAX_SELECTION) throw new SelectionLimitError(response.total)
      filterTotal = response.total
      return response
    }, batchSize)
    if (!run.isLatest()) return
    const ids = Array.from(new Set(all.map((item) => item.id)))
    selectedIds.value = ids
    const next: Record<number, string> = {}
    for (const item of all) next[item.id] = item.status
    selectedStatus.value = next
    allFilteredToken.value = filterTotal > 0 && ids.length >= filterTotal
    toast.success(`已选中当前筛选结果 ${filterTotal} 条（批量执行仅会执行其中启用用例）`)
  } catch (exc) {
    if (!run.isLatest() || isAbortError(exc)) return
    toast.error(errorMessage(exc))
  } finally {
    if (run.isLatest()) selectingAll.value = false
  }
}

function rememberSelectedStatus(items: TestCase[]): void {
  if (!selectedIds.value.length) return
  const selected = new Set(selectedIds.value)
  const next = { ...selectedStatus.value }
  for (const item of items) if (selected.has(item.id)) next[item.id] = item.status
  selectedStatus.value = next
}

function onTableSelectChange(ids: number[]): void {
  const idSet = new Set(ids)
  const next: Record<number, string> = {}
  for (const [key, status] of Object.entries(selectedStatus.value)) {
    if (idSet.has(Number(key))) next[Number(key)] = status
  }
  for (const item of cases.value) if (idSet.has(item.id)) next[item.id] = item.status
  selectedIds.value = ids
  selectedStatus.value = next
}

function onTableSelectAll(checked: boolean): void {
  if (checked) void selectAllFiltered()
  else clearSelection()
}

const batchDeleting = ref(false)

function isDeleteScopeConfirmError(exc: unknown): boolean {
  return (
    exc instanceof ApiError &&
    exc.status === 422 &&
    exc.message.includes('confirm_full_project')
  )
}

async function batchDeleteCases(): Promise<void> {
  const count = selectedIds.value.length
  if (!count) return
  batchDeleting.value = true
  try {
    // R3-P3-03：两段式删除。先 dry_run 预览真实影响面（含不存在 / 已删除的 id），
    // 再根据预览结果决定是否携带 confirm_full_project 提交；若后端仍按阈值
    // 返回 422，则补充一次“影响面确认”后重试，避免 UI 直接吞掉错误。
    const preview = await api.cases.batchDelete({
      ids: [...selectedIds.value],
      dry_run: true,
    })
    const matched = preview.matched_count ?? count
    const missing = preview.missing ?? []
    const bulk = matched >= 500 || allFilteredSelected.value
    const ok = await confirm({
      title: '批量删除用例',
      message: `确定删除选中的 ${count} 条用例吗？`,
      detail: [
        matched !== count ? `服务端预演命中 ${matched} 条。` : '',
        missing.length ? `其中 ${missing.length} 条不存在或已删除，将被跳过。` : '',
        '删除为软删除，历史执行记录会保留；删除后无法在用例列表中恢复。',
        bulk ? '本次删除范围较大（接近项目全量或超过 500 条），请确认后提交。' : '',
      ]
        .filter(Boolean)
        .join('\n'),
      confirmText: '删除',
      tone: 'danger',
      icon: 'trash',
    })
    if (!ok) return
    let result
    try {
      result = await api.cases.batchDelete({
        ids: [...selectedIds.value],
        confirm_full_project: bulk || undefined,
      })
    } catch (exc) {
      if (!isDeleteScopeConfirmError(exc)) throw exc
      const confirmed = await confirm({
        title: '确认删除影响面',
        message: `本次删除命中 ${matched} 条用例，已达到全项目或大批量阈值。`,
        detail: '该操作会软删除项目内大部分用例，请确认这是预期操作。',
        confirmText: '仍然删除',
        tone: 'warning',
        icon: 'warning',
      })
      if (!confirmed) return
      result = await api.cases.batchDelete({
        ids: [...selectedIds.value],
        confirm_full_project: true,
      })
    }
    toast.success(result.message)
    clearSelection()
    await Promise.all([loadCases(), loadFacets()])
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    batchDeleting.value = false
  }
}

// 批量打标 / 设字段
const batchFieldsOpen = ref(false)
const batchFieldsSaving = ref(false)
const batchFieldsForm = reactive({
  addTags: '',
  removeTags: '',
  values: {} as Record<string, string>,
})

function splitTags(value: string): string[] {
  return value
    .replace(/，/g, ',')
    .split(',')
    .map((item) => item.trim())
    .filter(Boolean)
}

function openBatchFields(): void {
  if (!selectedIds.value.length) return
  batchFieldsForm.addTags = ''
  batchFieldsForm.removeTags = ''
  batchFieldsForm.values = {}
  batchFieldsOpen.value = true
}

function convertBatchValue(field: CaseFieldDefinition, raw: string): unknown {
  const text = raw.trim()
  if (!text) return undefined
  if (field.field_type === 'NUMBER') {
    const number = Number(text)
    return Number.isFinite(number) ? number : text
  }
  if (field.field_type === 'BOOLEAN') return ['true', '1', 'yes', '是'].includes(text.toLowerCase())
  if (field.field_type === 'MULTI_SELECT') return splitTags(text)
  return text
}

async function submitBatchFields(): Promise<void> {
  if (!selectedIds.value.length) return
  const customFields: Record<string, unknown> = {}
  for (const field of fieldDefinitions.value) {
    const value = convertBatchValue(field, batchFieldsForm.values[field.key] ?? '')
    if (value !== undefined) customFields[field.key] = value
  }
  const addTags = splitTags(batchFieldsForm.addTags)
  const removeTags = splitTags(batchFieldsForm.removeTags)
  if (!addTags.length && !removeTags.length && !Object.keys(customFields).length) {
    toast.error('请至少填写要追加/移除的标签或一个自定义字段值')
    return
  }
  batchFieldsSaving.value = true
  try {
    const result = await caseWorkbenchApi.batchFields({
      case_ids: [...selectedIds.value],
      add_tags: addTags,
      remove_tags: removeTags,
      custom_fields: Object.keys(customFields).length ? customFields : undefined,
    })
    toast.success(
      `已更新 ${result.updated} 条用例${result.tags_added ? `，追加标签 ${result.tags_added} 个` : ''}${
        result.fields_set.length ? `，设置字段 ${result.fields_set.length} 个` : ''
      }`,
    )
    batchFieldsOpen.value = false
    clearSelection()
    await Promise.all([loadCases(), loadFacets()])
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    batchFieldsSaving.value = false
  }
}

// 批量执行
const selectedStatusMap = selectedStatus
const selectedActiveIds = computed(() =>
  selectedIds.value.filter((id) => (selectedStatusMap.value[id] ?? 'ACTIVE') === 'ACTIVE'),
)
const selectedNonExecutableCount = computed(
  () => selectedIds.value.length - selectedActiveIds.value.length,
)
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
const batchScopeCount = computed(() =>
  batchForm.scope === 'ALL_ACTIVE' ? allActiveCount.value : selectedActiveIds.value.length,
)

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
    toast.success(
      created.schedule_type !== 'IMMEDIATE'
        ? `定时任务 ${created.code} 已登记：${scheduleSummary(normalizedSchedule)}`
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

// ------------------------------------------------------------------ //
// 分页 / 生命周期
// ------------------------------------------------------------------ //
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

let currentScopeKey = ''
const scopeReady = ref(false)

async function syncScope(): Promise<void> {
  const projectId = workspace.currentProject?.id ?? null
  const userId = auth.user?.id ?? null
  const scopeKey = `${projectId ?? 'anon'}:${userId ?? 'anon'}`
  if (scopeKey === currentScopeKey) return
  currentScopeKey = scopeKey
  const changed = workbench.initScope(projectId, userId)
  if (changed) {
    Object.assign(runtimeFilters, emptyRuntimeFilters())
    clearSelection()
    page.value = 1
    splitSelectedId.value = null
    pendingMap.value = {}
    upstreamUpdates.value = {}
  }
  scopeReady.value = false
  try {
    await workbench.loadMeta({ applyDefault: true })
  } catch (exc) {
    // 元数据失败时回滚作用域标记，下一次项目 / 用户 watch 仍可重试；
    // 且绝不以旧字段目录继续加载列表。
    currentScopeKey = ''
    scopeReady.value = false
    toast.error(`工作台元数据加载失败：${errorMessage(exc)}`)
    return
  }
  await loadOptions()
  scopeReady.value = true
  await Promise.all([loadCases(), loadFacets()])
  void loadUpstreamUpdates()
}

watch(
  () => [workspace.currentProject?.id ?? null, auth.user?.id ?? null] as const,
  () => {
    void syncScope()
  },
)

/** 视图预置规则 / 排序变化时，预览即时重算列表；列与布局变化不触发查询。 */
watch(
  () => [
    JSON.stringify(effective.value.presetRules),
    effective.value.sortBy,
    effective.value.sortDir,
  ] as const,
  () => {
    // 首屏加载完成前不重复请求；但不能用“当前无数据”判断，
    // 否则筛选结果为空时后续条件变化将永远不刷新。
    if (!scopeReady.value) return
    clearSelection()
    page.value = 1
    void Promise.all([loadCases(), loadFacets()])
  },
)

/** 左侧聚合维度或可见性切换后重新拉取 facets。 */
watch(
  () => [effective.value.explorer.facetField, effective.value.explorer.visible] as const,
  ([, visible]) => {
    if (!visible) {
      facets.value = null
      return
    }
    void loadFacets()
  },
)

onMounted(async () => {
  await syncScope()
})

onBeforeUnmount(() => {
  if (keywordTimer !== null) clearTimeout(keywordTimer)
})

const caseTypeCount = computed(() => ({
  single: cases.value.filter((item) => item.case_type === 'SINGLE').length,
  static: cases.value.filter((item) => item.case_type === 'STATIC_MULTI').length,
  dynamic: cases.value.filter((item) => item.case_type === 'DYNAMIC_MULTI').length,
}))
</script>

<template>
  <div class="case-workbench-page">
    <PageHeader eyebrow="Assets · 用例库" title="用例资产">
      <template #title>
        <h1 class="page-title case-workbench-title">
          用例资产
          <button
            type="button"
            class="case-active-view-tag"
            :class="{ 'is-preview': previewing }"
            title="点击打开视图设置继续编辑或保存"
            @click="openSettings"
          >
            {{ activeViewName }} · {{ layoutLabel }}<template v-if="previewing"> · 预览中（未保存）</template>
          </button>
        </h1>
      </template>
      <template #sub>
        <p class="page-sub">
          布局、展示列、左侧分类/标签栏、界面搜索栏条件及默认过滤均可按视图定制；点击右上
          <svg class="inline-block h-3 w-3 -translate-y-px" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <circle cx="12" cy="12" r="3" />
            <path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09a1.65 1.65 0 0 0-1-1.51 1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09a1.65 1.65 0 0 0 1.51-1 1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1Z" />
          </svg>
          配置或预览。
        </p>
      </template>
      <template #actions>
        <input ref="importInput" type="file" accept=".xlsx,.xlsm" class="hidden" @change="onImport" />
        <ActionMenu v-if="flowMenuItems.length" :items="flowMenuItems" label="跨团队流转" size="sm" />
        <ActionMenu v-if="ioMenuItems.length" :items="ioMenuItems" label="导入 / 导出" size="sm" />
        <button v-if="canBatchTask" class="btn-ghost" title="选择当前页、跨页筛选结果或全部启用用例执行" @click="openBatch">
          <svg class="h-3.5 w-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <path d="m5 12 4 4L19 6" />
          </svg>
          批量执行<span v-if="selectedActiveIds.length">（{{ selectedActiveIds.length }}）</span>
        </button>
        <button v-if="canCreateCase" class="btn-primary" @click="openCreate">＋ 新建用例</button>
        <button
          type="button"
          class="case-gear-btn"
          :class="{ 'has-custom': workbench.activeViewId !== null && !previewing, 'has-draft': previewing }"
          title="视图设置（切视图 / 定制布局、列字段、搜索条件与分类标签栏）"
          aria-label="视图设置"
          @click="openSettings"
        >
          <span class="case-gear-dot" />
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <circle cx="12" cy="12" r="3" />
            <path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 0 1 0 2.83 2 2 0 0 1-2.83 0l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-2 2 2 2 0 0 1-2-2v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 0 1-2.83 0 2 2 0 0 1 0-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1-2-2 2 2 0 0 1 2-2h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 0 1 0-2.83 2 2 0 0 1 2.83 0l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 2-2 2 2 0 0 1 2 2v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 0 1 2.83 0 2 2 0 0 1 0 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 2 2 2 2 0 0 1-2 2h-.09a1.65 1.65 0 0 0-1.51 1z" />
          </svg>
        </button>
      </template>
    </PageHeader>

    <div
      v-if="workbench.restoredDraft && previewing"
      class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-indigo-200 bg-indigo-50/70 px-4 py-2.5 text-xs text-indigo-800"
    >
      <span class="font-semibold">已恢复上次未保存的视图草稿</span>
      <span class="flex items-center gap-2 text-indigo-700">
        继续调整并保存，或放弃草稿回到已保存视图。
        <button type="button" class="btn-ghost btn-xs" @click="onDrawerDiscard">放弃草稿</button>
      </span>
    </div>

    <div
      v-if="isDevProject && canPull && upstreamUpdateList.length"
      class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-amber-200 bg-amber-50/70 px-4 py-2.5 text-xs text-amber-900"
    >
      <div class="flex flex-wrap items-center gap-2">
        <span class="h-2 w-2 rounded-full bg-amber-500" aria-hidden="true" />
        <span class="font-semibold">检测到 {{ upstreamUpdateList.length }} 条 QA 上游基线更新</span>
        <button
          v-for="up in upstreamUpdateList.slice(0, 6)"
          :key="up.dev_case_id"
          type="button"
          class="rounded-full border border-amber-300 bg-white px-2.5 py-0.5 font-mono text-[11px] font-medium text-amber-800 hover:border-amber-500 hover:bg-amber-100"
          @click="openUpstreamDiffById(up.dev_case_id)"
        >
          {{ up.dev_case_code }} (v{{ up.upstream_version }})
        </button>
      </div>
      <button class="btn-ghost btn-xs" @click="loadUpstreamUpdates">刷新基线</button>
    </div>

    <div class="case-workbench-workspace">
      <CaseExplorerSidebar
        :visible="showExplorer"
        :facet-field="effective.explorer.facetField"
        :facet-label="facetLabel"
        :items="facets?.items ?? []"
        :tags="facets?.tags ?? []"
        :active-facet-value="activeFacetValue"
        :active-tag="runtimeFilters.tag"
        :total="facets?.total ?? total"
        :show-tags="effective.explorer.showTags"
        :loading="facetsLoading"
        @select-facet="onFacetSelect"
        @select-tag="onTagSelect"
      />

      <section class="case-workbench-canvas">
        <CaseRuntimeSearchBar
          :filters="runtimeFilters"
          :descriptors="searchDescriptors"
          :preset-rules="presetPills"
          :active-tag="runtimeFilters.tag"
          :has-runtime-input="hasRuntimeInput"
          @update-field="onRuntimeField"
          @clear-runtime="clearRuntimeFilters"
          @clear-tag="onTagSelect('')"
        />

        <div v-if="selectedIds.length" class="case-bulk-bar">
          <strong>已选 {{ selectedIds.length }} 条用例</strong>
          <span v-if="selectedNonExecutableCount" class="case-bulk-hint">
            （其中 {{ selectedNonExecutableCount }} 条未启用，仅用于打标/删除/流转）
          </span>
          <button v-if="canUpdateCase" type="button" class="case-toolbar-btn case-toolbar-btn--xs" @click="openBatchFields">
            批量打标 / 设字段
          </button>
          <button v-if="canBatchTask" type="button" class="case-toolbar-btn case-toolbar-btn--xs" @click="openBatch">
            批量执行
          </button>
          <button
            v-if="canInProject('case:delete')"
            type="button"
            class="case-toolbar-btn case-toolbar-btn--xs case-toolbar-btn--danger"
            :disabled="batchDeleting"
            @click="batchDeleteCases"
          >
            {{ batchDeleting ? '删除中…' : '批量删除' }}
          </button>
          <button type="button" class="case-toolbar-btn case-toolbar-btn--xs" style="margin-left: auto" @click="clearSelection">
            取消勾选
          </button>
        </div>

        <div class="case-content-card">
          <div class="case-content-card__body">
            <CaseDataTable
              v-if="effective.layout === 'TABLE'"
              :cases="cases"
              :columns="visibleColumns"
              :density="effective.density"
              :group-by="effective.groupBy"
              :selected-ids="selectedIds"
              :all-filtered-selected="allFilteredSelected"
              :selecting-all="selectingAll"
              :loading="loading"
              :skeleton-rows="Math.min(pageSize, 10)"
              @open="openDetail"
              @select-change="onTableSelectChange"
              @select-all="onTableSelectAll"
              @filter-tag="filterByTag"
            >
              <template #row-actions="{ item }">
                <RowActions :items="caseRowActions(item)" />
              </template>
            </CaseDataTable>
            <CaseCardWall
              v-else-if="effective.layout === 'CARD'"
              :cases="cases"
              :columns="visibleColumns"
              @open="openDetail"
            />
            <CaseSplitView
              v-else
              :cases="cases"
              :columns="visibleColumns"
              :selected-id="splitSelectedId"
              :density="effective.density"
              @select="splitSelectedId = $event"
              @open="openDetail"
            />
          </div>
          <div class="case-content-card__foot">
            <span>
              共匹配 {{ total }} 条用例（当前页 {{ cases.length }} 条：单轮 {{ caseTypeCount.single }} · 静态
              {{ caseTypeCount.static }} · 动态 {{ caseTypeCount.dynamic }}）
            </span>
            <div class="case-pager">
              <select :value="pageSize" class="input case-slim-select" @change="changePageSize(Number(($event.target as HTMLSelectElement).value))">
                <SelectButton />
                <option v-for="size in PAGE_SIZE_OPTIONS" :key="size" :value="size">每页 {{ size }} 条</option>
              </select>
              <button type="button" class="case-toolbar-btn case-toolbar-btn--xs" :disabled="page <= 1 || loading" @click="goPage(page - 1)">
                上一页
              </button>
              <span>第 {{ page }} / {{ pageCount }} 页</span>
              <button type="button" class="case-toolbar-btn case-toolbar-btn--xs" :disabled="page >= pageCount || loading" @click="goPage(page + 1)">
                下一页
              </button>
            </div>
          </div>
        </div>
      </section>
    </div>

    <!-- 批量执行 -->
    <BaseModal v-model="batchOpen" title="批量执行用例" subtitle="选择执行方式并设置并发、QPS 与重试策略" width="lg">
      <div class="space-y-4">
        <div class="space-y-2 rounded-xl border border-slate-200 bg-slate-50 p-3">
          <p class="text-xs font-medium text-slate-700">执行范围</p>
          <label class="flex cursor-pointer items-start gap-2 rounded-lg border p-2.5" :class="batchForm.scope === 'SELECTED' ? 'border-indigo-200 bg-indigo-50' : 'border-slate-200'">
            <input v-model="batchForm.scope" type="radio" value="SELECTED" class="mt-1 h-4 w-4" />
            <span class="min-w-0 text-sm text-slate-800">
              已选用例（{{ selectedActiveIds.length }} 条启用）
              <span class="block text-[11px] text-slate-500">标题栏复选框可跨分页全选当前筛选结果。</span>
            </span>
          </label>
          <label class="flex cursor-pointer items-start gap-2 rounded-lg border p-2.5" :class="batchForm.scope === 'ALL_ACTIVE' ? 'border-indigo-200 bg-indigo-50' : 'border-slate-200'">
            <input v-model="batchForm.scope" type="radio" value="ALL_ACTIVE" class="mt-1 h-4 w-4" />
            <span class="min-w-0 text-sm text-slate-800">
              全部启用用例（{{ allActiveLoading ? '统计中…' : `${allActiveCount} 条` }}）
            </span>
          </label>
        </div>
        <div class="rounded-xl border border-indigo-200 bg-indigo-50 px-3 py-2 text-xs text-indigo-700">
          本次将执行 <span class="font-semibold">{{ batchScopeCount }}</span> 条用例。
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
              <option v-for="env in environments" :key="env.id" :value="env.id">{{ env.name }}（{{ env.code }}）</option>
            </select>
          </div>
        </div>
        <ScheduleField v-model="batchForm.schedule" :disabled="batchCreating" />
        <div class="grid gap-3 sm:grid-cols-2">
          <div>
            <label class="label">并发数</label>
            <input v-model.number="batchForm.concurrency" class="input" type="number" min="1" max="200" />
          </div>
          <div>
            <label class="label">QPS 上限</label>
            <input v-model.number="batchForm.qps_limit" class="input" type="number" min="0.1" max="100" step="0.5" />
          </div>
        </div>
        <div class="space-y-3 rounded-xl border border-slate-200 bg-slate-50 p-3">
          <label class="flex items-start gap-2 text-sm text-slate-700">
            <input v-model="batchForm.retry_on_error" type="checkbox" class="mt-0.5 h-4 w-4" />
            <span>异常失败自动重试</span>
          </label>
          <div class="grid gap-3 sm:grid-cols-2" :class="batchForm.retry_on_error ? '' : 'pointer-events-none opacity-40'">
            <div>
              <label class="label">最大重试次数</label>
              <input v-model.number="batchForm.max_error_retries" class="input" type="number" min="0" max="10" />
            </div>
            <div>
              <label class="label">基础退避（秒）</label>
              <input v-model.number="batchForm.retry_backoff_seconds" class="input" type="number" min="0" max="60" step="0.5" />
            </div>
          </div>
        </div>
        <label class="flex items-start gap-2 text-sm text-slate-700">
          <input v-model="batchForm.enable_self_check" type="checkbox" class="mt-0.5 h-4 w-4" />
          <span>失败追问自检</span>
        </label>
        <label v-if="batchForm.schedule.type === 'IMMEDIATE'" class="flex items-center gap-2 text-sm text-slate-700">
          <input v-model="batchForm.auto_start" type="checkbox" class="h-4 w-4" />
          创建后立即启动
        </label>
      </div>
      <template #footer>
        <button class="btn-ghost" @click="batchOpen = false">取消</button>
        <button class="btn-primary" :disabled="batchCreating" @click="submitBatch">
          {{ batchCreating ? '创建中…' : batchForm.schedule.type === 'IMMEDIATE' ? `创建并执行（${batchScopeCount} 条）` : `创建定时任务（${batchScopeCount} 条）` }}
        </button>
      </template>
    </BaseModal>

    <!-- 批量打标 / 设字段 -->
    <BaseModal v-model="batchFieldsOpen" title="批量打标 / 设置自定义字段" :subtitle="`将对选中的 ${selectedIds.length} 条用例生效`" width="lg">
      <div class="space-y-4">
        <div class="grid gap-3 sm:grid-cols-2">
          <div>
            <label class="label">追加标签（逗号分隔）</label>
            <input v-model="batchFieldsForm.addTags" class="input" placeholder="例如：高危, 本周回归" />
          </div>
          <div>
            <label class="label">移除标签（逗号分隔）</label>
            <input v-model="batchFieldsForm.removeTags" class="input" placeholder="留空表示不删除标签" />
          </div>
        </div>
        <div v-if="customEditFields.length" class="space-y-2 rounded-xl border border-line bg-slate-50/60 p-3">
          <p class="text-[11px] font-medium text-slate-600">批量设置自定义字段（留空表示不修改）</p>
          <div class="grid gap-3 sm:grid-cols-2">
            <div v-for="field in customEditFields" :key="field.id">
              <label class="label">{{ field.label }}</label>
              <select
                v-if="field.field_type === 'SELECT'"
                v-model="batchFieldsForm.values[field.key]"
                class="input"
              >
                <SelectButton />
                <option value="">不修改</option>
                <option v-for="option in field.options ?? []" :key="option.value" :value="option.value">{{ option.label }}</option>
              </select>
              <select v-else-if="field.field_type === 'BOOLEAN'" v-model="batchFieldsForm.values[field.key]" class="input">
                <SelectButton />
                <option value="">不修改</option>
                <option value="true">是</option>
                <option value="false">否</option>
              </select>
              <input v-else v-model="batchFieldsForm.values[field.key]" class="input" :placeholder="field.field_type === 'MULTI_SELECT' ? '多个值用逗号分隔' : '留空表示不修改'" />
            </div>
          </div>
        </div>
        <div v-else class="rounded-xl border border-dashed border-line px-4 py-5 text-center text-xs text-slate-500">
          当前项目还没有自定义字段，可在「视图设置 → 管理字段定义」中创建。
        </div>
      </div>
      <template #footer>
        <button class="btn-ghost" :disabled="batchFieldsSaving" @click="batchFieldsOpen = false">取消</button>
        <button class="btn-primary" :disabled="batchFieldsSaving" @click="submitBatchFields">
          {{ batchFieldsSaving ? '更新中…' : '确认批量更新' }}
        </button>
      </template>
    </BaseModal>

    <!-- 导入 -->
    <BaseModal v-model="importOpen" title="导入用例" :subtitle="importFile ? importFile.name : ''" width="lg">
      <div class="space-y-4">
        <div class="space-y-1.5">
          <span class="label">编号已存在时的处理策略</span>
          <div class="flex flex-wrap gap-2">
            <button
              v-for="option in IMPORT_CONFLICT_OPTIONS"
              :key="option.value"
              class="rounded-xl border px-3 py-1.5 text-xs font-medium"
              :class="importConflict === option.value ? 'border-brand bg-brand/5 text-ink' : 'border-line bg-white text-slate-500'"
              :disabled="importBusy"
              :title="option.hint"
              @click="changeConflict(option.value)"
            >
              {{ option.label }}
            </button>
          </div>
        </div>
        <div v-if="importPreviewing" class="rounded-xl border border-line bg-slate-50 px-4 py-6 text-center text-xs text-slate-500">
          正在预检文件…
        </div>
        <template v-else-if="importPreview">
          <div class="grid grid-cols-2 gap-2 sm:grid-cols-5">
            <div v-for="stat in importStats" :key="stat.label" class="rounded-xl border border-line bg-white px-3 py-2">
              <p class="text-[11px] text-slate-500">{{ stat.label }}</p>
              <p class="text-lg font-semibold" :class="stat.className">{{ stat.value }}</p>
            </div>
          </div>
          <div class="max-h-72 overflow-auto rounded-xl border border-line">
            <table class="table-shell">
              <thead><tr><th class="th w-16">序号</th><th class="th">用例编号</th><th class="th w-20">动作</th><th class="th">说明</th></tr></thead>
              <tbody>
                <tr v-for="item in importPreview.items" :key="`${item.row}-${item.code ?? ''}`">
                  <td class="td text-xs">{{ item.row }}</td>
                  <td class="td font-mono text-xs">{{ item.code || '—' }}</td>
                  <td class="td"><span class="text-[11px] font-medium" :class="IMPORT_ACTION_META[item.action].className">{{ IMPORT_ACTION_META[item.action].label }}</span></td>
                  <td class="td text-xs text-slate-500">{{ item.message || '—' }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <div v-if="importPreview.warnings.length" class="rounded-xl border border-amber-200 bg-amber-50 p-3 text-[11px] text-amber-800">
            <p class="font-medium">文件级提示</p>
            <ul class="mt-1 list-disc space-y-0.5 pl-4"><li v-for="(warning, index) in importPreview.warnings" :key="index">{{ warning }}</li></ul>
          </div>
        </template>
        <div v-else class="rounded-xl border border-dashed border-line px-4 py-6 text-center text-xs text-slate-500">没有可预览的内容，请重新选择文件。</div>
      </div>
      <template #footer>
        <button class="btn-ghost" :disabled="importRunning" @click="importOpen = false">取消</button>
        <button class="btn-primary" :disabled="importBusy || !importHasWrites" @click="confirmImport">
          {{ importRunning ? '导入中…' : `确认导入（${importPreview?.created ?? 0} 新增 / ${importPreview?.updated ?? 0} 更新）` }}
        </button>
      </template>
    </BaseModal>

    <!-- 上游 Diff -->
    <BaseModal v-model="diffOpen" title="上游字段级 Diff" :subtitle="diffData ? `${diffData.dev_case_code} ← QA ${diffData.upstream_case_id} v${diffData.upstream_version}` : ''" width="xl">
      <div v-if="diffLoading" class="py-10 text-center text-sm text-slate-500">正在比对上游版本…</div>
      <EmptyState v-else-if="!diffData || diffData.changes.length === 0" title="没有字段差异" description="本地用例已与 QA 最新版本一致。" />
      <div v-else class="max-h-[480px] overflow-auto rounded-xl border border-line">
        <table class="table-shell">
          <thead><tr><th class="th w-48">字段</th><th class="th">本地当前值</th><th class="th">QA 最新值</th></tr></thead>
          <tbody>
            <tr v-for="change in diffData.changes" :key="change.path">
              <td class="td text-xs"><p class="font-medium text-slate-700">{{ change.label }}</p><p class="font-mono text-[10px] text-slate-400">{{ change.path }}</p></td>
              <td class="td max-w-[260px] whitespace-pre-wrap break-all text-xs text-rose-700">{{ change.old == null ? '—' : JSON.stringify(change.old, null, 2) }}</td>
              <td class="td max-w-[260px] whitespace-pre-wrap break-all text-xs text-emerald-700">{{ change.new == null ? '—' : JSON.stringify(change.new, null, 2) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <template #footer>
        <input v-model="diffIgnoreReason" class="input mr-auto max-w-xs text-xs" maxlength="200" placeholder="忽略原因（可选，记入审计）" />
        <button class="btn-ghost" @click="diffOpen = false">关闭</button>
        <button class="btn-ghost" :disabled="diffSyncing || !diffData" @click="ignoreUpstreamVersion">忽略此版本</button>
      </template>
    </BaseModal>

    <!-- 流转 -->
    <BaseModal
      v-model="flowOpen"
      :title="flowDirection === 'DEV_TO_QA' ? '提交用例到 QA 评审' : '下发用例到 DEV 团队'"
      :subtitle="flowDirection === 'DEV_TO_QA' ? '提交时立即运行五道门禁' : '提交时运行三道前置体检'"
      width="lg"
    >
      <div class="space-y-3">
        <div class="rounded-xl border border-indigo-200 bg-indigo-50 px-3 py-2 text-xs text-indigo-700">
          本次将提交 <span class="font-semibold">{{ flowTargetIds.length }}</span> 条用例；门禁失败会直接拦截并保留审计记录。
        </div>
        <div v-if="flowSkippedSummary.inFlight || flowSkippedSummary.statusInvalid" class="rounded-xl border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-800">
          已自动跳过不可流转用例：在途 {{ flowSkippedSummary.inFlight }} 条，状态不符合 {{ flowSkippedSummary.statusInvalid }} 条。
        </div>
        <div>
          <label class="label">流转说明（可选）</label>
          <textarea v-model="flowNote" class="input min-h-24" placeholder="说明本次流转的业务背景、口径变更或联调结论" />
        </div>
        <div>
          <label class="label">附带执行 Trace UID（可选）</label>
          <input v-model="flowTraceUid" class="input font-mono text-xs" maxlength="64" placeholder="填入执行记录的 trace_uid" />
        </div>
      </div>
      <template #footer>
        <button class="btn-ghost" @click="flowOpen = false">取消</button>
        <button class="btn-primary" :disabled="flowSubmitting" @click="submitFlow">
          {{ flowSubmitting ? '门禁检查中…' : flowDirection === 'DEV_TO_QA' ? '确认提交' : '确认下发' }}
        </button>
      </template>
    </BaseModal>

    <BaseModal v-model="flowResultOpen" :title="flowResultDirection === 'DEV_TO_QA' ? '五道门禁体检结果' : '三道前置体检结果'" subtitle="逐条查看通过 / 失败原因" width="xl">
      <div class="max-h-[520px] space-y-3 overflow-auto">
        <div v-for="item in flowResults" :key="item.id" class="rounded-xl border p-3" :class="item.status === 'PENDING' ? 'border-emerald-200 bg-emerald-50/40' : 'border-rose-200 bg-rose-50/40'">
          <div class="flex flex-wrap items-center gap-2">
            <span class="font-mono text-xs text-indigo-600">流转单 #{{ item.id }}</span>
            <span class="text-xs font-medium text-slate-700">{{ item.title }}</span>
            <span class="text-[11px] text-slate-500">{{ item.status === 'PENDING' ? '已进入评审' : '门禁未通过' }}</span>
            <button v-if="item.status === 'PENDING'" class="btn-ghost btn-xs ml-auto" @click="flowResultOpen = false; router.push(`/approvals?category=CASE&box=outgoing&id=${item.id}`)">查看审批单</button>
            <button v-else-if="hasCodeDuplicateIssue(item) && item.source_case_id && canInProject('case:create')" class="btn-ghost btn-xs ml-auto" @click="copyFromFlowResult(item)">复制为新用例</button>
          </div>
          <div class="mt-2 grid gap-2 sm:grid-cols-2">
            <div v-for="gate in item.gate_report?.gates ?? []" :key="gate.key" class="rounded-lg border bg-white px-2.5 py-2 text-[11px]" :class="gate.passed ? 'border-emerald-200' : 'border-rose-200'">
              <p class="font-medium" :class="gate.passed ? 'text-emerald-700' : 'text-rose-700'">Gate {{ gate.index }} · {{ gate.name }} · {{ gate.passed ? '通过' : '失败' }}</p>
              <ul v-if="gate.issues.length" class="mt-1 list-disc space-y-0.5 pl-4 text-rose-600"><li v-for="(issue, index) in gate.issues" :key="index">{{ issue }}</li></ul>
            </div>
          </div>
        </div>
      </div>
      <template #footer>
        <button v-if="flowResults.some((item) => item.status === 'PENDING')" class="btn-ghost mr-auto" @click="flowResultOpen = false; router.push('/approvals?category=CASE&box=outgoing')">前往「我发起的」审批列表</button>
        <button class="btn-primary" @click="flowResultOpen = false">知道了</button>
      </template>
    </BaseModal>

    <TestCaseDrawer
      v-model="drawerOpenCase"
      :case-data="null"
      :copy-from="copySource"
      :environments="environments"
      :templates="templates"
      :models="models"
      :fields="fieldDefinitions"
      :saving="saving"
      @submit="submitCase"
    />

    <CaseFieldDrawer
      v-if="fieldDrawerOpen"
      :fields="workbench.fields"
      :can-update="canUpdateCase"
      @close="fieldDrawerOpen = false"
      @create-field="createCustomField"
      @update-field="updateCustomField"
      @delete-field="removeCustomField"
    />

    <CaseViewSettingsDrawer
      :model-value="drawerOpen"
      :config="effective"
      :views="workbench.views"
      :active-view-id="workbench.activeViewId"
      :default-view-id="workbench.defaultViewId"
      :dirty="previewing"
      :can-update="canUpdateCase"
      :column-catalog="workbench.columnCatalog"
      :filter-catalog="workbench.filterCatalog"
      :identity="workbench.effectiveIdentity"
      :creating-new-view="workbench.creatingNewView"
      :saving="saving"
      @minimize="onDrawerMinimize"
      @discard="onDrawerDiscard"
      @update="onDrawerUpdate"
      @new-view="onDrawerNewView"
      @update-identity="onDrawerIdentity"
      @select-view="onSelectView"
      @select-system="onSelectSystem"
      @save="onSaveView"
      @set-default="onSetDefault"
      @delete-view="onDeleteView"
      @copy-view="onCopyView"
      @export-view="onExportView"
      @import-view="onImportView"
      @open-fields="fieldDrawerOpen = true"
    />
  </div>
</template>
