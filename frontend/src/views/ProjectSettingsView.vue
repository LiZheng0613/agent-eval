<script setup lang="ts">
/**
 * 项目设置（ARCH-001 §10）：成员列表区分「直属成员」与「域继承主管」；远程搜索加人 + 行内角色切换；
 * 「入组与升级审批」与「邀请码」子 Tab；令牌区适配 project:tokens:self 与 project:tokens:manage。
 */
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import { workspaceApi } from '../api'
import { ApiError } from '../api/client'
import { candidateLabel, onboardingApi } from '../api/onboarding'
import RowActions from '../components/RowActions.vue'
import type { RowActionItem } from '../components/RowActions.vue'
import HelpTip from '../components/HelpTip.vue'
import EmptyState from '../components/EmptyState.vue'
import PageHeader from '../components/PageHeader.vue'
import PaginationBar from '../components/PaginationBar.vue'
import { useClientPaging } from '../composables/useClientPaging'
import { useConfirm } from '../composables/useConfirm'
import { useToastStore } from '../stores/toast'
import { useWorkspaceStore } from '../stores/workspace'
import type { InviteItem, JoinRequestItem, MemberCandidate, ProjectMemberList, ProjectTokenItem, WorkspaceRole } from '../types'
import { copyText } from '../utils/clipboard'
import { formatDateTime } from '../utils/format'
import SelectButton from '../components/SelectButton.vue'

const workspace = useWorkspaceStore()
const toast = useToastStore()
const confirm = useConfirm()

type Tab = 'members' | 'approvals' | 'invites' | 'tokens' | 'config'
const tab = ref<Tab>('members')

const memberList = ref<ProjectMemberList>({ direct_members: [], inherited_members: [] })
const candidates = ref<MemberCandidate[]>([])
const roles = ref<WorkspaceRole[]>([])
const grantableRoles = computed(() => roles.value.filter((role) => role.grantable !== false))
const joinRequests = ref<JoinRequestItem[]>([])
const invites = ref<InviteItem[]>([])
const tokens = ref<ProjectTokenItem[]>([])
const loading = ref(false)
const saving = ref(false)
const issuedToken = ref('')
const issuedInvite = ref<InviteItem | null>(null)

// AUDIT-059：签发明文只应短暂驻留内存，提供「我已保存」入口并在卸载时强制清空。
function clearIssuedToken(): void {
  issuedToken.value = ''
}

function clearIssuedInvite(): void {
  issuedInvite.value = null
}

onBeforeUnmount(() => {
  issuedToken.value = ''
  issuedInvite.value = null
})

// 交互忙碌态：防止重复提交，并让按钮/行内操作有明确反馈
const addingMemberId = ref<number | null>(null)
const memberBusyId = ref<number | null>(null)
const reviewingId = ref<number | null>(null)
const issuingInvite = ref(false)
const inviteBusyId = ref<number | null>(null)
const creatingToken = ref(false)
const tokenBusyId = ref<number | null>(null)

const memberKeyword = ref('')
const memberSearching = ref(false)
const memberSearched = ref(false)
const addRoleId = ref<number | null>(null)
const inviteRoleId = ref<number | null>(null)

/** 团队设置各页签列表均为一次性加载，分页在前端切片并复用统一分页条。 */
const PAGE_SIZE_OPTIONS = [10, 20, 50]

/** 搜索框兼作成员筛选：输入即按显示名 / 用户名过滤下方直属成员列表。 */
const filteredDirectMembers = computed(() => {
  const term = memberKeyword.value.trim().toLowerCase()
  if (!term) return memberList.value.direct_members
  return memberList.value.direct_members.filter((member) =>
    `${member.display_name} ${member.username}`.toLowerCase().includes(term),
  )
})

const {
  items: directMemberRows,
  page: directMemberPage,
  pageSize: directMemberPageSize,
  total: directMemberTotal,
  goPage: goDirectMemberPage,
  changePageSize: changeDirectMemberPageSize,
} = useClientPaging(() => filteredDirectMembers.value, {
  storageKey: 'projectSettings.members.pageSize',
  pageSizeOptions: PAGE_SIZE_OPTIONS,
})

const {
  items: inheritedMemberRows,
  page: inheritedMemberPage,
  pageSize: inheritedMemberPageSize,
  total: inheritedMemberTotal,
  goPage: goInheritedMemberPage,
} = useClientPaging(() => memberList.value.inherited_members, {
  // 继承主管通常很少，用独立键收紧每页数量，避免历史大分页偏好把窄栏卡片撑高。
  storageKey: 'projectSettings.inherited.cards.pageSize',
  defaultSize: 6,
  pageSizeOptions: [6, 12, 24],
})

const {
  items: candidateRows,
  page: candidatePage,
  pageSize: candidatePageSize,
  total: candidateTotal,
  goPage: goCandidatePage,
  reset: resetCandidatePage,
} = useClientPaging(() => candidates.value, {
  storageKey: 'projectSettings.candidates.pageSize',
  pageSizeOptions: PAGE_SIZE_OPTIONS,
})

const {
  items: approvalRows,
  page: approvalPage,
  pageSize: approvalPageSize,
  total: approvalTotal,
  goPage: goApprovalPage,
  changePageSize: changeApprovalPageSize,
} = useClientPaging(() => joinRequests.value, {
  storageKey: 'projectSettings.approvals.pageSize',
  pageSizeOptions: PAGE_SIZE_OPTIONS,
})

const {
  items: inviteRows,
  page: invitePage,
  pageSize: invitePageSize,
  total: inviteTotal,
  goPage: goInvitePage,
  changePageSize: changeInvitePageSize,
} = useClientPaging(() => invites.value, {
  storageKey: 'projectSettings.invites.pageSize',
  pageSizeOptions: PAGE_SIZE_OPTIONS,
})

const {
  items: tokenRows,
  page: tokenPage,
  pageSize: tokenPageSize,
  total: tokenTotal,
  goPage: goTokenPage,
  changePageSize: changeTokenPageSize,
} = useClientPaging(() => tokens.value, {
  storageKey: 'projectSettings.tokens.pageSize',
  pageSizeOptions: PAGE_SIZE_OPTIONS,
})

/** 有效期输入框原文：清空时为 ""，提交前统一解析为整数，避免把空字符串提交给后端触发 422 */
const TOKEN_EXPIRY_MIN_DAYS = 1
const TOKEN_EXPIRY_MAX_DAYS = 365
const TOKEN_EXPIRY_DEFAULT_DAYS = '30'
const tokenForm = reactive({
  name: '',
  tier: 'viewer',
  scopes: ['project:read'],
  expiresDays: TOKEN_EXPIRY_DEFAULT_DAYS,
})

