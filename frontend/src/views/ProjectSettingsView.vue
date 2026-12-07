<script setup lang="ts">
/**
 * 项目设置（ARCH-001 §10）：成员列表区分「直属成员」与「域继承主管」；远程搜索加人 + 行内角色切换；
 * 「入组与升级审批」与「邀请码」子 Tab；令牌区适配 project:tokens:self 与 project:tokens:manage。
 */
import { computed, onMounted, reactive, ref } from 'vue'
import { workspaceApi } from '../api'
import { ApiError } from '../api/client'
import { candidateLabel, onboardingApi } from '../api/onboarding'
import ActionMenu from '../components/ActionMenu.vue'
import type { ActionMenuItem } from '../components/ActionMenu.vue'
import HelpTip from '../components/HelpTip.vue'
import PageHeader from '../components/PageHeader.vue'
import { useToastStore } from '../stores/toast'
import { useWorkspaceStore } from '../stores/workspace'
import type { InviteItem, JoinRequestItem, MemberCandidate, ProjectMemberList, ProjectTokenItem, WorkspaceRole } from '../types'

const workspace = useWorkspaceStore()
const toast = useToastStore()

type Tab = 'members' | 'approvals' | 'invites' | 'tokens' | 'config'
const tab = ref<Tab>('members')

const memberList = ref<ProjectMemberList>({ direct_members: [], inherited_members: [] })
const candidates = ref<MemberCandidate[]>([])
const roles = ref<WorkspaceRole[]>([])
const joinRequests = ref<JoinRequestItem[]>([])
const invites = ref<InviteItem[]>([])
const tokens = ref<ProjectTokenItem[]>([])
const loading = ref(false)
const saving = ref(false)
const issuedToken = ref('')
const issuedInvite = ref<InviteItem | null>(null)

const memberKeyword = ref('')
const addRoleId = ref<number | null>(null)
const inviteRoleId = ref<number | null>(null)

const tokenForm = reactive({ name: '', tier: 'viewer', scopes: ['project:read'] })
const configForm = reactive({
  max_concurrency: 5,
  trace_retention_days: 14,
  execution_retention_days: 30,
  task_retention_days: 30,
})

const READ_SCOPES = ['project:read', 'dashboard:read', 'case:read', 'task:read', 'execution:read', 'prompt:read', 'environment:read', 'model:read', 'capability:read', 'caliber:read', 'candidate:read', 'stats:read', 'maintenance:read']
const RUNNER_SCOPES = [...READ_SCOPES, 'case:create', 'case:update', 'case:delete', 'case:import', 'case:export', 'case:debug', 'task:create', 'task:stop', 'task:export', 'execution:retry', 'execution:export', 'execution:annotate', 'prompt:write', 'environment:write', 'capability:execute', 'candidate:triage', 'candidate:promote', 'case_flow:pull', 'case_flow:promote_submit']
const MAINTAINER_SCOPES = [...RUNNER_SCOPES, 'case:review', 'case:freeze', 'case:rollback', 'case:tier_golden', 'task:delete', 'prompt:rollback', 'environment:secret_read', 'model:secret_read', 'model:write', 'model:test', 'env:manage_shared', 'capability:write', 'caliber:write', 'maintenance:write', 'case_flow:promote_approve']
const TIER_SCOPES: Record<string, string[]> = { viewer: READ_SCOPES, runner: RUNNER_SCOPES, maintainer: MAINTAINER_SCOPES }
const TIER_OPTIONS = [
  { value: 'viewer', label: '只读查询' },
  { value: 'runner', label: '运行与调试' },
  { value: 'maintainer', label: '维护管理' },
]
const SCOPES = MAINTAINER_SCOPES
// 平台 / 域治理 / 项目管理特权永远不能写入个人令牌（与后端 PAT_FORBIDDEN_PERMISSIONS 一致）

function applyTier(): void {
  tokenForm.scopes = [...(TIER_SCOPES[tokenForm.tier] ?? READ_SCOPES)]
}

function toggleScope(code: string): void {
  tokenForm.scopes = tokenForm.scopes.includes(code) ? tokenForm.scopes.filter((item) => item !== code) : [...tokenForm.scopes, code]
}

