<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { useRouter } from 'vue-router'
import { api } from '../api'
import type { CaseImportAction, CaseImportConflict, CaseImportResult } from '../api'
import BaseModal from '../components/BaseModal.vue'
import EmptyState from '../components/EmptyState.vue'
import PageHeader from '../components/PageHeader.vue'
import PaginationBar from '../components/PaginationBar.vue'
import ScheduleField from '../components/ScheduleField.vue'
import StatusPill from '../components/StatusPill.vue'
import TestCaseDrawer from './components/TestCaseDrawer.vue'
import type {
  CasePayload,
  CasePromotion,
  Environment,
  ModelConfig,
  PromptListItem,
  TestCase,
  UpstreamCaseItem,
  UpstreamDiffResult,
  UpstreamUpdateItem,
} from '../types'
import { errorMessage } from '../utils/errors'
import { fetchAllPages, readPageSize, savePageSize } from '../utils/pagination'
import {
  caseTypeLabel,
  formatDateTime,
  truncate,
} from '../utils/format'
import {
  defaultSchedule,
  normalizeSchedule,
  schedulePayload,
  scheduleSummary,
  scheduleValidationError,
} from '../utils/schedule'
import { useDebugStore } from '../stores/debug'
import { useAuthStore } from '../stores/auth'
import { useToastStore } from '../stores/toast'
import { useWorkspaceStore } from '../stores/workspace'
import SelectButton from '../components/SelectButton.vue'

const router = useRouter()
const toast = useToastStore()
const auth = useAuthStore()
const debugStore = useDebugStore()
const workspace = useWorkspaceStore()

const isDevProject = computed(() => workspace.currentProject?.stage === 'DEV')
const isQaProject = computed(() => workspace.currentProject?.stage === 'QA')
const canPull = computed(() => auth.can('case_flow:pull') || workspace.can('case_flow:pull'))
const canSubmitPromotion = computed(
  () => auth.can('case_flow:promote_submit') || workspace.can('case_flow:promote_submit'),
)
const canApprovePromotion = computed(
  () => auth.can('case_flow:promote_approve') || workspace.can('case_flow:promote_approve'),
)
const canMarkGolden = computed(
  () => auth.can('case:tier_golden') || workspace.can('case:tier_golden'),
)

const cases = ref<TestCase[]>([])
const total = ref(0)
const page = ref(1)
const PAGE_SIZE_OPTIONS = [20, 50, 100]
const pageSize = ref(readPageSize('cases.pageSize', 20, PAGE_SIZE_OPTIONS))
const keyword = ref('')
const tag = ref('')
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
const pullOpen = ref(false)
const upstreamLoading = ref(false)
const upstreamCases = ref<UpstreamCaseItem[]>([])
const upstreamTotal = ref(0)
const selectedUpstreamIds = ref<number[]>([])
const pullConflict = ref<'skip' | 'overwrite' | 'new_lineage'>('skip')
const pulling = ref(false)
const upstreamFilters = reactive({ tag: '', caliber: '', module: '', keyword: '' })

const diffOpen = ref(false)
const diffLoading = ref(false)
const diffData = ref<UpstreamDiffResult | null>(null)
const diffSyncing = ref(false)

const promotionOpen = ref(false)
const promotionSubmitting = ref(false)
const promotionNote = ref('')
const promotionTargetIds = ref<number[]>([])
const promotionResultOpen = ref(false)
const promotionResults = ref<CasePromotion[]>([])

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

async function openPull(): Promise<void> {
  toast.error('直接拉取已停用，请由 QA 在用例库发起「下发用例给开发」')
}

async function loadUpstreamCases(): Promise<void> {
  upstreamLoading.value = true
  try {
    const data = await api.caseFlow.upstreamCases({
      tag: upstreamFilters.tag.trim() || undefined,
      caliber: upstreamFilters.caliber.trim() || undefined,
      module: upstreamFilters.module.trim() || undefined,
      keyword: upstreamFilters.keyword.trim() || undefined,
      page: 1,
      page_size: 100,
    })
    upstreamCases.value = data.items
    upstreamTotal.value = data.total
  } catch (exc) {
    upstreamCases.value = []
    upstreamTotal.value = 0
    toast.error(errorMessage(exc))
  } finally {
    upstreamLoading.value = false
  }
}

