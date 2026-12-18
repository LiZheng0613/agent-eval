<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { api } from '../api'
import BaseModal from '../components/BaseModal.vue'
import EmptyState from '../components/EmptyState.vue'
import JsonViewer from '../components/JsonViewer.vue'
import PageHeader from '../components/PageHeader.vue'
import ScopeBadge from '../components/ScopeBadge.vue'
import ScopeSelect from '../components/ScopeSelect.vue'
import StatusPill from '../components/StatusPill.vue'
import TemplateVariableTips from '../components/TemplateVariableTips.vue'
import PromptAssetCenter from './components/PromptAssetCenter.vue'
import {
  buildPromptTemplateGroups,
  insertTemplateSnippet,
} from '../utils/templateVariables'
import type {
  AssetScope,
  ModelConfig,
  ModelRole,
  PromptDomainCandidate,
  PromptListItem,
  PromptTemplate,
  PromptUsage,
  SandboxResponse,
  TemplateType,
} from '../types'
import { useConfirm } from '../composables/useConfirm'
import { errorMessage } from '../utils/errors'
import { onboardingApi } from '../api/onboarding'
import { parseJsonObject, templateTypeLabel } from '../utils/format'
import { useToastStore } from '../stores/toast'
import { useAuthStore } from '../stores/auth'
import { useWorkspaceStore } from '../stores/workspace'
import SelectButton from '../components/SelectButton.vue'
import { usePermissions } from '../composables/usePermissions'
import { isAbortError, useLatestRequest } from '../composables/useLatestRequest'

const toast = useToastStore()
const createContentRef = ref<HTMLTextAreaElement | null>(null)
const versionContentRef = ref<HTMLTextAreaElement | null>(null)
const sandboxContentRef = ref<HTMLTextAreaElement | null>(null)

function insertIntoPrompt(
  target: 'create' | 'version' | 'sandbox',
  snippet: string,
): void {
  const el =
    target === 'create'
      ? createContentRef.value
      : target === 'version'
        ? versionContentRef.value
        : sandboxContentRef.value
  const current =
    target === 'create'
      ? createForm.content
      : target === 'version'
        ? versionForm.content
        : sandboxForm.contentOverride
  const { value, cursor } = insertTemplateSnippet(el, current, snippet)
  if (target === 'create') createForm.content = value
  else if (target === 'version') versionForm.content = value
  else sandboxForm.contentOverride = value
  requestAnimationFrame(() => {
    if (!el) return
    el.focus()
    el.setSelectionRange(cursor, cursor)
  })
}
const auth = useAuthStore()
const { canInProject, canDomain } = usePermissions()
const workspace = useWorkspaceStore()
const confirm = useConfirm()

const templates = ref<PromptListItem[]>([])
const models = ref<ModelConfig[]>([])
const selectedId = ref<number | null>(null)
const detail = ref<PromptTemplate | null>(null)
const loadingList = ref(false)
const loadingDetail = ref(false)
const keyword = ref('')
const typeFilter = ref('')
// R2-A50：真实分页与后端 total，避免模板超过 200 条后新模板不可见/选中丢失。
const TEMPLATE_PAGE_SIZE = 50
const page = ref(1)
const templateTotal = ref(0)
const totalPages = computed(() => Math.max(1, Math.ceil(templateTotal.value / TEMPLATE_PAGE_SIZE)))

const createOpen = ref(false)
const creating = ref(false)
const createForm = reactive({
  code: '',
  name: '',
  template_type: 'USER_SIMULATOR' as TemplateType,
  description: '',
  content: '',
  changelog: '初始版本',
  scope: 'STAGE' as AssetScope,
})

const versionOpen = ref(false)
const publishing = ref(false)
const versionForm = reactive({ content: '', changelog: '' })

const usageOpen = ref(false)
const usageLoading = ref(false)
const usage = ref<PromptUsage | null>(null)

const metaOpen = ref(false)
const savingMeta = ref(false)
const metaForm = reactive({ name: '', description: '', is_active: true })

const forkOpen = ref(false)
const forking = ref(false)
const forkTarget = ref<PromptTemplate | PromptListItem | null>(null)
const forkForm = reactive({ code: '', name: '', version: '' })

const candidateOpen = ref(false)
const candidatesLoading = ref(false)
const candidates = ref<PromptDomainCandidate[]>([])
const candidateKeyword = ref('')
const candidatePendingIds = ref<Record<number, boolean>>({})
const adoptingId = ref<number | null>(null)

// 与 PromptAssetCenter 的按钮可见性保持一致：基于域级管理能力或平台管理员判定。
const canManageDomain = computed(
  () =>
    auth.isAdmin ||
    Boolean(workspace.currentProject?.can_manage_domain) ||
    canDomain('domain:asset_write'),
)
// R2-05：待共享候选采纳入口同时需要域管理能力与当前项目 prompt:write（后端发布接口要求）。
const canAdoptDomainCandidate = computed(
  () => canManageDomain.value && canInProject('prompt:write'),
)

const sandboxOpen = ref(false)
const runningSandbox = ref(false)
const sandboxResult = ref<SandboxResponse | null>(null)

type SandboxMode = 'SIMULATOR' | 'JUDGE' | 'CASE_AUTHOR' | 'SELF_CHECK'

// 沙盒试跑模式与模型角色一一对应，切换模式时只展示同角色模型。
// SELF_CHECK 不调用平台模型（仅渲染预览），沿用裁判角色做占位。
const SANDBOX_MODE_ROLE: Record<SandboxMode, ModelRole> = {
  SIMULATOR: 'SIMULATOR',
  JUDGE: 'JUDGE',
  CASE_AUTHOR: 'CASE_AUTHOR',
  SELF_CHECK: 'JUDGE',
}

const sandboxForm = reactive({
  mode: 'SIMULATOR' as SandboxMode,
  execution_id: null as number | null,
  model_id: null as number | null,
  variablesText: '',
  contentOverride: '',
  temperature: null as number | null,
})

const filteredTemplates = computed(() => templates.value)