const project = computed(() => workspace.currentProject)
const canManage = computed(() => workspace.can('project:manage'))
const canMembers = computed(() => workspace.can('project:members:manage'))
const canTokensManage = computed(() => workspace.can('project:tokens:manage'))
const canTokensSelf = computed(() => canTokensManage.value || workspace.can('project:tokens:self'))
const tabs = computed(() => [
  { key: 'members' as Tab, label: '成员', visible: true },
  { key: 'approvals' as Tab, label: '入组与升级审批', visible: canMembers.value, badge: joinRequests.value.filter((r) => r.status === 'PENDING').length },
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
      onboardingApi.roles('PROJECT'),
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
    addRoleId.value = roleRows.find((r) => r.code === 'PROJECT_RUNNER')?.id ?? roleRows[0]?.id ?? null
    inviteRoleId.value = roleRows.find((r) => r.code === 'PROJECT_VIEWER')?.id ?? roleRows[0]?.id ?? null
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
  if (!project.value || !memberKeyword.value.trim()) return
  try {
    candidates.value = await onboardingApi.projectMembers.candidates(project.value.id, memberKeyword.value.trim())
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '搜索失败')
  }
}

async function addMember(userId: number): Promise<void> {
  if (!project.value || !addRoleId.value) return
  try {
    const role = roles.value.find((r) => r.id === addRoleId.value)
    await onboardingApi.projectMembers.add(project.value.id, { user_id: userId, role_id: addRoleId.value, role_code: role?.code ?? null })
    candidates.value = []
    memberKeyword.value = ''
    await load()
    toast.success('成员已添加')
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '添加成员失败')
  }
}

async function changeRole(memberId: number, roleId: number): Promise<void> {
  if (!project.value) return
  const role = roles.value.find((r) => r.id === roleId)
  if (!role) return
  try {
    await onboardingApi.projectMembers.update(project.value.id, memberId, { role_id: roleId, role_code: role.code })
    await load()
    toast.success('成员角色已更新（降权会话立即失效）')
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '更新角色失败')
    // 后端 409 / 403 拒绝后重新拉取成员列表，使 <select> 回滚到已生效的角色而不是停留在未生效的新值
    await load()
  }
}

async function removeMember(memberId: number): Promise<void> {
  if (!project.value) return
  try {
    await onboardingApi.projectMembers.remove(project.value.id, memberId)
    await load()
    toast.success('成员已移除，相关项目令牌已吊销')
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '移除成员失败')
  }
}

async function reviewJoin(item: JoinRequestItem, action: 'approve' | 'reject'): Promise<void> {
  try {
    await onboardingApi.joinRequests.review(item.id, { action, approved_role_id: item.approved_role_id ?? item.requested_role_id })
    toast.success(action === 'approve' ? '已通过并加入项目' : '已拒绝')
    await load()
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '审批失败')
  }
}

function joinMenuItems(item: JoinRequestItem): ActionMenuItem[] {
  return [
    {
      key: 'approve',
      label: '通过',
      onSelect: () => void reviewJoin(item, 'approve'),
    },
    {
      key: 'reject',
      label: '拒绝',
      danger: true,
      onSelect: () => void reviewJoin(item, 'reject'),
    },
  ]
}

async function issueInvite(): Promise<void> {
  if (!project.value || !inviteRoleId.value) return
  try {
    issuedInvite.value = await onboardingApi.invites.createForProject(project.value.id, { role_id: inviteRoleId.value, max_uses: 10, expires_in_hours: 24 * 7 })
    invites.value = await onboardingApi.invites.listForProject(project.value.id)
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '签发邀请码失败')
  }
}

async function revokeInvite(item: InviteItem): Promise<void> {
  if (!project.value) return
  try {
    await onboardingApi.invites.revokeForProject(project.value.id, item.id)
    invites.value = await onboardingApi.invites.listForProject(project.value.id)
    toast.success('邀请码已吊销')
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '吊销失败')
  }
}

async function createToken(): Promise<void> {
  if (!project.value || !tokenForm.name.trim()) {
    toast.error('请填写令牌名称')
    return
  }
  if (tokenForm.scopes.length === 0) {
    toast.error('请至少选择一项令牌权限（禁止空 scopes）')
    return
  }
  try {
    const result = await workspaceApi.createToken(project.value.id, { name: tokenForm.name.trim(), scopes: [...tokenForm.scopes] })
    issuedToken.value = String((result as { token?: string }).token ?? '')
    tokenForm.name = ''
    tokenForm.tier = 'viewer'
    applyTier()
    await load()
    toast.success('令牌已签发，请立即保存明文')
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '签发令牌失败')
  }
}