/** 解析有效期（天）；非法或超出范围返回 null */
const tokenExpiresDays = computed<number | null>(() => {
  const raw = String(tokenForm.expiresDays ?? '').trim()
  if (!raw) return null
  const value = Number(raw)
  if (!Number.isFinite(value)) return null
  return Math.floor(value)
})
const configForm = reactive({
  max_concurrency: 5,
  trace_retention_days: 14,
  execution_retention_days: 30,
  task_retention_days: 30,
})

const READ_SCOPES = ['project:read', 'dashboard:read', 'case:read', 'task:read', 'execution:read', 'prompt:read', 'environment:read', 'model:read', 'capability:read', 'caliber:read', 'candidate:read', 'stats:read', 'maintenance:read']
const RUNNER_SCOPES = [...READ_SCOPES, 'case:create', 'case:update', 'case:delete', 'case:import', 'case:export', 'case:debug', 'task:create', 'task:stop', 'task:export', 'task:triage', 'execution:retry', 'execution:export', 'execution:annotate', 'prompt:write', 'environment:write', 'capability:execute', 'candidate:triage', 'candidate:promote', 'case_flow:pull', 'case_flow:promote_submit']
const MAINTAINER_SCOPES = [...RUNNER_SCOPES, 'case:review', 'case:freeze', 'case:rollback', 'case:tier_golden', 'task:delete', 'prompt:rollback', 'environment:secret_read', 'model:secret_read', 'model:write', 'model:test', 'env:manage_shared', 'capability:write', 'caliber:write', 'maintenance:write', 'case_flow:promote_approve']
const TIER_SCOPES: Record<string, string[]> = { viewer: READ_SCOPES, runner: RUNNER_SCOPES, maintainer: MAINTAINER_SCOPES }
const TIER_OPTIONS = [
  { value: 'viewer', label: '只读查询' },
  { value: 'runner', label: '运行与调试' },
  { value: 'maintainer', label: '维护管理' },
]
/** 手动勾选导致权限与任何档位都不一致时的占位档位（仅展示，不可主动选择） */
const CUSTOM_TIER = 'custom'
const TIER_HINTS: Record<string, string> = {
  viewer: '可读取项目、用例、任务、执行记录与统计，不可写入。',
  runner: '在只读基础上可创建用例、启动任务、重试执行并提交发布申请。',
  maintainer: '在运行权限基础上可审核用例、回滚资产与维护共享配置。',
  [CUSTOM_TIER]: '已手动调整权限范围，签发时以下方实际勾选的权限为准。',
}
const SCOPES = MAINTAINER_SCOPES
// 平台 / 域治理 / 项目管理特权永远不能写入个人令牌（与后端 PAT_FORBIDDEN_PERMISSIONS 一致）

function applyTier(): void {
  tokenForm.scopes = [...(TIER_SCOPES[tokenForm.tier] ?? READ_SCOPES)]
}

/** 进入页面时让细粒度权限与默认档位保持一致，避免「档位显示只读、实际只勾选一项」 */
applyTier()

function sameScopes(left: string[], right: string[]): boolean {
  const a = [...left].sort()
  const b = [...right].sort()
  return a.length === b.length && a.every((code, index) => code === b[index])
}

/** 手动勾选后反向同步档位：与某个档位完全一致则显示该档位，否则显示「自定义」 */
function syncTierWithScopes(): void {
  const matched = TIER_OPTIONS.find((tier) => sameScopes(tokenForm.scopes, TIER_SCOPES[tier.value] ?? []))
  tokenForm.tier = matched ? matched.value : CUSTOM_TIER
}

function toggleScope(code: string): void {
  tokenForm.scopes = tokenForm.scopes.includes(code) ? tokenForm.scopes.filter((item) => item !== code) : [...tokenForm.scopes, code]
  syncTierWithScopes()
}

function selectAllTokenScopes(): void {
  tokenForm.scopes = [...SCOPES]
  syncTierWithScopes()
}

function clearTokenScopes(): void {
  tokenForm.scopes = []
  syncTierWithScopes()
}

/** 密钥明文读取权限：选中时在细粒度权限区域给出风险提示（令牌持有人可读取环境密码 / 模型 Key 明文） */
const SECRET_READ_SCOPES = ['environment:secret_read', 'model:secret_read']
const tokenHasSecretRead = computed(() => tokenForm.scopes.some((code) => SECRET_READ_SCOPES.includes(code)))

const project = computed(() => workspace.currentProject)
const canManage = computed(() => workspace.can('project:manage'))
const canMembers = computed(() => workspace.can('project:members:manage'))
const canTokensManage = computed(() => workspace.can('project:tokens:manage'))
const canTokensSelf = computed(() => canTokensManage.value || workspace.can('project:tokens:self'))
const pendingApprovals = computed(() => joinRequests.value.filter((item) => item.status === 'PENDING').length)
const activeTokenCount = computed(() => tokens.value.filter((item) => !item.revoked_at && !isExpired(item.expires_at)).length)
const addRoleLabel = computed(() => roles.value.find((role) => role.id === addRoleId.value)?.name ?? '—')
const tabs = computed(() => [
  { key: 'members' as Tab, label: '成员', visible: true },
  { key: 'approvals' as Tab, label: '入组与升级审批', visible: canMembers.value, badge: pendingApprovals.value },
  { key: 'invites' as Tab, label: '邀请码', visible: canMembers.value },
  { key: 'tokens' as Tab, label: '令牌', visible: canTokensSelf.value },
  { key: 'config' as Tab, label: '配额与留存', visible: true },
])

async function load(): Promise<void> {
  if (!project.value) return
  loading.value = true
  try {
    const id = project.value.id
    configForm.max_concurrency = project.value.max_concurrency
    configForm.trace_retention_days = project.value.trace_retention_days
    configForm.execution_retention_days = project.value.execution_retention_days
    configForm.task_retention_days = project.value.task_retention_days
    const [memberRows, roleRows, tokenRows, joins, inv] = await Promise.all([
      workspace.can('project:read') ? onboardingApi.projectMembers.list(id) : Promise.resolve({ direct_members: [], inherited_members: [] }),
      onboardingApi.roles('PROJECT', { projectId: id }),
      canTokensSelf.value ? workspaceApi.tokens(id) : Promise.resolve([]),
      canMembers.value ? onboardingApi.joinRequests.forProject(id) : Promise.resolve([]),
      canMembers.value ? onboardingApi.invites.listForProject(id) : Promise.resolve([]),
    ])
    memberList.value = memberRows
    roles.value = roleRows
    tokens.value = tokenRows
    // 待审申请默认选中申请角色：Vue 3 v-model 会忽略 option :selected，须显式初始化 approved_role_id（与 DomainsView 一致）
    joinRequests.value = joins.map((item) =>
      item.status === 'PENDING' ? { ...item, approved_role_id: item.approved_role_id ?? item.requested_role_id } : item,
    )
    invites.value = inv
    const grantable = roleRows.filter((r) => r.grantable !== false)
    addRoleId.value = grantable.find((r) => r.code === 'PROJECT_RUNNER')?.id ?? grantable[0]?.id ?? null
    inviteRoleId.value = grantable.find((r) => r.code === 'PROJECT_VIEWER')?.id ?? grantable[0]?.id ?? null
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '项目设置加载失败')
  } finally {
    loading.value = false
  }
}