function toggleUpstream(id: number): void {
  const index = selectedUpstreamIds.value.indexOf(id)
  if (index >= 0) selectedUpstreamIds.value.splice(index, 1)
  else selectedUpstreamIds.value.push(id)
}

async function submitPull(): Promise<void> {
  if (!selectedUpstreamIds.value.length) {
    toast.error('请先选择要拉取的 QA 用例')
    return
  }
  pulling.value = true
  try {
    const result = await api.caseFlow.pull({
      qa_case_ids: [...selectedUpstreamIds.value],
      conflict_policy: pullConflict.value,
    })
    const summary = [`新增 ${result.created}`, `更新 ${result.updated}`]
    if (result.skipped) summary.push(`跳过 ${result.skipped}`)
    if (result.failed) summary.push(`失败 ${result.failed}`)
    toast.success(`拉取完成：${summary.join('，')}`)
    pullOpen.value = false
    await Promise.all([loadCases(), loadUpstreamUpdates()])
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    pulling.value = false
  }
}

async function openUpstreamDiff(item: TestCase): Promise<void> {
  diffOpen.value = true
  diffLoading.value = true
  diffData.value = null
  try {
    diffData.value = await api.caseFlow.upstreamDiff(item.id)
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    diffLoading.value = false
  }
}

async function syncFromUpstream(): Promise<void> {
  const data = diffData.value
  if (!data) return
  diffSyncing.value = true
  try {
    await api.caseFlow.syncUpstream(data.dev_case_id)
    toast.success('已用 QA 最新快照覆盖本地用例')
    diffOpen.value = false
    await Promise.all([loadCases(), loadUpstreamUpdates()])
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    diffSyncing.value = false
  }
}