async function revokeToken(token: ProjectTokenItem): Promise<void> {
  if (!project.value) return
  try {
    await workspaceApi.revokeToken(project.value.id, token.id)
    await load()
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '吊销令牌失败')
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

onMounted(load)
</script>

<template>
  <section class="space-y-5">
    <PageHeader
      eyebrow="PROJECT · 项目设置"
      title="项目设置"
      :description="`${project?.name ?? ''}（${project?.code ?? ''}）· ${project?.stage ?? ''}`"
    />

    <div class="inline-flex flex-wrap items-center gap-1 rounded-tile border border-line bg-white p-1 shadow-tile">
      <button
        v-for="item in tabs.filter((t) => t.visible)"
        :key="item.key"
        type="button"
        class="tab-btn flex items-center gap-1.5"
        :class="{ 'tab-btn-active': tab === item.key }"
        @click="tab = item.key"
      >
        {{ item.label }}
        <span v-if="item.badge" class="rounded-full bg-rose-500 px-1.5 py-0.5 text-[10px] font-bold leading-none text-white">{{ item.badge }}</span>
      </button>
    </div>

    <!-- 成员：直属 / 域继承分区 + 远程搜索 + 行内改角色 -->
    <div v-if="tab === 'members'" class="grid gap-5 xl:grid-cols-2">
      <div class="card p-5">
        <h2 class="panel-title">直属成员</h2>
        <div v-if="canMembers" class="mt-3 flex flex-wrap items-end gap-2">
          <label class="text-xs text-slate-600">
            搜索用户
            <input v-model="memberKeyword" class="input mt-1 !w-56" placeholder="用户名 / 显示名 / 邮箱" @keyup.enter="searchCandidates" />
          </label>
          <label class="text-xs text-slate-600">
            项目角色
            <select v-model="addRoleId" class="input mt-1 !w-40">
              <option v-for="role in roles" :key="role.id" :value="role.id">{{ role.name }}</option>
            </select>
          </label>
          <button class="btn btn-xs h-9 px-3" @click="searchCandidates">搜索</button>
        </div>
        <div v-if="candidates.length" class="mt-2.5 grid gap-1.5 sm:grid-cols-2">
          <button v-for="c in candidates" :key="c.id" type="button" class="flex items-center justify-between gap-2 rounded-lg border border-line-soft px-2.5 py-1.5 text-left text-xs hover:bg-canvas" @click="addMember(c.id)">
            <span class="truncate">{{ candidateLabel(c) }}</span><span class="shrink-0 font-medium text-brand">加入</span>
          </button>
        </div>
        <ul class="mt-4 divide-y divide-line-soft text-xs">
          <li v-for="member in memberList.direct_members" :key="member.id" class="flex items-center justify-between gap-3 py-2.5">
            <span class="min-w-0 truncate"><strong class="text-ink">{{ member.display_name }}</strong><span class="ml-2 text-slate-500">@{{ member.username }}</span></span>
            <span class="flex shrink-0 items-center gap-2.5">
              <div v-if="canMembers" class="w-[150px] shrink-0">
                <select v-if="canMembers" class="input sm:max-w-[150px]" :value="member.role_id" @change="changeRole(member.id, Number(($event.target as HTMLSelectElement).value))">
                  <option v-for="role in roles" :key="role.id" :value="role.id">{{ role.name }}</option>
                </select>
              </div>
              <span v-else class="rounded-full bg-slate-100 px-2 py-0.5 text-[11px] text-slate-600">{{ member.role_name }}</span>
              <button v-if="canMembers" class="shrink-0 whitespace-nowrap text-xs font-medium text-rose-600 hover:underline" @click="removeMember(member.id)">移除</button>
            </span>
          </li>
          <li v-if="!loading && memberList.direct_members.length === 0" class="py-4 text-slate-500">暂无直属成员</li>
        </ul>
      </div>

      <div class="card p-5">
        <div class="flex items-center gap-1.5">
          <h2 class="panel-title">域继承主管</h2>
          <HelpTip text="由业务域角色（如测试主管 / 开发主管 / 领域负责人）按 DEV / QA 阶段自动派生，只读展示；如需调整请前往「多项目总览 → 领域成员」。" />
        </div>
        <ul class="mt-4 divide-y divide-line-soft text-xs">
          <li v-for="member in memberList.inherited_members" :key="member.id" class="flex items-center justify-between gap-2 py-2.5">
            <span class="min-w-0 truncate"><strong class="text-ink">{{ member.display_name }}</strong><span class="ml-2 text-slate-500">@{{ member.username }}</span></span>
            <span class="flex shrink-0 items-center gap-2">
              <span class="rounded-full bg-violet-50 px-2 py-0.5 text-[11px] font-medium text-violet-700">{{ member.role_name }}</span>
              <span class="text-[11px] text-slate-500">来自 {{ member.inherited_from.domain_role_name }}</span>
            </span>
          </li>
          <li v-if="memberList.inherited_members.length === 0" class="py-4 text-slate-500">暂无域继承成员</li>
        </ul>
      </div>
    </div>

    <!-- 入组与升级审批 -->
    <div v-else-if="tab === 'approvals'" class="card p-5">
      <h2 class="panel-title">入组与升级审批</h2>
      <div v-if="!joinRequests.length" class="py-8 text-center text-xs text-slate-400">暂无申请</div>
      <ul v-else class="mt-3 divide-y divide-line-soft text-xs">
        <li v-for="item in joinRequests" :key="item.id" class="flex flex-wrap items-center gap-2.5 py-2.5">
          <strong class="text-ink">{{ item.display_name ?? item.username }}</strong>
          <span class="text-slate-500">{{ item.request_kind === 'UPGRADE' ? '申请晋升为' : '申请加入为' }}</span>
          <select v-if="item.status === 'PENDING'" v-model="item.approved_role_id" class="input !w-40 !py-1.5 text-xs">
            <option v-for="role in roles" :key="role.id" :value="role.id" :selected="role.id === item.requested_role_id">{{ role.name }}</option>
          </select>
          <span v-else class="tag">{{ item.requested_role_code }}</span>
          <span class="flex-1" />
          <span class="rounded-full px-2 py-0.5 text-[11px] font-medium" :class="item.status === 'PENDING' ? 'bg-amber-50 text-amber-700' : item.status === 'APPROVED' ? 'bg-emerald-50 text-emerald-700' : 'bg-slate-100 text-slate-600'">{{ joinStatusLabel(item.status) }}</span>
          <template v-if="item.status === 'PENDING'">
            <ActionMenu :items="joinMenuItems(item)" />
          </template>
        </li>
      </ul>
    </div>

    <!-- 邀请码 -->
    <div v-else-if="tab === 'invites'" class="card p-5">
      <div class="flex flex-wrap items-center justify-between gap-3">
        <h2 class="panel-title">项目邀请码</h2>
        <div class="flex items-center gap-2">
          <select v-model="inviteRoleId" class="input !w-40 !py-1.5 text-xs"><option v-for="role in roles" :key="role.id" :value="role.id">{{ role.name }}</option></select>
          <button class="btn-primary btn-xs" @click="issueInvite">签发邀请码（10 次 / 7 天）</button>
        </div>
      </div>
      <p v-if="issuedInvite" class="mt-3 rounded-lg bg-emerald-50 px-3 py-2 font-mono text-xs text-emerald-700">邀请码：{{ issuedInvite.code }}（仅展示一次）</p>
      <ul class="mt-4 divide-y divide-line-soft text-xs">
        <li v-for="inv in invites" :key="inv.id" class="flex items-center gap-3 py-2.5">
          <span class="font-mono text-slate-600">{{ inv.code_prefix }}…</span>
          <span class="tag">{{ inv.role_code }}</span>
          <span class="text-slate-500">已用 {{ inv.used_count }} / {{ inv.max_uses }}</span>
          <span class="flex-1" />
          <span v-if="inv.revoked_at" class="text-slate-400">已吊销</span>
          <button v-else class="btn-danger btn-xs" @click="revokeInvite(inv)">吊销</button>
        </li>
        <li v-if="invites.length === 0" class="py-4 text-slate-500">暂无邀请码</li>
      </ul>
    </div>

    <!-- 令牌 -->
    <div v-else-if="tab === 'tokens'" class="card p-5">
      <div class="flex items-center gap-1.5">
        <h2 class="panel-title">项目 API 令牌</h2>
        <HelpTip :text="`${canTokensManage ? '当前可管理本项目全部成员的令牌。' : '当前仅可签发与吊销本人令牌。'}平台与治理类管理权限不可写入 API 令牌。`" />
      </div>
      <div v-if="canTokensSelf" class="mt-3 space-y-3">
        <div class="flex flex-wrap items-end gap-2.5">
          <label class="text-xs text-slate-600">名称<input v-model="tokenForm.name" class="input mt-1 !w-52" placeholder="如 ci-pipeline" /></label>
          <label class="text-xs text-slate-600">权限档位
            <select v-model="tokenForm.tier" class="input mt-1 !w-40" @change="applyTier"><option v-for="tier in TIER_OPTIONS" :key="tier.value" :value="tier.value">{{ tier.label }}</option></select>
          </label>
          <button class="btn-primary btn-xs h-9 px-3.5" :disabled="tokenForm.scopes.length === 0" @click="createToken">签发令牌</button>
        </div>
        <details class="rounded-xl border border-line-soft px-3.5 py-2.5">
          <summary class="cursor-pointer text-xs text-slate-600">细粒度权限（已选 {{ tokenForm.scopes.length }} 项，至少 1 项）</summary>
          <div class="mt-2.5 grid grid-cols-2 gap-x-4 gap-y-1.5 md:grid-cols-3">
            <label v-for="code in SCOPES" :key="code" class="flex items-center gap-2 text-xs text-slate-600">
              <input type="checkbox" :checked="tokenForm.scopes.includes(code)" @change="toggleScope(code)" />
              <span class="font-mono text-[11px]">{{ code }}</span>
            </label>
          </div>
        </details>
      </div>
      <div v-if="issuedToken" class="mt-3 rounded-xl border border-amber-200 bg-amber-50 px-3.5 py-2.5 text-xs text-amber-900">
        明文令牌仅显示一次：<code class="break-all font-mono">{{ issuedToken }}</code>
      </div>
      <ul class="mt-4 divide-y divide-line-soft text-xs">
        <li v-for="token in tokens" :key="token.id" class="flex items-center justify-between gap-3 py-2.5">
          <span class="min-w-0 truncate"><strong class="text-ink">{{ token.name }}</strong><span class="ml-2 font-mono text-[11px] text-slate-500">{{ token.token_prefix }}…</span><span v-if="token.revoked_at" class="ml-2 text-[11px] text-rose-600">已吊销</span></span>
          <button v-if="canTokensSelf && !token.revoked_at" class="btn-danger btn-xs shrink-0" @click="revokeToken(token)">吊销</button>
        </li>
        <li v-if="!loading && tokens.length === 0" class="py-4 text-slate-500">暂无令牌</li>
      </ul>
    </div>

    <!-- 配额与留存 -->
    <div v-else class="card p-5">
      <h2 class="panel-title">配额与留存</h2>
      <div class="mt-4 grid max-w-2xl gap-4 sm:grid-cols-2">
        <label class="text-xs text-slate-600">最大并发<input v-model.number="configForm.max_concurrency" class="input mt-1" type="number" min="1" max="2000" /></label>
        <p class="text-[11px] text-slate-500 sm:col-span-2">
          项目并发是公平性与总冲击上限，不是 Worker 容器容量；若项目并发小于环境并发，实际会在项目层先限流，环境上限不会先触发。
        </p>
        <label class="text-xs text-slate-600">Trace 留存天数<input v-model.number="configForm.trace_retention_days" class="input mt-1" type="number" min="1" /></label>
        <label class="text-xs text-slate-600">执行记录留存天数<input v-model.number="configForm.execution_retention_days" class="input mt-1" type="number" min="1" /></label>
        <label class="text-xs text-slate-600">任务留存天数<input v-model.number="configForm.task_retention_days" class="input mt-1" type="number" min="1" /></label>
      </div>
      <button class="btn-primary mt-5" :disabled="!canManage || saving" @click="saveConfig">保存配置</button>
    </div>
  </section>
</template>