async function saveConfig(): Promise<void> {
  if (!project.value) return
  saving.value = true
  try {
    await workspaceApi.updateProject(project.value.id, { ...configForm })
    await workspace.loadWorkspaces()
    toast.success('项目配置已保存')
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '保存失败')
  } finally {
    saving.value = false
  }
}

async function searchCandidates(): Promise<void> {
  if (!project.value) return
  const term = memberKeyword.value.trim()
  if (!term) {
    toast.info('请输入用户名、显示名或邮箱后再搜索')
    return
  }
  if (memberSearching.value) return
  memberSearching.value = true
  try {
    candidates.value = await onboardingApi.projectMembers.candidates(project.value.id, term)
    memberSearched.value = true
    resetCandidatePage()
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '搜索失败')
  } finally {
    memberSearching.value = false
  }
}

function clearMemberSearch(): void {
  memberKeyword.value = ''
  candidates.value = []
  memberSearched.value = false
  resetCandidatePage()
}

/** 关键词变化时收起上一轮远程搜索结果，避免结果面板与当前输入不一致。 */
function onMemberKeywordInput(): void {
  if (candidates.value.length || memberSearched.value) {
    candidates.value = []
    memberSearched.value = false
  }
  resetCandidatePage()
}

async function addMember(userId: number): Promise<void> {
  if (!project.value || !addRoleId.value || addingMemberId.value !== null) return
  addingMemberId.value = userId
  try {
    const role = roles.value.find((r) => r.id === addRoleId.value)
    await onboardingApi.projectMembers.add(project.value.id, { user_id: userId, role_id: addRoleId.value, role_code: role?.code ?? null })
    candidates.value = []
    memberKeyword.value = ''
    memberSearched.value = false
    resetCandidatePage()
    await load()
    toast.success('成员已添加')
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '添加成员失败')
  } finally {
    addingMemberId.value = null
  }
}

async function changeRole(memberId: number, roleId: number): Promise<void> {
  if (!project.value) return
  const role = roles.value.find((r) => r.id === roleId)
  if (!role) return
  memberBusyId.value = memberId
  try {
    await onboardingApi.projectMembers.update(project.value.id, memberId, { role_id: roleId, role_code: role.code })
    await load()
    toast.success('成员角色已更新（降权会话立即失效）')
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '更新角色失败')
    // 后端 409 / 403 拒绝后重新拉取成员列表，使 <select> 回滚到已生效的角色而不是停留在未生效的新值
    await load()
  } finally {
    memberBusyId.value = null
  }
}

async function removeMember(memberId: number): Promise<void> {
  if (!project.value) return
  const member = memberList.value.direct_members.find((item) => item.id === memberId)
  const ok = await confirm({
    title: '移除项目成员',
    message: `确定将「${member?.display_name ?? member?.username ?? '该成员'}」移出项目吗？`,
    detail: '移除后该成员的项目角色与相关项目令牌会立即失效，历史执行记录不受影响。',
    confirmText: '移除成员',
    tone: 'danger',
  })
  if (!ok) return
  memberBusyId.value = memberId
  try {
    await onboardingApi.projectMembers.remove(project.value.id, memberId)
    await load()
    toast.success('成员已移除，相关项目令牌已吊销')
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '移除成员失败')
  } finally {
    memberBusyId.value = null
  }
}

async function reviewJoin(item: JoinRequestItem, action: 'approve' | 'reject'): Promise<void> {
  if (reviewingId.value !== null) return
  reviewingId.value = item.id
  try {
    await onboardingApi.joinRequests.review(item.id, { action, approved_role_id: item.approved_role_id ?? item.requested_role_id })
    toast.success(action === 'approve' ? '已通过并加入项目' : '已拒绝')
    await load()
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '审批失败')
  } finally {
    reviewingId.value = null
  }
}

function joinRowActions(item: JoinRequestItem): RowActionItem[] {
  return [
    {
      key: 'approve',
      label: '通过',
      tone: 'primary',
      disabled: reviewingId.value === item.id,
      onSelect: () => void reviewJoin(item, 'approve'),
    },
    {
      key: 'reject',
      label: '拒绝',
      tone: 'danger',
      danger: true,
      disabled: reviewingId.value === item.id,
      onSelect: () => void reviewJoin(item, 'reject'),
    },
  ]
}

async function issueInvite(): Promise<void> {
  if (!project.value || !inviteRoleId.value || issuingInvite.value) return
  issuingInvite.value = true
  try {
    issuedInvite.value = await onboardingApi.invites.createForProject(project.value.id, { role_id: inviteRoleId.value, max_uses: 10, expires_in_hours: 24 * 7 })
    invites.value = await onboardingApi.invites.listForProject(project.value.id)
    toast.success('邀请码已签发，明文仅展示一次')
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '签发邀请码失败')
  } finally {
    issuingInvite.value = false
  }
}

async function revokeInvite(item: InviteItem): Promise<void> {
  if (!project.value) return
  const ok = await confirm({
    title: '吊销邀请码',
    message: `确定吊销邀请码 ${item.code_prefix}… 吗？`,
    detail: '吊销后该邀请码立即失效，已使用该邀请码加入的成员不受影响。',
    confirmText: '吊销邀请码',
    tone: 'warning',
  })
  if (!ok) return
  inviteBusyId.value = item.id
  try {
    await onboardingApi.invites.revokeForProject(project.value.id, item.id)
    invites.value = await onboardingApi.invites.listForProject(project.value.id)
    toast.success('邀请码已吊销')
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '吊销失败')
  } finally {
    inviteBusyId.value = null
  }
}

async function createToken(): Promise<void> {
  if (!project.value || creatingToken.value) return
  if (!tokenForm.name.trim()) {
    toast.error('请填写令牌名称')
    return
  }
  if (tokenForm.scopes.length === 0) {
    toast.error('请至少选择一项令牌权限（禁止空 scopes）')
    return
  }
  const expiresDays = tokenExpiresDays.value
  if (expiresDays === null || expiresDays < TOKEN_EXPIRY_MIN_DAYS || expiresDays > TOKEN_EXPIRY_MAX_DAYS) {
    toast.error(`请填写 ${TOKEN_EXPIRY_MIN_DAYS}–${TOKEN_EXPIRY_MAX_DAYS} 天的有效期`)
    return
  }
  creatingToken.value = true
  try {
    // 所有项目令牌都必须设置有效期（后端强制校验），默认 30 天
    const result = await workspaceApi.createToken(project.value.id, {
      name: tokenForm.name.trim(),
      scopes: [...tokenForm.scopes],
      expires_in_days: expiresDays,
    })
    issuedToken.value = String((result as { token?: string }).token ?? '')
    tokenForm.name = ''
    tokenForm.tier = 'viewer'
    tokenForm.expiresDays = TOKEN_EXPIRY_DEFAULT_DAYS
    applyTier()
    await load()
    toast.success('令牌已签发，可在「个人中心 → MCP 令牌」再次查看并复制')
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '签发令牌失败')
  } finally {
    creatingToken.value = false
  }
}