async function ignoreUpstreamVersion(): Promise<void> {
  const data = diffData.value
  if (!data) return
  try {
    await api.caseFlow.ignoreUpstream(data.dev_case_id)
    toast.success('已忽略该上游版本，本地调测稿保持不变')
    diffOpen.value = false
    await loadUpstreamUpdates()
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

function openPromotion(item?: TestCase): void {
  const ids = item ? [item.id] : [...selectedIds.value]
  if (!ids.length) {
    toast.error('请先勾选要申请晋级的 Dev 用例')
    return
  }
  promotionTargetIds.value = ids
  promotionNote.value = ''
  promotionResults.value = []
  promotionOpen.value = true
}

async function submitPromotion(): Promise<void> {
  promotionSubmitting.value = true
  try {
    const results = await api.caseFlow.submitPromotions({
      source_case_ids: promotionTargetIds.value,
      note: promotionNote.value.trim() || null,
    })
    promotionResults.value = results
    promotionOpen.value = false
    promotionResultOpen.value = true
    await Promise.all([loadCases(), loadUpstreamUpdates()])
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    promotionSubmitting.value = false
  }
}

async function submitTransferToDev(): Promise<void> {
  if (!selectedIds.value.length) {
    toast.error('请先勾选要下发给开发的 QA 用例')
    return
  }
  try {
    const results = await api.caseFlow.submitTransfer({
      source_case_ids: [...selectedIds.value],
    })
    toast.success(`已提交 ${results.length} 条 QA→DEV 下发单，等待开发审批`)
    selectedIds.value = []
    await router.push({ name: 'promotions' })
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
  batchForm.scope === 'ALL_ACTIVE' ? allActiveCount.value : selectedIds.value.length,
)

const activeOnPage = computed(() => cases.value.filter((item) => item.status === 'ACTIVE'))

const pageAllSelected = computed(
  () =>
    activeOnPage.value.length > 0 &&
    activeOnPage.value.every((item) => selectedIds.value.includes(item.id)),
)

const pageSelectableCount = computed(() => activeOnPage.value.length)

const pageCount = computed(() => Math.max(1, Math.ceil(total.value / pageSize.value)))

const typeCount = computed(() => ({
  single: cases.value.filter((item) => item.case_type === 'SINGLE').length,
  static: cases.value.filter((item) => item.case_type === 'STATIC_MULTI').length,
  dynamic: cases.value.filter((item) => item.case_type === 'DYNAMIC_MULTI').length,
}))

async function loadOptions(): Promise<void> {
  try {
    const [envPage, templatePage, modelPage] = await Promise.all([
      auth.can('environment:read')
        ? api.environments.list({ page_size: 200 }).catch(() => ({ items: [] as Environment[] }))
        : Promise.resolve({ items: [] as Environment[] }),
      auth.can('prompt:read')
        ? api.prompts.list({ page_size: 200 }).catch(() => ({ items: [] as PromptListItem[] }))
        : Promise.resolve({ items: [] as PromptListItem[] }),
      auth.can('model:read')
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

let casesLoadSeq = 0

async function loadCases(): Promise<boolean> {
  const seq = ++casesLoadSeq
  loading.value = true
  try {
    const pageData = await api.cases.list({
      page: page.value,
      page_size: pageSize.value,
      keyword: keyword.value.trim() || undefined,
      tag: tag.value.trim() || undefined,
      case_type: caseType.value || undefined,
      status: status.value || undefined,
      grading_mode: gradingMode.value || undefined,
      review_status: reviewStatus.value || undefined,
    })
    if (seq !== casesLoadSeq) return false
    cases.value = pageData.items
    total.value = pageData.total
    if (cases.value.length === 0 && page.value > 1) {
      page.value -= 1
      await loadCases()
    }
    return true
  } catch (exc) {
    if (seq !== casesLoadSeq) return false
    toast.error(errorMessage(exc))
    return false
  } finally {
    if (seq === casesLoadSeq) loading.value = false
  }
}

async function refreshCases(): Promise<void> {
  if (await loadCases()) toast.success('刷新成功')
}

function applyFilters(): void {
  page.value = 1
  void loadCases()
}

function filterByTag(value: string): void {
  tag.value = value
  page.value = 1
  void loadCases()
}

function resetFilters(): void {
  keyword.value = ''
  tag.value = ''
  caseType.value = ''
  status.value = ''
  gradingMode.value = ''
  reviewStatus.value = ''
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
    await api.cases.export('json', {
      case_type: caseType.value || undefined,
      status: status.value || undefined,
      tag: tag.value.trim() || undefined,
      grading_mode: gradingMode.value || undefined,
      review_status: reviewStatus.value || undefined,
      keyword: keyword.value.trim() || undefined,
    })
    toast.success('已导出当前筛选结果')
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

// ---------------------------------------------------------------- 批量执行
function toggleSelect(item: TestCase): void {
  if (item.status !== 'ACTIVE') return
  const index = selectedIds.value.indexOf(item.id)
  if (index >= 0) selectedIds.value.splice(index, 1)
  else selectedIds.value.push(item.id)
}

function togglePageSelection(): void {
  if (pageAllSelected.value) {
    const pageIds = new Set(cases.value.map((item) => item.id))
    selectedIds.value = selectedIds.value.filter((id) => !pageIds.has(id))
    return
  }
  const ids = cases.value
    .filter((item) => item.status === 'ACTIVE')
    .map((item) => item.id)
  selectedIds.value = Array.from(new Set([...selectedIds.value, ...ids]))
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
    const ids = all
      .filter((item) => item.status === 'ACTIVE')
      .map((item) => item.id)
    selectedIds.value = Array.from(new Set([...selectedIds.value, ...ids]))
    toast.success(`已选中 ${ids.length} 条筛选结果（仅启用用例可执行）`)
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    selectingAll.value = false
  }
}

function clearSelection(): void {
  selectedIds.value = []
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
  const stamp = new Date()
  batchForm.name = `批量执行 ${stamp.getMonth() + 1}/${stamp.getDate()} ${String(stamp.getHours()).padStart(2, '0')}:${String(stamp.getMinutes()).padStart(2, '0')}`
  batchForm.environment_id = null
  batchForm.scope = selectedIds.value.length > 0 ? 'SELECTED' : 'ALL_ACTIVE'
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
  if (batchForm.scope === 'SELECTED' && selectedIds.value.length === 0) {
    toast.error('请先勾选用例，或将执行范围切换为「全部启用用例」')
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
      case_ids: batchForm.scope === 'SELECTED' ? [...selectedIds.value] : [],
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
    selectedIds.value = []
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

onMounted(() => {
  void loadOptions()
  void loadCases()
  void loadUpstreamUpdates()
})
</script>

<template>
  <div class="space-y-4">
    <PageHeader
      eyebrow="Assets · 用例库"
      title="用例资产"
      description="单轮 / 静态多轮 / 动态多轮三类用例，支持批量执行、版本快照、字段 Diff、回滚、导入导出与单条调试。"
    >
      <template #actions>
        <input ref="importInput" type="file" accept=".json" class="hidden" @change="onImport" />
        <button
          v-if="isDevProject && canPull"
          class="btn-ghost"
          title="直接拉取已停用，请由 QA 发起下发流转单"
          @click="openPull"
        >
          等待测试下发
        </button>
        <button
          v-if="isQaProject && canSubmitPromotion"
          class="btn-ghost"
          title="将选中的 QA 用例下发至 DEV，等待开发审批合入"
          @click="submitTransferToDev"
        >
          下发用例给开发<span v-if="selectedIds.length">（{{ selectedIds.length }}）</span>
        </button>
        <button
          v-if="isDevProject && canSubmitPromotion"
          class="btn-ghost"
          title="将选中的 Dev 用例提交 QA 评审（先跑四道门禁）"
          @click="openPromotion()"
        >
          申请晋级<span v-if="selectedIds.length">（{{ selectedIds.length }}）</span>
        </button>
        <button
          v-if="isQaProject && canApprovePromotion"
          class="btn-ghost"
          @click="router.push({ name: 'promotions' })"
        >
          晋级评审工作台
        </button>
        <button v-if="auth.can('case:import')" class="btn-ghost" @click="triggerImport">导入 JSON</button>
        <button v-if="auth.can('case:export')" class="btn-ghost" @click="exportCases">导出 JSON</button>
        <button
          v-if="auth.can('task:create')"
          class="btn-ghost"
          title="选择当前页、跨页筛选结果或全部启用用例执行"
          @click="openBatch"
        >
          <svg class="h-4 w-4" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
            <path stroke-linecap="round" stroke-linejoin="round" d="m5 13 4 4L19 7" />
          </svg>
          批量执行<span v-if="selectedIds.length">（{{ selectedIds.length }}）</span>
        </button>
        <button v-if="auth.can('case:create')" class="btn-primary" @click="openCreate">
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
          placeholder="搜索编号 / 名称 / 描述 / 标签（分号分隔多词）"
          @keyup.enter="applyFilters"
        />
      </div>
      <div class="w-44 sm:w-52">
        <label class="label">用例标签</label>
        <input
          v-model="tag"
          class="input"
          placeholder="模糊匹配标签（分号分隔）"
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

    <div class="card overflow-hidden">
      <div class="flex flex-wrap items-center justify-between gap-2 border-b border-slate-200 px-4 py-3">
        <div class="flex flex-wrap items-center gap-2 text-[11px] text-slate-500">
          <span>当前页：单轮 {{ typeCount.single }} · 静态 {{ typeCount.static }} · 动态 {{ typeCount.dynamic }}</span>
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <span v-if="selectedIds.length" class="text-[11px] text-indigo-600">
            已选 {{ selectedIds.length }} 条
          </span>
          <button class="btn-ghost btn-xs" @click="selectAllFiltered">全选筛选结果（跨页）</button>
          <button v-if="selectedIds.length" class="btn-ghost btn-xs" @click="clearSelection">
            清空选择
          </button>
          <button class="btn-ghost btn-xs" @click="refreshCases">
            刷新
          </button>
        </div>
      </div>

      <div class="overflow-x-auto">
        <table class="table-shell">
          <thead>
            <tr>
              <th class="th w-10">
                <input
                  type="checkbox"
                  class="h-4 w-4 rounded border-slate-300 bg-white"
                  :checked="pageAllSelected"
                  :disabled="pageSelectableCount === 0"
                  title="全选当前页启用用例"
                  @change="togglePageSelection"
                />
              </th>
              <th class="th">用例</th>
              <th class="th">关联配置</th>
              <th class="th">更新时间</th>
              <th class="th sticky right-0 z-10 bg-white text-right">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="item in cases" :key="item.id">
              <td class="td">
                <input
                  type="checkbox"
                  class="h-4 w-4 rounded border-slate-300 bg-white"
                  :checked="selectedIds.includes(item.id)"
                  :disabled="item.status !== 'ACTIVE'"
                  :title="item.status === 'ACTIVE' ? '选择该用例' : '仅启用用例可批量执行'"
                  @change="toggleSelect(item)"
                />
              </td>
              <td class="td max-w-[380px]">
                <div class="flex flex-wrap items-center gap-x-2 gap-y-1">
                  <button
                    class="font-mono text-xs text-indigo-600 transition hover:text-indigo-800 hover:underline"
                    @click="openDetail(item)"
                  >
                    {{ item.code }}
                  </button>
                  <span class="rounded bg-slate-100 px-1.5 py-0.5 text-[10px] text-slate-600">
                    {{ caseTypeLabel(item.case_type) }}
                  </span>
                  <StatusPill :status="item.status" size="sm" />
                  <span class="font-mono text-[10px] text-slate-500">v{{ item.current_version }}</span>
                  <span class="rounded bg-slate-100 px-1 py-0.5 text-[10px] text-slate-500">{{ item.priority }}</span>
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
                    title="QA 上游已有新版本，可查看字段级 Diff 后同步"
                  >
                    上游有更新
                  </span>
                </div>
                <button
                  class="mt-1 block max-w-full truncate text-left text-sm text-slate-800 transition hover:text-brand"
                  :title="item.name"
                  @click="openDetail(item)"
                >
                  {{ item.name }}
                </button>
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
                    @click="filterByTag(itemTag)"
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
              <td class="td max-w-[220px] text-[11px] text-slate-500">
                <p class="truncate text-slate-600">{{ item.environment_name || '未绑定环境' }}</p>
                <p class="truncate">模拟：{{ item.simulator_template_name || '—' }}</p>
                <p class="truncate">裁判：{{ item.judge_template_name || '—' }}</p>
              </td>
              <td class="td text-xs text-slate-500">{{ formatDateTime(item.updated_at) }}</td>
              <td class="td sticky right-0 z-10 bg-white">
                <div class="flex flex-wrap justify-end gap-1">
                  <button class="btn-ghost btn-xs" @click="openDetail(item)">详情</button>
                  <button
                    v-if="isDevProject && canPull && item.upstream_case_id"
                    class="btn-ghost btn-xs"
                    @click="openUpstreamDiff(item)"
                  >
                    上游 Diff
                  </button>
                  <button
                    v-if="isDevProject && canSubmitPromotion"
                    class="btn-ghost btn-xs"
                    @click="openPromotion(item)"
                  >
                    申请晋级
                  </button>
                  <button
                    v-if="isQaProject && canMarkGolden"
                    class="btn-ghost btn-xs"
                    @click="toggleGolden(item)"
                  >
                    {{ item.case_tier === 'QA_GOLDEN' ? '取消黄金' : '标记黄金' }}
                  </button>
                  <button v-if="auth.can('case:create')" class="btn-ghost btn-xs" @click="openCopy(item)">复制</button>
                  <button
                    v-if="auth.can('case:debug')"
                    class="btn-ghost btn-xs"
                    :disabled="debugStore.isRunning(item.id)"
                    @click="debugCase(item)"
                  >
                    {{ debugStore.isRunning(item.id) ? '调试中…' : '调试' }}
                  </button>
                </div>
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
            v-if="auth.can('case:create')"
            class="btn-primary btn-xs mt-2"
            @click="openCreate"
          >
            新建用例
          </button>
        </EmptyState>
      </div>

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
              已选用例（{{ selectedIds.length }} 条）
              <span class="block text-[11px] text-slate-500">
                当前页勾选，或通过「全选筛选结果（跨页）」选中的用例。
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
            <input v-model.number="batchForm.concurrency" class="input" type="number" min="1" max="20" />
            <p class="mt-1 text-[10px] text-slate-500">同时执行的用例数上限，建议不超过被测服务承载能力。</p>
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
              class="mt-0.5 h-4 w-4 rounded border-slate-300 bg-white"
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
            class="mt-0.5 h-4 w-4 rounded border-slate-300 bg-white"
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
            class="h-4 w-4 rounded border-slate-300 bg-white"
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
      v-model="pullOpen"
      title="从测试基线拉取用例"
      subtitle="按标签 / 业务口径 / 模块 / 关键词筛选同域 QA 用例，拉取到当前 Dev 空间"
      width="xl"
    >
      <div class="space-y-4">
        <div class="grid gap-2 sm:grid-cols-4">
          <input v-model="upstreamFilters.keyword" class="input" placeholder="关键词" @keyup.enter="loadUpstreamCases" />
          <input v-model="upstreamFilters.tag" class="input" placeholder="标签" @keyup.enter="loadUpstreamCases" />
          <input v-model="upstreamFilters.module" class="input" placeholder="模块标签" @keyup.enter="loadUpstreamCases" />
          <input v-model="upstreamFilters.caliber" class="input" placeholder="业务口径关键词" @keyup.enter="loadUpstreamCases" />
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <button class="btn-ghost btn-xs" :disabled="upstreamLoading" @click="loadUpstreamCases">查询</button>
          <span class="text-[11px] text-slate-500">共 {{ upstreamTotal }} 条 QA 用例</span>
          <span class="ml-auto text-[11px] text-indigo-600">已选 {{ selectedUpstreamIds.length }} 条</span>
        </div>
        <div class="max-h-[420px] overflow-auto rounded-xl border border-line">
          <table class="table-shell">
            <thead>
              <tr>
                <th class="th w-10"></th>
                <th class="th">QA 用例</th>
                <th class="th w-28">层级</th>
                <th class="th w-32">Dev 配对</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="item in upstreamCases" :key="item.id">
                <td class="td">
                  <input
                    type="checkbox"
                    class="h-4 w-4 rounded border-slate-300 bg-white"
                    :checked="selectedUpstreamIds.includes(item.id)"
                    @change="toggleUpstream(item.id)"
                  />
                </td>
                <td class="td">
                  <p class="font-mono text-xs text-indigo-600">{{ item.code }} · v{{ item.current_version }}</p>
                  <p class="text-sm text-slate-800">{{ item.name }}</p>
                  <div class="mt-1 flex flex-wrap gap-1">
                    <span v-for="tag in item.tags ?? []" :key="String(tag)" class="tag">{{ tag }}</span>
                  </div>
                </td>
                <td class="td">
                  <span class="rounded-full px-1.5 py-0.5 text-[10px]" :class="tierClass(item.case_tier)">
                    {{ tierLabel(item.case_tier) }}
                  </span>
                </td>
                <td class="td text-xs text-slate-500">
                  <span v-if="item.paired_dev_case_code" class="text-emerald-600">{{ item.paired_dev_case_code }}</span>
                  <span v-else>未拉取</span>
                </td>
              </tr>
            </tbody>
          </table>
          <EmptyState
            v-if="!upstreamLoading && upstreamCases.length === 0"
            title="没有匹配的 QA 用例"
            description="调整筛选条件后重试。"
          />
        </div>
        <div>
          <label class="label">已存在配对时的处理策略</label>
          <select v-model="pullConflict" class="input">
            <SelectButton />
            <option value="skip">跳过已配对用例（推荐）</option>
            <option value="overwrite">覆盖 Dev 本地内容并生成新版本</option>
            <option value="new_lineage">作为全新血缘副本另存</option>
          </select>
        </div>
      </div>
      <template #footer>
        <button class="btn-ghost" @click="pullOpen = false">取消</button>
        <button class="btn-primary" :disabled="pulling || !selectedUpstreamIds.length" @click="submitPull">
          {{ pulling ? '拉取中…' : `拉取 ${selectedUpstreamIds.length} 条到 Dev` }}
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
        <button class="btn-ghost" @click="diffOpen = false">关闭</button>
        <button class="btn-ghost" :disabled="diffSyncing || !diffData" @click="ignoreUpstreamVersion">
          保留本地调测稿
        </button>
        <button class="btn-primary" :disabled="diffSyncing || !diffData" @click="syncFromUpstream">
          {{ diffSyncing ? '同步中…' : '用 QA 最新快照覆盖本地' }}
        </button>
      </template>
    </BaseModal>

    <BaseModal
      v-model="promotionOpen"
      title="申请晋级到 QA"
      subtitle="提交时立即运行四道门禁：契约完整性 / 模板规则 / 执行实证 / 血缘查重"
      width="lg"
    >
      <div class="space-y-3">
        <div class="rounded-xl border border-indigo-200 bg-indigo-50 px-3 py-2 text-xs text-indigo-700">
          本次将提交 <span class="font-semibold">{{ promotionTargetIds.length }}</span> 条 Dev 用例；门禁失败会直接退回，不会产生测试通知。
        </div>
        <div>
          <label class="label">提交说明（可选）</label>
          <textarea v-model="promotionNote" class="input min-h-24" placeholder="说明本次晋级的业务背景、口径变更或联调结论" />
        </div>
      </div>
      <template #footer>
        <button class="btn-ghost" @click="promotionOpen = false">取消</button>
        <button class="btn-primary" :disabled="promotionSubmitting" @click="submitPromotion">
          {{ promotionSubmitting ? '门禁检查中…' : '提交晋级' }}
        </button>
      </template>
    </BaseModal>

    <BaseModal
      v-model="promotionResultOpen"
      title="四道门禁体检结果"
      subtitle="逐条查看通过 / 失败原因；通过的门禁单已进入 QA 评审队列"
      width="xl"
    >
      <div class="max-h-[520px] space-y-3 overflow-auto">
        <div
          v-for="item in promotionResults"
          :key="item.id"
          class="rounded-xl border p-3"
          :class="item.status === 'PENDING_REVIEW' ? 'border-emerald-200 bg-emerald-50/40' : 'border-rose-200 bg-rose-50/40'"
        >
          <div class="flex flex-wrap items-center gap-2">
            <span class="font-mono text-xs text-indigo-600">晋级单 #{{ item.id }}</span>
            <span class="rounded-full px-2 py-0.5 text-[11px] font-medium" :class="item.status === 'PENDING_REVIEW' ? 'bg-emerald-100 text-emerald-700' : 'bg-rose-100 text-rose-700'">
              {{ item.status === 'PENDING_REVIEW' ? '已进入评审' : '门禁未通过' }}
            </span>
            <span class="text-[11px] text-slate-500">{{ item.action_type === 'UPDATE' ? '更新已有 QA 用例' : '新建 QA 用例' }}</span>
            <button
              v-if="item.status === 'PENDING_REVIEW' && canApprovePromotion"
              class="btn-ghost btn-xs ml-auto"
              @click="router.push({ name: 'promotions' })"
            >
              去评审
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
            </div>
          </div>
        </div>
      </div>
      <template #footer>
        <button class="btn-primary" @click="promotionResultOpen = false">知道了</button>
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
</template>