// 沙盒模型与执行链路同一套注册数据：按当前模式过滤角色，避免选到跨角色模型；
// 按 id 升序排列，使缺省项与后端「id 最小的启用模型」规则一致。
const sandboxModels = computed(() =>
  models.value
    .filter(
      (item) => item.is_active && item.role === SANDBOX_MODE_ROLE[sandboxForm.mode],
    )
    .slice()
    .sort((a, b) => a.id - b.id),
)

function pickSandboxModel(): void {
  sandboxForm.model_id = sandboxModels.value[0]?.id ?? null
}

// 切换「模拟器 / 裁判」模式时同步切换角色默认模型，避免残留跨角色 id。
watch(
  () => sandboxForm.mode,
  () => pickSandboxModel(),
)

function defaultVariables(mode: SandboxMode): string {
  if (mode === 'SIMULATOR') {
    return JSON.stringify(
      {
        persona_description: '某科技公司财务，关注账单金额与明细',
        user_goal: '拿到订单 A2024001 的含税金额与明细笔数',
        hidden_context: '- order_no: A2024001\n- period: 2026-10',
        current_turn: 1,
        max_turns: 5,
        chat_history: '（暂无对话）',
      },
      null,
      2,
    )
  }
  if (mode === 'CASE_AUTHOR') {
    return JSON.stringify(
      {
        user_request: '帮我生成一条本月账单金额核对的测试用例',
        mode: 'CREATE',
        count: '1',
        calibers: '（暂无业务口径资产）',
        similar_cases: '（暂无相似历史用例）',
      },
      null,
      2,
    )
  }
  if (mode === 'SELF_CHECK') {
    return JSON.stringify(
      {
        case_name: '（未选择历史执行）',
        case_type: 'SINGLE',
        judge_total_score: 0,
        pass_threshold: 60,
        termination_status: 'COMPLETED',
        actual_turns: 0,
        max_turns: 1,
        judge_error_tags: '（无）',
        judge_reasons: '（未产出裁判理由，可绑定一条历史失败执行回放真实理由）',
        rule_failures: '（本用例未执行规则硬校验）',
        expected_answer: '（未提供）',
        first_query: '（未选择历史执行）',
        chat_history: '（暂无对话）',
        final_answer: '（无回复）',
      },
      null,
      2,
    )
  }
  return JSON.stringify(
    {
      case_type: 'SINGLE',
      chat_history: '（暂无对话）',
      raw_db_data: '（无）',
      expected_answer: '（未提供）',
      actual_turns: 0,
      max_turns: 1,
      termination_status: 'COMPLETED',
    },
    null,
    2,
  )
}