async function revokeToken(token: ProjectTokenItem): Promise<void> {
  if (!project.value) return
  const ok = await confirm({
    title: '吊销 API 令牌',
    message: `确定吊销令牌「${token.name}」吗？`,
    detail: '吊销后使用该令牌的 CI / 自动化任务会立即失去访问权限，且无法恢复。',
    confirmText: '吊销令牌',
    tone: 'danger',
  })
  if (!ok) return
  tokenBusyId.value = token.id
  try {
    await workspaceApi.revokeToken(project.value.id, token.id)
    await load()
    toast.success('令牌已吊销')
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '吊销令牌失败')
  } finally {
    tokenBusyId.value = null
  }
}

function joinStatusLabel(status: string): string {
  const labels: Record<string, string> = {
    PENDING: '待审批',
    APPROVED: '已通过',
    REJECTED: '已拒绝',
    CANCELLED: '已撤销',
  }
  return labels[status] ?? status
}

function joinStatusClass(status: string): string {
  if (status === 'PENDING') return 'bg-amber-50 text-amber-700'
  if (status === 'APPROVED') return 'bg-emerald-50 text-emerald-700'
  if (status === 'REJECTED') return 'bg-rose-50 text-rose-700'
  return 'bg-slate-100 text-slate-600'
}

function roleName(code?: string | null): string {
  if (!code) return '—'
  return roles.value.find((role) => role.code === code)?.name ?? code
}

function isExpired(value?: string | null): boolean {
  return Boolean(value) && new Date(value as string).getTime() < Date.now()
}

function inviteUsagePercent(item: InviteItem): number {
  if (item.max_uses <= 0) return 0
  return Math.min(100, Math.round((item.used_count / item.max_uses) * 100))
}

function tokenScopeCount(token: ProjectTokenItem): number {
  return token.scopes?.length ?? 0
}

async function copyValue(value: string | null | undefined, label: string): Promise<void> {
  if (!value) return
  const ok = await copyText(value)
  if (ok) toast.success(`${label}已复制`)
  else toast.error('复制失败，请手动选择文本复制')
}

onMounted(load)
</script>