async function loadModels(): Promise<void> {
  try {
    const page = await api.models.list({ page_size: 200 })
    models.value = page.items
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

const templatesLatest = useLatestRequest()

async function loadTemplates(): Promise<boolean> {
  const run = templatesLatest.begin()
  loadingList.value = true
  try {
    const pageData = await api.prompts.list(
      {
        page: page.value,
        page_size: TEMPLATE_PAGE_SIZE,
        template_type: (typeFilter.value || undefined) as
          | 'USER_SIMULATOR'
          | 'LLM_JUDGE'
          | 'CASE_AUTHOR'
          | 'SELF_CHECK'
          | undefined,
        keyword: keyword.value.trim() || undefined,
      },
      run.signal,
    )
    if (!run.isLatest()) return false
    templates.value = pageData.items
    templateTotal.value = pageData.total
    if (page.value > totalPages.value) {
      page.value = totalPages.value
      return await loadTemplates()
    }
    if (selectedId.value === null) {
      const first = pageData.items[0]
      selectedId.value = first?.id ?? null
      if (first) await loadDetail(first.id)
      else detail.value = null
      return true
    }
    // R2-A50：当前选中模板不在当前页时保留已打开详情，绝不静默跳回首项。
    if (detail.value?.id !== selectedId.value && selectedId.value !== null) {
      await loadDetail(selectedId.value)
    }
    return true
  } catch (exc) {
    if (!run.isLatest() || isAbortError(exc)) return false
    toast.error(errorMessage(exc))
    return false
  } finally {
    if (run.isLatest()) loadingList.value = false
  }
}

async function changeTemplatePage(next: number): Promise<void> {
  const target = Math.min(Math.max(1, next), totalPages.value)
  if (target === page.value) return
  page.value = target
  await loadTemplates()
}

let keywordSearchTimer: ReturnType<typeof setTimeout> | null = null
let suppressNextKeywordWatch = false

function clearKeywordSearchTimer(): void {
  if (keywordSearchTimer) {
    clearTimeout(keywordSearchTimer)
    keywordSearchTimer = null
  }
}

function resetFiltersForReload(): void {
  clearKeywordSearchTimer()
  if (keyword.value !== '') {
    suppressNextKeywordWatch = true
    keyword.value = ''
  }
  typeFilter.value = ''
  page.value = 1
}

function runKeywordSearchNow(): void {
  clearKeywordSearchTimer()
  page.value = 1
  void loadTemplates()
}

function scheduleKeywordSearch(): void {
  if (suppressNextKeywordWatch) {
    suppressNextKeywordWatch = false
    return
  }
  clearKeywordSearchTimer()
  keywordSearchTimer = setTimeout(() => {
    keywordSearchTimer = null
    page.value = 1
    void loadTemplates()
  }, 300)
}

watch(keyword, scheduleKeywordSearch)
onBeforeUnmount(clearKeywordSearchTimer)

async function refreshTemplates(): Promise<void> {
  page.value = Math.min(Math.max(1, page.value), totalPages.value)
  if (await loadTemplates()) toast.success('刷新成功')
}

const detailLatest = useLatestRequest()

async function loadDetail(templateId: number): Promise<void> {
  const run = detailLatest.begin()
  loadingDetail.value = true
  try {
    const fetched = await api.prompts.get(templateId)
    if (!run.isLatest()) return
    detail.value = fetched
  } catch (exc) {
    if (!run.isLatest() || isAbortError(exc)) return
    toast.error(errorMessage(exc))
    detail.value = null
  } finally {
    if (run.isLatest()) loadingDetail.value = false
  }
}

async function selectTemplate(templateId: number): Promise<void> {
  selectedId.value = templateId
  await loadDetail(templateId)
}

function openCreate(): void {
  createForm.code = ''
  createForm.name = ''
  createForm.template_type = 'USER_SIMULATOR'
  createForm.description = ''
  createForm.content = ''
  createForm.changelog = '初始版本'
  createForm.scope = 'STAGE'
  createOpen.value = true
}

function openFork(template: PromptTemplate | PromptListItem): void {
  forkTarget.value = template
  forkForm.code = ''
  forkForm.name = ''
  forkForm.version = ''
  forkOpen.value = true
}

async function submitFork(): Promise<void> {
  const target = forkTarget.value
  if (!target) return
  forking.value = true
  try {
    const created = await api.prompts.fork(target.id, {
      code: forkForm.code.trim() || undefined,
      name: forkForm.name.trim() || undefined,
      version: forkForm.version.trim() ? Number(forkForm.version) : undefined,
    })
    toast.success('已复制到本团队独立使用')
    forkOpen.value = false
    resetFiltersForReload()
    detail.value = created
    selectedId.value = created.id
    await loadTemplates()
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    forking.value = false
  }
}

async function publishToDomain(): Promise<void> {
  if (!detail.value) return
  const parentHint = detail.value.forked_from_id
    ? `该模板派生自父模板 #${detail.value.forked_from_id}，确认后回写该父模板目标标识；内容无变化时自动幂等跳过。`
    : '若项目已存在同编码共享模板，将新增一个递增版本；项目内 DEV/QA 团队均可见。'
  const ok = await confirm({
    title: '共享到项目',
    message: `确认将 ${detail.value.name} 共享到当前项目（DEV/QA 团队共用）？`,
    detail: parentHint,
    confirmText: '确认共享',
  })
  if (!ok) return
  try {
    const sourceId = detail.value.id
    const parentId = detail.value.forked_from_id
    const updated = await api.prompts.publishToDomain(sourceId, {
      overwrite_existing: true,
    })
    toast.success(
      parentId
        ? `已按血缘回写父模板 #${updated.id}（${updated.code}）`
        : '已共享到项目',
    )
    // SR-23：保持当前选中 STAGE 模板并刷新，避免 DOMAIN 详情闪现后被回退覆盖。
    await loadTemplates()
    await loadDetail(sourceId)
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

// ARCH-001 §4.5 场景 1：共享源标准更新遮蔽 → 对比变更 / 同步更新 / 解除独立回归共用
const impact = ref<{ total: number; dev_cases: number; qa_cases: number; qa_golden_cases: number } | null>(null)
const impactOpen = ref(false)

async function loadImpact(): Promise<void> {
  if (!detail.value) return
  try {
    impact.value = await onboardingApi.assets.impact('prompts', detail.value.id)
    impactOpen.value = true
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

async function syncUpstream(): Promise<void> {
  if (!detail.value) return
  // R2-04：同步更新后端要求 prompt:write，入口与按钮门控保持一致。
  if (!canInProject('prompt:write')) {
    toast.error('没有同步更新 Prompt 的权限')
    return
  }
  try {
    const result = (await onboardingApi.assets.syncUpstream('prompts', detail.value.id)) as { changed_fields?: string[] }
    toast.success(`已同步共享源更新：${(result.changed_fields ?? []).length} 个字段变更`)
    await loadDetail(detail.value.id)
    await loadTemplates()
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

async function rollbackToVersion(targetVersion: number): Promise<void> {
  if (!detail.value) return
  if (!canInProject('prompt:rollback')) {
    toast.error('没有回滚 Prompt 版本的权限')
    return
  }
  const source = detail.value.versions.find((item) => item.version === targetVersion)
  const ok = await confirm({
    title: '回滚模板版本',
    message: `确认将 ${detail.value.code} 回滚到 v${targetVersion}？`,
    detail: '回滚会以该版本内容生成新的递增版本号并记录审计，历史版本仍完整保留。',
    confirmText: '确认回滚',
  })
  if (!ok) return
  try {
    const updated = await api.prompts.rollback(detail.value.id, {
      target_version: targetVersion,
      changelog: `回滚至 v${targetVersion}${source?.changelog ? `（${source.changelog}）` : ''}`,
    })
    detail.value = updated
    toast.success(`已回滚至 v${targetVersion}（当前 v${updated.current_version}）`)
    await loadTemplates()
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

async function promotePlatform(): Promise<void> {
  if (!detail.value) return
  if (!auth.isAdmin) {
    toast.error('仅系统管理员可以直接共享到平台')
    return
  }
  if (
    !(await confirm({
      title: '共享到平台',
      message: `确认将 Prompt「${detail.value.name}」共享到平台？`,
      detail: '平台共享模板对所有项目可见；请确认内容不含团队私有信息。',
      confirmText: '确认共享',
    }))
  ) {
    return
  }
  try {
    await onboardingApi.assets.promotePlatform('prompts', detail.value.id)
    toast.success('已共享到平台')
    await loadTemplates()
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

async function deprecate(): Promise<void> {
  if (!detail.value) return
  try {
    await onboardingApi.assets.deprecate('prompts', detail.value.id)
    toast.success('已下线停用（历史引用仍可解析）')
    await loadTemplates()
    await loadDetail(detail.value.id)
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

async function requestPublish(): Promise<void> {
  if (!detail.value) return
  try {
    await api.prompts.requestPublish(detail.value.id)
    toast.success('已提交项目共享申请，等待项目负责人审核')
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

async function loadDomainCandidates(): Promise<void> {
  candidatesLoading.value = true
  try {
    candidates.value = await api.prompts.domainCandidates({
      keyword: candidateKeyword.value.trim() || undefined,
    })
    if (candidates.value.length) {
      try {
        const pending = await api.approvals.pendingMap(
          'prompt_template',
          candidates.value.map((item) => item.id),
        )
        const next: Record<number, boolean> = {}
        for (const key of Object.keys(pending.items)) next[Number(key)] = true
        candidatePendingIds.value = next
      } catch {
        candidatePendingIds.value = {}
      }
    }
  } catch (exc) {
    candidates.value = []
    toast.error(errorMessage(exc))
  } finally {
    candidatesLoading.value = false
  }
}

async function openDomainCandidates(): Promise<void> {
  if (!canAdoptDomainCandidate.value) {
    toast.error('没有共享到项目的权限')
    return
  }
  candidateOpen.value = true
  candidateKeyword.value = ''
  void loadDomainCandidates()
}

async function adoptCandidate(candidate: PromptDomainCandidate): Promise<void> {
  if (!canInProject('prompt:write')) {
    toast.error('没有共享到项目的权限')
    return
  }
  const ok = await confirm({
    title: '共享到项目',
    message: `确认将 ${candidate.project_name || candidate.project_code || '对侧团队'} 的「${candidate.name}」共享到项目？`,
    detail: '将把该模板作为新的项目共享版本，项目内 DEV/QA 团队均可见。',
    confirmText: '共享到项目',
  })
  if (!ok) return
  adoptingId.value = candidate.id
  try {
    await api.prompts.publishToDomain(candidate.id, { overwrite_existing: true })
    toast.success('已共享到项目')
    candidateOpen.value = false
    await loadTemplates()
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    adoptingId.value = null
  }
}

async function submitCreate(): Promise<void> {
  if (!/^[A-Za-z0-9_-]+$/.test(createForm.code.trim())) {
    toast.error('模板编码只能包含字母、数字、下划线与短横线')
    return
  }
  if (!createForm.name.trim()) {
    toast.error('请填写模板名称')
    return
  }
  if (createForm.content.trim().length < 10) {
    toast.error('模板内容至少 10 个字符')
    return
  }
  creating.value = true
  try {
    const created = await api.prompts.create({
      code: createForm.code.trim(),
      name: createForm.name.trim(),
      template_type: createForm.template_type,
      description: createForm.description.trim() || null,
      content: createForm.content,
      changelog: createForm.changelog.trim() || null,
      scope: createForm.scope,
    })
    toast.success(`模板 ${created.code} 已创建`)
    createOpen.value = false
    resetFiltersForReload()
    detail.value = created
    selectedId.value = created.id
    await loadTemplates()
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    creating.value = false
  }
}

function openVersion(): void {
  if (!detail.value) return
  const current = detail.value.versions.find((item) => item.version === detail.value?.current_version)
  versionForm.content = current?.content ?? ''
  versionForm.changelog = ''
  versionOpen.value = true
}

async function submitVersion(): Promise<void> {
  if (!detail.value) return
  if (versionForm.content.trim().length < 10) {
    toast.error('模板内容至少 10 个字符')
    return
  }
  publishing.value = true
  try {
    const updated = await api.prompts.createVersion(
      detail.value.id,
      versionForm.content,
      versionForm.changelog.trim() || null,
    )
    detail.value = updated
    versionOpen.value = false
    await loadTemplates()
    toast.success(`已发布 v${updated.current_version}`)
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    publishing.value = false
  }
}

async function openUsage(): Promise<void> {
  if (!detail.value) return
  usageOpen.value = true
  usageLoading.value = true
  usage.value = null
  try {
    usage.value = await api.prompts.usage(detail.value.id)
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    usageLoading.value = false
  }
}

function openMeta(): void {
  if (!detail.value) return
  metaForm.name = detail.value.name
  metaForm.description = detail.value.description ?? ''
  metaForm.is_active = detail.value.is_active
  metaOpen.value = true
}

async function submitMeta(): Promise<void> {
  if (!detail.value) return
  savingMeta.value = true
  try {
    const updated = await api.prompts.update(detail.value.id, {
      name: metaForm.name.trim(),
      description: metaForm.description.trim() || null,
      is_active: metaForm.is_active,
    })
    detail.value = updated
    metaOpen.value = false
    await loadTemplates()
    toast.success('模板信息已更新')
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    savingMeta.value = false
  }
}

async function removeTemplate(): Promise<void> {
  if (!detail.value) return
  const ok = await confirm({
    title: '删除模板',
    message: `确定删除模板 ${detail.value.code} 吗？`,
    detail: '内置模板或被引用模板无法删除。',
    confirmText: '删除',
    icon: 'trash',
  })
  if (!ok) return
  try {
    const result = await api.prompts.remove(detail.value.id)
    toast.success(result.message)
    selectedId.value = null
    detail.value = null
    await loadTemplates()
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

function sandboxModeOfTemplate(type?: string | null): SandboxMode {
  if (type === 'USER_SIMULATOR') return 'SIMULATOR'
  if (type === 'CASE_AUTHOR') return 'CASE_AUTHOR'
  if (type === 'SELF_CHECK') return 'SELF_CHECK'
  return 'JUDGE'
}

function openSandbox(version?: number): void {
  if (!detail.value) return
  const target =
    detail.value.versions.find((item) => item.version === version) ??
    detail.value.versions.find((item) => item.version === detail.value?.current_version) ??
    detail.value.versions[0]
  sandboxForm.mode = sandboxModeOfTemplate(detail.value.template_type)
  sandboxForm.execution_id = null
  pickSandboxModel()
  sandboxForm.contentOverride = target?.content ?? ''
  sandboxForm.variablesText = defaultVariables(sandboxForm.mode)
  sandboxForm.temperature = null
  sandboxResult.value = null
  sandboxOpen.value = true
}

async function runSandbox(): Promise<void> {
  if (!detail.value) return
  let variables: Record<string, unknown> = {}
  const trimmedVars = sandboxForm.variablesText.trim()
  const isUneditedPlaceholder =
    Boolean(sandboxForm.execution_id) && trimmedVars === defaultVariables(sandboxForm.mode).trim()
  // 当用户填写了 execution_id 且未修改默认占位变量时，不传占位 JSON，避免覆盖真实历史执行上下文
  if (trimmedVars && !isUneditedPlaceholder) {
    try {
      variables = parseJsonObject(sandboxForm.variablesText)
    } catch (exc) {
      toast.error(`变量 JSON 格式不正确：${errorMessage(exc, '')}`)
      return
    }
  }
  runningSandbox.value = true
  try {
    sandboxResult.value = await api.prompts.sandbox(detail.value.id, {
      mode: sandboxForm.mode,
      execution_id: sandboxForm.execution_id,
      model_id: sandboxForm.model_id,
      variables: Object.keys(variables).length > 0 ? variables : undefined,
      content_override: sandboxForm.contentOverride.trim() || null,
      temperature: sandboxForm.temperature,
    })
    toast.success('沙盒执行完成')
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    runningSandbox.value = false
  }
}

onMounted(() => {
  if (canInProject('model:read')) void loadModels()
  void loadTemplates()
})
</script>

<template>
  <div class="space-y-4">
    <PageHeader
      eyebrow="Assets · 提示词"
      title="Prompt 资产"
      description="用户模拟器、LLM 裁判、AI 用例编写与失败追问自检模板的版本管理、引用影响分析与沙盒试跑。"
    >
      <template #actions>
        <button v-if="canAdoptDomainCandidate" class="btn-ghost" @click="openDomainCandidates">
          待共享候选
        </button>
        <button v-if="canInProject('prompt:write')" class="btn-primary" @click="openCreate">
          <svg class="h-4 w-4" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
            <path stroke-linecap="round" d="M12 5v14M5 12h14" />
          </svg>
          新建模板
        </button>
      </template>
    </PageHeader>

    <div class="grid gap-5 lg:grid-cols-[clamp(260px,26vw,340px)_minmax(0,1fr)]">
      <section class="card flex max-h-[720px] flex-col overflow-hidden">
        <div class="space-y-2 border-b border-slate-200 p-3">
          <input v-model="keyword" class="input !py-1.5 text-xs" placeholder="搜索编码 / 名称（分号分隔多词）" @keyup.enter="runKeywordSearchNow" />
          <div class="flex gap-2">
            <select v-model="typeFilter" class="input !py-1.5 text-xs" @change="page = 1; loadTemplates()">
              <SelectButton />
              <option value="">全部类型</option>
              <option value="USER_SIMULATOR">用户模拟器</option>
              <option value="LLM_JUDGE">LLM 裁判</option>
              <option value="CASE_AUTHOR">AI 用例编写</option>
              <option value="SELF_CHECK">失败追问自检</option>
            </select>
            <button class="btn-ghost btn-xs shrink-0" @click="refreshTemplates">刷新</button>
          </div>
          <p class="text-[11px] text-slate-500">
            共 {{ templateTotal }} 条 · 第 {{ page }} / {{ totalPages }} 页 · 当前展示 {{ templates.length }} 条
          </p>
        </div>
        <div class="flex-1 overflow-y-auto">
          <button
            v-for="item in filteredTemplates"
            :key="item.id"
            class="w-full border-b border-slate-200 px-4 py-3 text-left transition hover:bg-slate-100/70"
            :class="item.id === selectedId ? 'bg-indigo-50' : ''"
            @click="selectTemplate(item.id)"
          >
            <div class="flex items-center justify-between gap-2">
              <span class="truncate text-sm font-medium text-slate-800">{{ item.name }}</span>
              <div class="flex shrink-0 items-center gap-1">
                <StatusPill :status="item.is_active ? 'ACTIVE' : 'DISABLED'" size="sm" />
                <span
                  v-if="item.deprecated_at"
                  class="rounded-full bg-rose-50 px-1.5 py-0.5 text-[10px] font-medium text-rose-700"
                >
                  已下线
                </span>
              </div>
            </div>
            <p class="mt-1 font-mono text-[10px] text-slate-600">{{ item.code }}</p>
<span
                  v-if="item.scope_type === 'STAGE' && item.upstream_updated"
                  class="mt-1 inline-block rounded-full bg-amber-50 px-2 py-0.5 text-[9.5px] font-semibold text-amber-700"
                  :title="`共享源已更新至 v${item.upstream_version}，本地基线 v${item.forked_from_version ?? 1}`"
                >共享源已更新</span>
            <div class="mt-1 flex flex-wrap items-center gap-1">
              <ScopeBadge :scope="item.scope_type" />
              <span
                v-if="item.forked_from_id"
                class="rounded-full bg-amber-50 px-1.5 py-0.5 text-[9.5px] font-medium text-amber-700"
              >
                派生自 #{{ item.forked_from_id }}
              </span>
            </div>
            <div class="mt-1.5 flex flex-wrap items-center gap-2 text-[10px] text-slate-600">
              <span class="tag">{{ templateTypeLabel(item.template_type) }}</span>
              <span>v{{ item.current_version }}</span>
              <span>引用 {{ item.ref_count }}</span>
              <span v-if="item.is_builtin" class="text-indigo-600">内置</span>
            </div>
          </button>
          <EmptyState
            v-if="filteredTemplates.length === 0 && !loadingList"
            compact
            title="没有匹配的模板"
            description="调整筛选条件或新建模板。"
          />
        </div>
        <div
          v-if="templateTotal > 0"
          class="flex items-center justify-between gap-2 border-t border-slate-200 px-3 py-2 text-[11px] text-slate-500"
        >
          <button
            class="btn-ghost btn-xs"
            :disabled="page <= 1 || loadingList"
            @click="changeTemplatePage(page - 1)"
          >
            上一页
          </button>
          <span>第 {{ page }} / {{ totalPages }} 页</span>
          <button
            class="btn-ghost btn-xs"
            :disabled="page >= totalPages || loadingList"
            @click="changeTemplatePage(page + 1)"
          >
            下一页
          </button>
        </div>
      </section>

      <PromptAssetCenter
        :template="detail"
        :loading="loadingDetail"
        @create-version="openVersion"
        @view-usage="openUsage"
        @sandbox="openSandbox"
        @fork="detail && openFork(detail)"
        @publish-domain="publishToDomain"
@request-publish="requestPublish"
            @impact="loadImpact"
            @sync-upstream="syncUpstream"
            @promote-platform="promotePlatform"
            @deprecate="deprecate"
        @rollback="rollbackToVersion"
        @edit-meta="openMeta"
        @delete="removeTemplate"
      />
    </div>

    <BaseModal v-model="createOpen" title="新建 Prompt 模板" width="lg">
      <div class="space-y-3">
        <div class="grid gap-3 sm:grid-cols-2">
          <div>
            <label class="label">模板编码</label>
            <input v-model="createForm.code" class="input font-mono" placeholder="SIM_MY_SCENARIO" />
          </div>
          <div>
            <label class="label">模板名称</label>
            <input v-model="createForm.name" class="input" placeholder="我的模拟器模板" />
          </div>
        </div>
        <div>
          <label class="label">模板类型</label>
          <select v-model="createForm.template_type" class="input">
            <SelectButton />
            <option value="USER_SIMULATOR">用户模拟器（动态多轮）</option>
            <option value="LLM_JUDGE">LLM 裁判（评分）</option>
            <option value="CASE_AUTHOR">AI 用例编写（草稿生成）</option>
            <option value="SELF_CHECK">失败追问自检（同会话追问）</option>
          </select>
        </div>
        <div>
          <label class="label">描述</label>
          <input v-model="createForm.description" class="input" placeholder="用途与适用场景" />
        </div>
        <div>
          <div class="mb-1 flex flex-wrap items-center justify-between gap-2">
            <label class="label !mb-0">模板内容</label>
            <TemplateVariableTips
              :groups="buildPromptTemplateGroups(createForm.template_type)"
              :title="`可用变量 · ${templateTypeLabel(createForm.template_type)}`"
              subtitle="点击变量或函数直接插入到光标位置"
              insertable
              @insert="insertIntoPrompt('create', $event)"
            />
          </div>
          <textarea
            ref="createContentRef"
            v-model="createForm.content"
            class="input font-mono text-xs"
            rows="10"
            placeholder="支持 {{variable}} 占位符与 Jinja2 函数/过滤器"
          />
        </div>
        <div>
          <label class="label">变更说明</label>
          <input v-model="createForm.changelog" class="input" placeholder="初始版本" />
        </div>
        <label class="label">资产作用域</label>
        <ScopeSelect v-model="createForm.scope" />
      </div>
      <template #footer>
        <button class="btn-ghost" @click="createOpen = false">取消</button>
        <button class="btn-primary" :disabled="creating" @click="submitCreate">
          {{ creating ? '创建中…' : '创建模板' }}
        </button>
      </template>
    </BaseModal>

    <BaseModal v-model="forkOpen" title="复制到本团队独立使用" width="md">
      <div class="space-y-3">
        <p class="text-xs leading-relaxed text-slate-500">
          默认保留同编码 code，将在当前团队优先覆盖项目或平台共享模板；
          其他团队完全不受影响。留空则沿用源模板编码/名称。
        </p>
        <div>
          <label class="label">新编码（可选）</label>
          <input v-model="forkForm.code" class="input font-mono" :placeholder="forkTarget?.code" />
        </div>
        <div>
          <label class="label">新名称（可选）</label>
          <input v-model="forkForm.name" class="input" :placeholder="forkTarget?.name" />
        </div>
        <div>
          <label class="label">源版本（可选，默认当前版本）</label>
          <input v-model="forkForm.version" class="input" type="number" min="1" :placeholder="String(forkTarget?.current_version ?? 1)" />
        </div>
      </div>
      <template #footer>
        <button class="btn-ghost" @click="forkOpen = false">取消</button>
        <button class="btn-primary" :disabled="forking" @click="submitFork">
          {{ forking ? '复制中…' : '确认复制' }}
        </button>
      </template>
    </BaseModal>

    <!-- ARCH-001 §4.5 场景 2：跨阶段影响面预检（发布 / 停用共享模板前展示 DEV / QA 活跃用例与黄金集数量） -->
    <BaseModal v-model="impactOpen" title="跨阶段影响面预检" width="md">
      <div v-if="impact" class="space-y-3 text-xs text-slate-600">
        <p>
          当前模板 <span class="font-mono text-ink">{{ detail?.code }}</span>
          <template v-if="impact.total"> 被 <strong class="text-ink">{{ impact.total }}</strong> 条活跃用例引用：</template>
          <template v-else> 暂无活跃用例引用，可安全共享或下线停用。</template>
        </p>
        <div class="grid grid-cols-3 gap-2">
          <div class="rounded-lg border border-line-soft bg-canvas p-2 text-center">
            <p class="text-[10px] text-slate-500">DEV 用例</p>
            <p class="text-base font-semibold text-sky-700">{{ impact.dev_cases }}</p>
          </div>
          <div class="rounded-lg border border-line-soft bg-canvas p-2 text-center">
            <p class="text-[10px] text-slate-500">QA 用例</p>
            <p class="text-base font-semibold text-violet-700">{{ impact.qa_cases }}</p>
          </div>
          <div class="rounded-lg border border-line-soft bg-canvas p-2 text-center">
            <p class="text-[10px] text-slate-500">其中 QA_GOLDEN</p>
            <p class="text-base font-semibold text-amber-700">{{ impact.qa_golden_cases }}</p>
          </div>
        </div>
        <p v-if="impact.qa_golden_cases" class="rounded-lg border border-amber-200 bg-amber-50 px-2 py-1.5 text-[11px] text-amber-800">
          共享模板升级会冲击正在回归的黄金集：发布前请确认版本递增且不覆写历史，必要时先通知测试负责人。
        </p>
      </div>
      <template #footer>
        <button class="btn-ghost" @click="impactOpen = false">关闭</button>
      </template>
    </BaseModal>

    <BaseModal
      v-model="candidateOpen"
      title="待共享候选模板"
      subtitle="同项目 DEV 团队的调优模板；确认后将共享到项目层（DEV/QA 共用）"
      width="xl"
    >
      <div class="space-y-3">
        <div class="flex gap-2">
          <input
            v-model="candidateKeyword"
            class="input !py-1.5 text-xs"
            placeholder="搜索编码 / 名称"
            @keyup.enter="loadDomainCandidates"
          />
          <button class="btn-ghost btn-xs shrink-0" :disabled="candidatesLoading" @click="loadDomainCandidates">
            查询
          </button>
        </div>
        <div v-if="candidatesLoading" class="py-10 text-center text-sm text-slate-500">正在读取同域调优稿…</div>
        <div v-else-if="candidates.length === 0" class="py-10 text-center text-sm text-slate-500">
          暂无同域其他阶段可采纳的私有模板。
        </div>
        <div v-else class="max-h-[480px] overflow-auto rounded-xl border border-line">
          <table class="table-shell">
            <thead>
              <tr>
                <th class="th w-[46%]">模板</th>
                <th class="th w-[18%]">来源阶段</th>
                <th class="th w-[10%]">版本</th>
                <th class="th w-[26%]">操作</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="item in candidates" :key="item.id">
                <td class="td">
                  <p class="font-mono text-xs text-indigo-600">{{ item.code }}</p>
                  <p class="text-sm text-slate-800">{{ item.name }}</p>
                  <p v-if="item.description" class="mt-0.5 text-[11px] text-slate-500">{{ item.description }}</p>
                </td>
                <td class="td text-xs text-slate-600">
                  <span class="tag">{{ item.project_stage || '—' }}</span>
                  <p class="mt-1 font-mono text-[10px] text-slate-500">{{ item.project_code || '—' }}</p>
                </td>
                <td class="td text-xs text-slate-600">v{{ item.current_version }}</td>
                <td class="td">
                  <span v-if="candidatePendingIds[item.id]" class="mr-1 rounded-full bg-sky-50 px-1.5 py-0.5 text-[10px] font-semibold text-sky-700">
                    审批中
                  </span>
                  <button
                    v-if="canInProject('prompt:write')"
                    class="btn-primary btn-xs"
                    :disabled="adoptingId === item.id || candidatePendingIds[item.id]"
                    @click="adoptCandidate(item)"
                  >
                    {{ adoptingId === item.id ? '共享中…' : candidatePendingIds[item.id] ? '审批中' : '共享到项目' }}
                  </button>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
      <template #footer>
        <button class="btn-ghost" @click="candidateOpen = false">关闭</button>
      </template>
    </BaseModal>

    <BaseModal
      v-model="versionOpen"
      :title="detail ? `发布新版本 · ${detail.code}` : '发布新版本'"
      subtitle="保存后版本号自增，引用 LATEST 的用例会自动使用新版本"
      width="lg"
    >
      <div class="space-y-3">
        <div>
          <div class="mb-1 flex flex-wrap items-center justify-between gap-2">
            <label class="label !mb-0">模板内容</label>
            <TemplateVariableTips
              :groups="buildPromptTemplateGroups(detail?.template_type)"
              :title="`可用变量 · ${detail ? templateTypeLabel(detail.template_type) : '模板'}`"
              subtitle="点击变量或函数直接插入到光标位置"
              insertable
              @insert="insertIntoPrompt('version', $event)"
            />
          </div>
          <textarea
            ref="versionContentRef"
            v-model="versionForm.content"
            class="input font-mono text-xs"
            rows="14"
          />
        </div>
        <div>
          <label class="label">变更说明</label>
          <input v-model="versionForm.changelog" class="input" placeholder="例如：强化金额零容忍约束" />
        </div>
      </div>
      <template #footer>
        <button class="btn-ghost" @click="versionOpen = false">取消</button>
        <button class="btn-primary" :disabled="publishing" @click="submitVersion">
          {{ publishing ? '发布中…' : '发布新版本' }}
        </button>
      </template>
    </BaseModal>

    <BaseModal
      v-model="usageOpen"
      title="引用影响分析"
      :subtitle="detail ? detail.code : ''"
      width="lg"
    >
      <div v-if="usageLoading" class="py-8 text-center text-sm text-slate-500">加载引用用例…</div>
      <div v-else-if="usage" class="space-y-4">
        <div class="grid grid-cols-2 gap-3">
          <div class="rounded-xl border border-slate-200 bg-slate-50/80 px-3 py-2">
            <p class="text-[10px] uppercase tracking-wider text-slate-500">引用数量</p>
            <p class="text-lg font-semibold text-slate-900">{{ usage.ref_count }}</p>
          </div>
          <div class="rounded-xl border border-slate-200 bg-slate-50/80 px-3 py-2">
            <p class="text-[10px] uppercase tracking-wider text-slate-500">可删除</p>
            <p class="text-lg font-semibold" :class="usage.can_delete ? 'text-emerald-700' : 'text-rose-700'">
              {{ usage.can_delete ? '是' : '否' }}
            </p>
          </div>
        </div>
        <div v-if="usage.delete_blockers.length" class="rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-700">
          <p v-for="blocker in usage.delete_blockers" :key="blocker">{{ blocker }}</p>
        </div>
        <div class="overflow-x-auto rounded-xl border border-slate-200">
          <table class="table-shell">
            <thead>
              <tr>
                <th class="th w-[56%]">用例</th>
                <th class="th w-[22%]">引用方式</th>
                <th class="th w-[22%]">锁定版本</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(item, idx) in usage.cases" :key="`${item.id}-${item.strategy}-${idx}`">
                <td class="td">
                  <p class="font-mono text-xs text-slate-700">{{ item.code }}</p>
                  <p class="text-[11px] text-slate-500">{{ item.name }}</p>
                </td>
                <td class="td">
                  <span class="tag">{{ item.strategy === 'PINNED' ? '锁定版本' : '跟随最新' }}</span>
                </td>
                <td class="td text-xs text-slate-600">{{ item.pinned_version ? `v${item.pinned_version}` : '—' }}</td>
              </tr>
            </tbody>
          </table>
          <EmptyState v-if="usage.cases.length === 0" compact title="暂无引用" description="该模板还没有被任何用例使用。" />
        </div>
      </div>
    </BaseModal>

    <BaseModal v-model="metaOpen" title="编辑模板信息" width="md">
      <div class="space-y-3">
        <div>
          <label class="label">名称</label>
          <input v-model="metaForm.name" class="input" />
        </div>
        <div>
          <label class="label">描述</label>
          <textarea v-model="metaForm.description" class="input" rows="2" />
        </div>
        <label class="flex items-center gap-2 text-sm text-slate-700">
          <input v-model="metaForm.is_active" type="checkbox" class="h-4 w-4 rounded-sm border-slate-300 bg-white" />
          启用该模板
        </label>
      </div>
      <template #footer>
        <button class="btn-ghost" @click="metaOpen = false">取消</button>
        <button class="btn-primary" :disabled="savingMeta" @click="submitMeta">
          {{ savingMeta ? '保存中…' : '保存' }}
        </button>
      </template>
    </BaseModal>

    <BaseModal
      v-model="sandboxOpen"
      :title="detail ? `沙盒试用 · ${detail.code}` : '沙盒试用'"
      subtitle="渲染模板变量并按角色试跑；自检模板仅做渲染预览，不调用模型"
      width="xl"
    >
      <div class="grid gap-4 lg:grid-cols-2">
        <div class="space-y-3">
          <div class="grid gap-3 sm:grid-cols-2">
            <div>
              <label class="label">执行角色（由模板类型决定）</label>
              <select v-model="sandboxForm.mode" class="input bg-slate-50" disabled>
                <SelectButton />
                <option value="SIMULATOR">用户模拟器</option>
                <option value="JUDGE">LLM 裁判</option>
                <option value="CASE_AUTHOR">AI 用例编写</option>
                <option value="SELF_CHECK">失败追问自检</option>
              </select>
            </div>
            <div v-if="sandboxForm.mode !== 'SELF_CHECK'">
              <label class="label">使用模型</label>
              <select v-model="sandboxForm.model_id" class="input">
                <SelectButton />
                <option :value="null">按角色默认</option>
                <option v-for="item in sandboxModels" :key="item.id" :value="item.id">
                  {{ item.name }}（{{ item.model_name }}）
                </option>
              </select>
            </div>
          </div>
          <div class="grid gap-3 sm:grid-cols-2">
            <div v-if="sandboxForm.mode !== 'CASE_AUTHOR'">
              <label class="label">历史执行 ID（可选）</label>
              <input v-model.number="sandboxForm.execution_id" class="input" type="number" min="1" placeholder="从历史执行继承变量" />
            </div>
            <div>
              <label class="label">温度覆盖（可选）</label>
              <input v-model.number="sandboxForm.temperature" class="input" type="number" min="0" max="2" step="0.1" placeholder="默认" />
            </div>
          </div>
          <div>
            <label class="label">变量 JSON</label>
            <textarea v-model="sandboxForm.variablesText" class="input font-mono text-xs" rows="9" />
            <p class="hint">
              {{
                sandboxForm.mode === 'CASE_AUTHOR'
                  ? '留空则使用平台默认变量：用户需求、编写模式、业务口径与相似历史用例。'
                  : sandboxForm.mode === 'SELF_CHECK'
                    ? '自检模板仅做渲染预览（不调用模型）；填写历史执行 ID 可回放真实裁判理由与对话上下文。'
                    : '留空则使用平台默认变量；填写历史执行 ID 时，会先按该次执行快照构建变量。'
              }}
            </p>
          </div>
          <div>
            <div class="mb-1 flex flex-wrap items-center justify-between gap-2">
              <label class="label !mb-0">模板内容（可临时覆盖）</label>
              <TemplateVariableTips
                :groups="buildPromptTemplateGroups(sandboxForm.mode)"
                title="沙盒可用变量与表达式"
                subtitle="点击变量或函数直接插入到光标位置"
                insertable
                @insert="insertIntoPrompt('sandbox', $event)"
              />
            </div>
            <textarea
              ref="sandboxContentRef"
              v-model="sandboxForm.contentOverride"
              class="input font-mono text-xs"
              rows="8"
            />
          </div>
          <button class="btn-primary w-full" :disabled="runningSandbox" @click="runSandbox">
            {{ runningSandbox ? '执行中…' : '运行沙盒' }}
          </button>
        </div>

        <div class="space-y-3">
          <template v-if="sandboxResult">
            <div class="grid grid-cols-3 gap-2">
              <div class="rounded-lg border border-slate-200 bg-slate-50/80 px-2 py-1.5">
                <p class="text-[10px] text-slate-500">时延</p>
                <p class="text-sm font-semibold text-slate-800">{{ sandboxResult.latency_ms.toFixed(0) }} ms</p>
              </div>
              <div class="rounded-lg border border-slate-200 bg-slate-50/80 px-2 py-1.5">
                <p class="text-[10px] text-slate-500">Tokens</p>
                <p class="text-sm font-semibold text-slate-800">
                  {{ sandboxResult.prompt_tokens }} / {{ sandboxResult.completion_tokens }}
                </p>
              </div>
              <div class="rounded-lg border border-slate-200 bg-slate-50/80 px-2 py-1.5">
                <p class="text-[10px] text-slate-500">模型</p>
                <p class="truncate text-xs font-medium text-slate-800">{{ sandboxResult.model_name }}</p>
              </div>
            </div>
            <div
              v-if="sandboxResult.missing_variables.length"
              class="rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-700"
            >
              缺失变量：{{ sandboxResult.missing_variables.join(', ') }}
            </div>
            <div>
              <p class="label">渲染后的 Prompt</p>
              <pre class="mono max-h-52 overflow-auto whitespace-pre-wrap rounded-xl border border-slate-200 bg-slate-50 p-3 text-slate-700">{{ sandboxResult.rendered_prompt }}</pre>
            </div>
            <div>
              <p class="label">解析输出</p>
              <JsonViewer :value="sandboxResult.output" max-height="200px" label="结构化 JSON" />
            </div>
            <details class="rounded-xl border border-slate-200 bg-slate-50 p-3">
              <summary class="cursor-pointer text-xs text-slate-600">原始模型输出</summary>
              <pre class="mono mt-2 max-h-52 overflow-auto whitespace-pre-wrap text-slate-600">{{ sandboxResult.raw_content }}</pre>
            </details>
          </template>
          <EmptyState
            v-else
            title="等待运行"
            description="左侧调整变量与模板内容，点击「运行沙盒」查看渲染 Prompt 与模型输出。"
          />
        </div>
      </div>
    </BaseModal>
  </div>
</template>