<template>
  <section class="space-y-4">
    <PageHeader
      eyebrow="TEAM · 团队设置"
      title="团队设置"
      :description="`${project?.name ?? ''}（${project?.code ?? ''}）· ${project?.stage ?? ''}`"
    >
      <template #actions>
        <button type="button" class="btn-ghost" :disabled="loading" @click="load">
          <svg class="h-4 w-4" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <path d="M20 11a8 8 0 1 0-2.34 5.66M20 5v6h-6" />
          </svg>
          {{ loading ? '刷新中…' : '刷新' }}
        </button>
      </template>
      <template #meta>
        <span class="rounded-full border border-line bg-white px-3 py-1 text-xs font-medium text-slate-600">{{ project?.stage ?? '—' }}</span>
        <span class="rounded-full bg-brand-soft px-3 py-1 text-xs font-semibold text-brand">{{ memberList.direct_members.length }} 位直属成员</span>
      </template>
    </PageHeader>

    <div role="tablist" aria-label="团队设置页签" class="flex flex-wrap items-center gap-1 rounded-tile border border-line bg-white p-1 shadow-tile">
      <button
        v-for="item in tabs.filter((t) => t.visible)"
        :id="`tab-${item.key}`"
        :key="item.key"
        type="button"
        role="tab"
        class="tab-btn inline-flex items-center gap-2"
        :class="{ 'tab-btn-active': tab === item.key }"
        :aria-selected="tab === item.key"
        :aria-controls="`panel-${item.key}`"
        @click="tab = item.key"
      >
        {{ item.label }}
        <span
          v-if="item.badge"
          class="rounded-full bg-rose-500 px-1.5 py-0.5 text-[10px] font-bold leading-none text-white"
        >{{ item.badge > 99 ? '99+' : item.badge }}</span>
      </button>
    </div>

    <!-- 成员：直属 / 域继承分区 + 远程搜索 + 行内改角色 -->
    <div
      v-if="tab === 'members'"
      id="panel-members"
      role="tabpanel"
      aria-labelledby="tab-members"
      class="grid items-start gap-4 xl:grid-cols-3"
    >
      <section class="card overflow-hidden xl:col-span-2">
        <header class="border-b border-line-soft px-5 py-4">
          <div class="flex flex-wrap items-start justify-between gap-2">
            <div class="min-w-0">
              <h2 class="panel-title">直属成员</h2>
              <p class="mt-1 text-xs text-slate-500">直接授予团队角色的成员，可在此调整角色或移出团队。</p>
            </div>
            <span class="flex shrink-0 items-center gap-1.5">
              <span class="tag">
                <template v-if="memberKeyword.trim()">
                  {{ filteredDirectMembers.length }} / {{ memberList.direct_members.length }} 人
                </template>
                <template v-else>{{ memberList.direct_members.length }} 人</template>
              </span>
              <button
                v-if="memberKeyword.trim()"
                type="button"
                class="btn-ghost btn-xs"
                @click="clearMemberSearch"
              >
                清空
              </button>
            </span>
          </div>
          <form
            v-if="canMembers"
            class="mt-3 grid gap-2 sm:grid-cols-[minmax(0,1fr)_150px_auto]"
            @submit.prevent="searchCandidates"
          >
            <label class="block min-w-0 text-xs font-medium text-slate-600">
              搜索用户
              <input
                v-model="memberKeyword"
                class="input mt-1"
                placeholder="用户名 / 显示名 / 邮箱"
                @input="onMemberKeywordInput"
              />
            </label>
            <label class="block text-xs font-medium text-slate-600">
              团队角色
              <select v-model="addRoleId" class="input mt-1">
                <SelectButton />
                <option v-if="grantableRoles.length === 0" :value="null" disabled>暂无可选角色</option>
                <option v-for="role in grantableRoles" :key="role.id" :value="role.id">{{ role.name }}</option>
              </select>
            </label>
            <button type="submit" class="btn self-end" :disabled="memberSearching || grantableRoles.length === 0">
              {{ memberSearching ? '查找中…' : '查找用户' }}
            </button>
          </form>
          <p v-if="canMembers" class="mt-2 text-[11px] leading-relaxed text-slate-500">
            输入关键词会实时筛选下方直属成员；点击「查找用户」可在全平台检索可添加的账号。
          </p>
          <p v-if="canMembers && grantableRoles.length === 0" class="mt-2 text-[11px] text-amber-700">
            暂无可分配的项目角色，请先在「用户与权限 → 角色」中初始化项目角色。
          </p>
        </header>

        <div v-if="candidates.length || memberSearched" class="border-b border-line-soft bg-canvas/60 px-5 py-3">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <p class="text-[11px] font-medium text-slate-500">
              <template v-if="candidates.length">
                搜索结果 · 共 {{ candidateTotal }} 个匹配用户 · 点击后以「{{ addRoleLabel }}」加入团队
              </template>
              <template v-else>未找到匹配用户，请调整关键词后重新搜索。</template>
            </p>
            <button type="button" class="btn-ghost btn-xs" @click="clearMemberSearch">清空搜索</button>
          </div>
          <div v-if="candidates.length" class="mt-2 grid gap-1.5 sm:grid-cols-2">
            <button
              v-for="c in candidateRows"
              :key="c.id"
              type="button"
              class="flex min-w-0 items-center justify-between gap-2 rounded-xl border border-line-soft bg-white px-3 py-2 text-left text-xs transition hover:border-brand-edge hover:bg-brand-soft/40 disabled:cursor-not-allowed disabled:opacity-60"
              :disabled="addingMemberId !== null"
              @click="addMember(c.id)"
            >
              <span class="min-w-0 truncate">{{ candidateLabel(c) }}</span>
              <span class="shrink-0 font-medium text-brand">{{ addingMemberId === c.id ? '加入中…' : '加入' }}</span>
            </button>
          </div>
          <PaginationBar
            v-if="candidateTotal > candidatePageSize"
            class="mt-2"
            :total="candidateTotal"
            :page="candidatePage"
            :page-size="candidatePageSize"
            unit="个用户"
            :show-page-size="false"
            :show-jump="false"
            @update:page="goCandidatePage"
          />
        </div>

        <div class="overflow-x-auto">
        <table class="table-shell min-w-[520px]">
          <thead>
            <tr>
              <th class="th w-[50%]">成员</th>
                <th class="th w-[32%]">团队角色</th>
                <th class="th w-[18%] text-right">操作</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="member in directMemberRows" :key="member.id">
                <td class="td">
                  <p class="truncate text-sm font-medium text-ink">{{ member.display_name }}</p>
                  <p class="mt-0.5 truncate text-[11px] text-slate-500">@{{ member.username }}</p>
                </td>
                <td class="td">
                  <select
                    v-if="canMembers && member.can_manage !== false"
                    class="input !h-9 !py-1.5"
                    :value="member.role_id"
                    :disabled="memberBusyId === member.id || grantableRoles.length === 0"
                    :aria-label="`${member.display_name} 的团队角色`"
                    @change="changeRole(member.id, Number(($event.target as HTMLSelectElement).value))"
                  >
                    <SelectButton />
                    <option v-if="grantableRoles.length === 0" :value="null" disabled>暂无可选角色</option>
                    <option v-for="role in grantableRoles" :key="role.id" :value="role.id">{{ role.name }}</option>
                  </select>
                  <span v-else class="tag" :title="canMembers ? '同级或更高权限成员，不可由当前账号调整' : undefined">{{ member.role_name }}</span>
                </td>
                <td class="td text-right">
                  <button
                    v-if="canMembers && member.can_manage !== false"
                    type="button"
                    class="btn-danger btn-xs"
                    :disabled="memberBusyId === member.id"
                    :aria-label="`移除成员 ${member.display_name}`"
                    @click="removeMember(member.id)"
                  >
                    移除
                  </button>
                  <span v-else class="text-xs text-slate-400">—</span>
                </td>
              </tr>
              <tr v-if="loading && memberList.direct_members.length === 0" class="hover:bg-transparent">
                <td colspan="3" class="px-3 py-8 text-center text-xs text-slate-500">加载中…</td>
              </tr>
              <tr v-else-if="filteredDirectMembers.length === 0" class="hover:bg-transparent">
                <td colspan="3" class="px-3 py-2">
                  <EmptyState
                    v-if="memberList.direct_members.length === 0"
                    compact
                    title="暂无直属成员"
                    description="通过上方搜索添加团队成员。"
                  />
                  <EmptyState
                    v-else
                    compact
                    title="没有匹配的直属成员"
                    description="调整搜索关键词，或点击右上角「清空」恢复完整列表。"
                  />
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <PaginationBar
          :total="directMemberTotal"
          :page="directMemberPage"
          :page-size="directMemberPageSize"
          :page-size-options="PAGE_SIZE_OPTIONS"
          :loading="loading"
          unit="位成员"
          @update:page="goDirectMemberPage"
          @update:page-size="changeDirectMemberPageSize"
        />
      </section>

      <section class="card self-start overflow-hidden">
        <header class="flex items-center justify-between gap-2 border-b border-line-soft px-4 py-3">
          <div class="flex min-w-0 items-center gap-1.5">
            <h2 class="panel-title">项目继承主管</h2>
            <HelpTip text="由项目角色（如测试主管 / 开发主管 / 项目负责人）按 DEV / QA 团队自动继承，只读展示；如需调整请前往「项目总览 → 成员与邀请码」。" />
          </div>
          <span class="tag shrink-0">{{ memberList.inherited_members.length }} 人</span>
        </header>

        <div v-if="inheritedMemberRows.length" class="grid gap-1.5 p-3">
          <div
            v-for="member in inheritedMemberRows"
            :key="member.id"
            class="min-w-0 rounded-xl border border-line-soft bg-canvas/50 px-3 py-2"
          >
            <div class="flex items-baseline justify-between gap-2">
              <p class="min-w-0 truncate text-xs font-medium text-ink">{{ member.display_name }}</p>
              <span class="shrink-0 rounded-md bg-violet-50 px-1.5 py-0.5 text-[10px] font-medium text-violet-700">{{ member.role_name }}</span>
            </div>
            <p class="mt-0.5 truncate text-[11px] text-slate-500">@{{ member.username }}</p>
            <p class="mt-1 truncate text-[11px] text-slate-400">来自 {{ member.inherited_from.domain_role_name }}</p>
          </div>
        </div>
        <div v-else class="px-3 py-4">
          <EmptyState compact title="暂无项目继承成员" description="项目角色会自动继承为团队主管。" />
        </div>
        <PaginationBar
          v-if="inheritedMemberTotal > inheritedMemberPageSize"
          :total="inheritedMemberTotal"
          :page="inheritedMemberPage"
          :page-size="inheritedMemberPageSize"
          :loading="loading"
          unit="位成员"
          :show-page-size="false"
          :show-jump="false"
          @update:page="goInheritedMemberPage"
        />
      </section>
    </div>

    <!-- 入组与升级审批 -->
    <section
      v-else-if="tab === 'approvals'"
      id="panel-approvals"
      role="tabpanel"
      aria-labelledby="tab-approvals"
      class="card overflow-hidden"
    >
      <header class="flex flex-wrap items-start justify-between gap-3 border-b border-line-soft px-5 py-4">
        <div class="min-w-0">
          <h2 class="panel-title">加入与升权审批</h2>
          <p class="mt-1 text-xs text-slate-500">成员申请加入团队或升级角色后会进入此队列，可按需调整授予角色。</p>
        </div>
        <span
          class="shrink-0 rounded-full px-2.5 py-1 text-xs font-semibold"
          :class="pendingApprovals > 0 ? 'bg-amber-50 text-amber-700' : 'bg-slate-100 text-slate-600'"
        >{{ pendingApprovals }} 条待审批</span>
      </header>

      <div class="overflow-x-auto">
        <table class="table-shell min-w-[720px]">
          <thead>
            <tr>
              <th class="th w-[20%]">申请人</th>
              <th class="th w-[32%]">申请内容</th>
              <th class="th w-[20%]">审批角色</th>
              <th class="th w-[12%]">状态</th>
              <th class="th w-[16%] text-right">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="item in approvalRows" :key="item.id">
              <td class="td">
                <p class="truncate text-sm font-medium text-ink">{{ item.display_name ?? item.username }}</p>
                <p class="mt-0.5 truncate text-[11px] text-slate-500">
                  @{{ item.username }}<span v-if="item.email_masked"> · {{ item.email_masked }}</span>
                </p>
              </td>
              <td class="td">
                <p class="text-sm text-ink-soft">{{ item.request_kind === 'UPGRADE' ? '申请升级角色' : '申请加入项目' }}</p>
                <p class="mt-0.5 text-[11px] text-slate-500">提交于 {{ formatDateTime(item.created_at) }}</p>
              </td>
              <td class="td">
                <select
                  v-if="item.status === 'PENDING'"
                  v-model="item.approved_role_id"
                  class="input !h-9 !py-1.5"
                  :aria-label="`${item.display_name ?? item.username} 的审批角色`"
                >
                  <SelectButton />
                  <option v-if="grantableRoles.length === 0" :value="null" disabled>暂无可选角色</option>
                  <option v-for="role in grantableRoles" :key="role.id" :value="role.id">{{ role.name }}</option>
                </select>
                <span v-else class="tag">{{ roleName(item.requested_role_code) }}</span>
              </td>
              <td class="td">
                <span class="rounded-full px-2 py-0.5 text-[11px] font-medium" :class="joinStatusClass(item.status)">
                  {{ joinStatusLabel(item.status) }}
                </span>
              </td>
              <td class="td text-right">
                <RowActions v-if="item.status === 'PENDING'" :items="joinRowActions(item)" />
                <span v-else class="text-[11px] text-slate-400">{{ item.reviewed_at ? formatDateTime(item.reviewed_at) : '—' }}</span>
              </td>
            </tr>
            <tr v-if="loading && joinRequests.length === 0" class="hover:bg-transparent">
              <td colspan="5" class="px-3 py-8 text-center text-xs text-slate-500">加载中…</td>
            </tr>
            <tr v-else-if="!loading && joinRequests.length === 0" class="hover:bg-transparent">
              <td colspan="5" class="px-3 py-2">
                <EmptyState compact title="暂无入组或升级申请" description="当成员申请加入项目或升级角色时，会在这里等待审批。" />
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <PaginationBar
        :total="approvalTotal"
        :page="approvalPage"
        :page-size="approvalPageSize"
        :page-size-options="PAGE_SIZE_OPTIONS"
        :loading="loading"
        unit="条申请"
        @update:page="goApprovalPage"
        @update:page-size="changeApprovalPageSize"
      />
    </section>

    <!-- 邀请码 -->
    <section
      v-else-if="tab === 'invites'"
      id="panel-invites"
      role="tabpanel"
      aria-labelledby="tab-invites"
      class="card overflow-hidden"
    >
      <header class="flex flex-wrap items-start justify-between gap-3 border-b border-line-soft px-5 py-4">
        <div class="min-w-0">
          <h2 class="panel-title">团队邀请码</h2>
          <p class="mt-1 text-xs text-slate-500">生成固定角色、有限次数的加入凭证；默认 10 次使用、7 天有效，明文仅展示一次。</p>
        </div>
        <form v-if="canMembers" class="flex flex-wrap items-end gap-2" @submit.prevent="issueInvite">
          <label class="block text-xs font-medium text-slate-600">
            邀请角色
            <select v-model="inviteRoleId" class="input mt-1 block !w-44">
              <SelectButton />
              <option v-if="grantableRoles.length === 0" :value="null" disabled>暂无可选角色</option>
              <option v-for="role in grantableRoles" :key="role.id" :value="role.id">{{ role.name }}</option>
            </select>
          </label>
          <button type="submit" class="btn-primary" :disabled="issuingInvite || grantableRoles.length === 0">
            {{ issuingInvite ? '签发中…' : '签发邀请码' }}
          </button>
        </form>
      </header>

      <div v-if="issuedInvite" class="mx-5 mt-4 flex flex-wrap items-center gap-2 rounded-xl border border-emerald-200 bg-emerald-50 px-3.5 py-2.5 text-xs text-emerald-800">
        <span class="shrink-0 font-medium">邀请码（仅展示一次）：</span>
        <code class="min-w-0 flex-1 break-all font-mono text-[12px]">{{ issuedInvite.code }}</code>
        <button type="button" class="btn btn-xs shrink-0" @click="copyValue(issuedInvite.code, '邀请码')">复制</button>
        <button type="button" class="btn btn-xs shrink-0" @click="clearIssuedInvite">我已保存，清除明文</button>
      </div>

      <div class="mt-4 overflow-x-auto">
        <table class="table-shell min-w-[720px]">
          <thead>
            <tr>
              <th class="th w-[24%]">邀请码</th>
              <th class="th w-[14%]">角色</th>
              <th class="th w-[20%]">使用情况</th>
              <th class="th w-[22%]">有效期至</th>
              <th class="th w-[10%]">状态</th>
              <th class="th w-[10%] text-right">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="inv in inviteRows" :key="inv.id">
              <td class="td">
                <p class="font-mono text-sm text-ink-soft">{{ inv.code_prefix }}…</p>
                <p class="mt-0.5 text-[11px] text-slate-500">创建于 {{ formatDateTime(inv.created_at) }}</p>
              </td>
              <td class="td"><span class="tag">{{ roleName(inv.role_code) }}</span></td>
              <td class="td">
                <div class="flex items-center gap-2">
                  <span class="text-sm tabular-nums text-ink-soft">{{ inv.used_count }} / {{ inv.max_uses }}</span>
                  <span class="h-1.5 w-20 overflow-hidden rounded-full bg-slate-100" aria-hidden="true">
                    <span class="block h-full rounded-full bg-brand" :style="{ width: `${inviteUsagePercent(inv)}%` }" />
                  </span>
                </div>
              </td>
              <td class="td text-xs" :class="isExpired(inv.expires_at) ? 'text-amber-700' : 'text-slate-600'">
                {{ inv.expires_at ? formatDateTime(inv.expires_at) : '长期有效' }}
              </td>
              <td class="td">
                <span v-if="inv.revoked_at" class="rounded-full bg-rose-50 px-2 py-0.5 text-[11px] font-medium text-rose-700">已吊销</span>
                <span v-else-if="isExpired(inv.expires_at)" class="rounded-full bg-amber-50 px-2 py-0.5 text-[11px] font-medium text-amber-700">已过期</span>
                <span v-else class="rounded-full bg-emerald-50 px-2 py-0.5 text-[11px] font-medium text-emerald-700">有效</span>
              </td>
              <td class="td text-right">
                <button
                  v-if="!inv.revoked_at"
                  type="button"
                  class="btn-danger btn-xs"
                  :disabled="inviteBusyId === inv.id"
                  :aria-label="`吊销邀请码 ${inv.code_prefix}`"
                  @click="revokeInvite(inv)"
                >
                  吊销
                </button>
                <span v-else class="text-xs text-slate-400">—</span>
              </td>
            </tr>
            <tr v-if="loading && invites.length === 0" class="hover:bg-transparent">
              <td colspan="6" class="px-3 py-8 text-center text-xs text-slate-500">加载中…</td>
            </tr>
            <tr v-else-if="!loading && invites.length === 0" class="hover:bg-transparent">
              <td colspan="6" class="px-3 py-2">
                <EmptyState compact title="暂无邀请码" description="签发邀请码后，成员可凭码申请加入团队。" />
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <PaginationBar
        :total="inviteTotal"
        :page="invitePage"
        :page-size="invitePageSize"
        :page-size-options="PAGE_SIZE_OPTIONS"
        :loading="loading"
        unit="个邀请码"
        @update:page="goInvitePage"
        @update:page-size="changeInvitePageSize"
      />
    </section>

    <!-- 令牌 -->
    <section
      v-else-if="tab === 'tokens'"
      id="panel-tokens"
      role="tabpanel"
      aria-labelledby="tab-tokens"
      class="card overflow-hidden"
    >
      <header class="flex flex-wrap items-start justify-between gap-3 border-b border-line-soft px-5 py-4">
        <div class="flex min-w-0 items-start gap-1.5">
          <div class="min-w-0">
            <div class="flex items-center gap-1.5">
              <h2 class="panel-title">项目 API 令牌</h2>
              <HelpTip :text="`${canTokensManage ? '当前可管理本项目全部成员的令牌。' : '当前仅可签发与吊销本人令牌。'}平台与治理类管理权限不可写入 API 令牌。`" />
            </div>
            <p class="mt-1 text-xs text-slate-500">用于 CI / 自动化调用；平台与治理类管理权限不可写入 API 令牌。</p>
          </div>
        </div>
        <span class="tag shrink-0">{{ activeTokenCount }} 个有效</span>
      </header>

      <div class="border-b border-line-soft bg-canvas/40 px-5 py-4">
        <div v-if="canTokensSelf" class="space-y-3">
          <p class="text-xs font-semibold text-ink">签发新令牌</p>
          <div class="grid gap-3 md:grid-cols-[minmax(0,1fr)_170px_120px_auto] md:items-end">
            <label class="block min-w-0 text-xs font-medium text-slate-600">
              令牌名称
              <input v-model="tokenForm.name" class="input mt-1" placeholder="如 ci-pipeline" />
            </label>
            <label class="block text-xs font-medium text-slate-600">
              权限档位
              <select v-model="tokenForm.tier" class="input mt-1" @change="applyTier">
                <SelectButton />
                <option v-if="tokenForm.tier === CUSTOM_TIER" :value="CUSTOM_TIER">自定义（已手动调整）</option>
                <option v-for="tier in TIER_OPTIONS" :key="tier.value" :value="tier.value">{{ tier.label }}</option>
              </select>
            </label>
            <label class="block text-xs font-medium text-slate-600">
              有效期（天）<span class="text-rose-500">*</span>
              <input
                v-model="tokenForm.expiresDays"
                type="number"
                :min="TOKEN_EXPIRY_MIN_DAYS"
                :max="TOKEN_EXPIRY_MAX_DAYS"
                class="input mt-1"
                placeholder="30"
                aria-label="令牌有效期（天）"
              />
            </label>
            <button
              type="button"
              class="btn-primary w-full md:w-auto"
              :disabled="tokenForm.scopes.length === 0 || creatingToken"
              @click="createToken"
            >
              {{ creatingToken ? '签发中…' : '签发令牌' }}
            </button>
          </div>
          <p class="text-[11px] leading-relaxed text-slate-500">
            {{ TIER_HINTS[tokenForm.tier] }} 所有项目令牌都必须设置 {{ TOKEN_EXPIRY_MIN_DAYS }}–{{ TOKEN_EXPIRY_MAX_DAYS }} 天有效期，默认 30 天。
          </p>
          <details class="group rounded-xl border border-line-soft bg-white">
            <summary class="flex cursor-pointer list-none items-center justify-between gap-2 px-3.5 py-2.5 text-xs text-slate-600 [&::-webkit-details-marker]:hidden">
              <span class="flex items-center gap-2">细粒度权限 <span class="tag">已选 {{ tokenForm.scopes.length }} 项</span></span>
              <span class="flex items-center gap-1">
                <button
                  type="button"
                  class="rounded px-1.5 py-0.5 text-[11px] font-medium text-slate-500 transition hover:bg-canvas/60 hover:text-brand-deep"
                  :aria-label="`全选全部 ${SCOPES.length} 项权限`"
                  @click.stop.prevent="selectAllTokenScopes"
                >全选</button>
                <button
                  type="button"
                  class="rounded px-1.5 py-0.5 text-[11px] font-medium text-slate-500 transition hover:bg-canvas/60 hover:text-rose-600"
                  aria-label="清空已选权限"
                  @click.stop.prevent="clearTokenScopes"
                >清空</button>
                <svg class="h-4 w-4 shrink-0 text-slate-400 transition-transform duration-200 group-open:rotate-180 motion-reduce:transition-none" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                  <path d="m6 9 6 6 6-6" />
                </svg>
              </span>
            </summary>
            <div class="grid max-h-64 grid-cols-1 gap-x-4 gap-y-1.5 overflow-y-auto border-t border-line-soft px-3.5 py-3 sm:grid-cols-2 xl:grid-cols-3">
              <label v-for="code in SCOPES" :key="code" class="flex min-w-0 items-center gap-2 text-xs text-slate-600">
                <input type="checkbox" class="shrink-0" :checked="tokenForm.scopes.includes(code)" @change="toggleScope(code)" />
                <span class="break-all font-mono text-[11px] leading-5">{{ code }}</span>
              </label>
            </div>
            <p v-if="tokenHasSecretRead" class="border-t border-amber-200 bg-amber-50 px-3.5 py-2 text-[11px] leading-relaxed text-amber-800" role="status">
              已选中密钥明文读取权限（{{ SECRET_READ_SCOPES.join(' / ') }}）：持有该令牌的调用方可以读取环境密码与模型 API Key 明文，请确认是否确实需要。
            </p>
          </details>
        </div>

        <div v-if="issuedToken" class="mt-3 rounded-xl border border-amber-200 bg-amber-50 px-3.5 py-2.5 text-xs text-amber-900">
          <div class="flex flex-wrap items-center gap-2">
            <span class="shrink-0 font-medium">明文令牌仅显示一次：</span>
            <code class="min-w-0 flex-1 break-all font-mono">{{ issuedToken }}</code>
            <button type="button" class="btn btn-xs shrink-0" @click="copyValue(issuedToken, '令牌')">复制</button>
            <button type="button" class="btn btn-xs shrink-0" @click="clearIssuedToken">我已保存，清除明文</button>
          </div>
        </div>
      </div>

      <div class="overflow-x-auto">
        <table class="table-shell min-w-[720px]">
          <thead>
            <tr>
              <th class="th w-[24%]">令牌</th>
              <th class="th w-[10%]">权限</th>
              <th class="th w-[22%]">最近使用</th>
              <th class="th w-[22%]">有效期至</th>
              <th class="th w-[10%]">状态</th>
              <th class="th w-[12%] text-right">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="token in tokenRows" :key="token.id">
              <td class="td">
                <p class="truncate text-sm font-medium text-ink">{{ token.name }}</p>
                <p class="mt-0.5 truncate font-mono text-[11px] text-slate-500">{{ token.token_prefix }}…</p>
                <p class="mt-0.5 text-[11px] text-slate-500">创建于 {{ formatDateTime(token.created_at) }}</p>
              </td>
              <td class="td"><span class="tag">{{ tokenScopeCount(token) }} 项</span></td>
              <td class="td text-xs text-slate-600">{{ token.last_used_at ? formatDateTime(token.last_used_at) : '从未使用' }}</td>
              <td class="td text-xs" :class="isExpired(token.expires_at) ? 'text-amber-700' : 'text-slate-600'">
                {{ token.expires_at ? formatDateTime(token.expires_at) : '长期有效' }}
              </td>
              <td class="td">
                <span v-if="token.revoked_at" class="rounded-full bg-rose-50 px-2 py-0.5 text-[11px] font-medium text-rose-700">已吊销</span>
                <span v-else-if="isExpired(token.expires_at)" class="rounded-full bg-amber-50 px-2 py-0.5 text-[11px] font-medium text-amber-700">已过期</span>
                <span v-else class="rounded-full bg-emerald-50 px-2 py-0.5 text-[11px] font-medium text-emerald-700">有效</span>
              </td>
              <td class="td text-right">
                <button
                  v-if="canTokensSelf && !token.revoked_at"
                  type="button"
                  class="btn-danger btn-xs"
                  :disabled="tokenBusyId === token.id"
                  :aria-label="`吊销令牌 ${token.name}`"
                  @click="revokeToken(token)"
                >
                  吊销
                </button>
                <span v-else class="text-xs text-slate-400">—</span>
              </td>
            </tr>
            <tr v-if="loading && tokens.length === 0" class="hover:bg-transparent">
              <td colspan="6" class="px-3 py-8 text-center text-xs text-slate-500">加载中…</td>
            </tr>
            <tr v-else-if="!loading && tokens.length === 0" class="hover:bg-transparent">
              <td colspan="6" class="px-3 py-2">
                <EmptyState compact title="暂无团队令牌" description="签发令牌后，CI / 自动化任务即可通过 API 访问本团队。" />
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <PaginationBar
        :total="tokenTotal"
        :page="tokenPage"
        :page-size="tokenPageSize"
        :page-size-options="PAGE_SIZE_OPTIONS"
        :loading="loading"
        unit="个令牌"
        @update:page="goTokenPage"
        @update:page-size="changeTokenPageSize"
      />
    </section>

    <!-- 配额与留存 -->
    <section
      v-else
      id="panel-config"
      role="tabpanel"
      aria-labelledby="tab-config"
      class="card overflow-hidden"
    >
      <header class="border-b border-line-soft px-5 py-4">
        <h2 class="panel-title">配额与留存</h2>
        <p class="mt-1 text-xs text-slate-500">控制团队级并发上限与执行数据保留周期，保存后立即生效。</p>
      </header>

      <div class="px-5 py-4">
        <div class="grid gap-4 sm:grid-cols-2 xl:grid-cols-4">
          <label class="block text-xs font-medium text-slate-600">
            最大并发
            <input v-model.number="configForm.max_concurrency" class="input mt-1" type="number" min="1" max="2000" />
          </label>
          <label class="block text-xs font-medium text-slate-600">
            Trace 留存（天）
            <input v-model.number="configForm.trace_retention_days" class="input mt-1" type="number" min="1" />
          </label>
          <label class="block text-xs font-medium text-slate-600">
            执行记录留存（天）
            <input v-model.number="configForm.execution_retention_days" class="input mt-1" type="number" min="1" />
          </label>
          <label class="block text-xs font-medium text-slate-600">
            任务留存（天）
            <input v-model.number="configForm.task_retention_days" class="input mt-1" type="number" min="1" />
          </label>
        </div>
        <div class="mt-3 flex items-start gap-2 rounded-xl border border-line-soft bg-canvas px-3.5 py-2.5 text-xs leading-relaxed text-slate-600">
          <svg class="mt-0.5 h-4 w-4 shrink-0 text-slate-400" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <circle cx="12" cy="12" r="9" />
            <path d="M12 11v5M12 8h.01" />
          </svg>
          <p>团队并发是公平性与总冲击上限，不是 Worker 容器容量；若团队并发小于环境并发，实际会在团队层先限流，环境上限不会先触发。</p>
        </div>
      </div>

      <footer class="flex flex-wrap items-center justify-between gap-2 border-t border-line-soft bg-canvas/40 px-5 py-3">
        <p class="text-[11px] text-slate-500">{{ canManage ? '保存后对团队内所有环境生效。' : '当前账号没有修改团队配置的权限。' }}</p>
        <button type="button" class="btn-primary" :disabled="!canManage || saving" @click="saveConfig">
          {{ saving ? '保存中…' : '保存配置' }}
        </button>
      </footer>
    </section>
  </section>
</template>
