<script setup lang="ts">
/**
 * 多领域 / 多项目总览与治理中心（ARCH-001 §6.3 / §10）：
 * KPI 汇总 + 跨领域 DEV/QA 卡片矩阵 + 聚合待审批面板 + 领域成员与邀请码抽屉 + 新域注册审批（超管）。
 * 仅聚合当前用户有权访问的领域 / 项目（后端 WHERE project_id IN (<allowed_ids>) 硬过滤）。
 */
import { computed, onMounted, reactive, ref } from 'vue'
import { useRouter } from 'vue-router'
import { workspaceApi } from '../../api'
import { ApiError } from '../../api/client'
import { candidateLabel, onboardingApi } from '../../api/onboarding'
import RowActions from '../../components/RowActions.vue'
import type { RowActionItem } from '../../components/RowActions.vue'
import BaseModal from '../../components/BaseModal.vue'
import PageHeader from '../../components/PageHeader.vue'
import { useAuthStore } from '../../stores/auth'
import { useToastStore } from '../../stores/toast'
import { useWorkspaceStore } from '../../stores/workspace'
import { firstProjectEntryPath } from '../../utils/accessibleRoute'
import type {
  DomainMemberItem,
  DomainOverview,
  DomainsOverview,
  DomainRegistrationItem,
  InviteItem,
  JoinRequestItem,
  MemberCandidate,
  PendingApprovals,
  WorkspaceRole,
} from '../../types'
import SelectButton from '../../components/SelectButton.vue'

const auth = useAuthStore()
const workspace = useWorkspaceStore()
const toast = useToastStore()
const router = useRouter()

const overview = ref<DomainsOverview | null>(null)
const approvals = ref<PendingApprovals | null>(null)
const loading = ref(false)

const domainRoles = ref<WorkspaceRole[]>([])
const projectRoles = ref<WorkspaceRole[]>([])

async function loadAll(): Promise<void> {
  loading.value = true
  try {
    const [ov, ap, dr, pr] = await Promise.all([
      onboardingApi.domainsOverview(),
      onboardingApi.pendingApprovals(),
      onboardingApi.roles('DOMAIN'),
      onboardingApi.roles('PROJECT'),
    ])
    overview.value = ov
    approvals.value = {
      ...ap,
      // 待审批角色下拉初始值：默认选中申请人请求的角色，避免空白
      projects: ap.projects.map((item) => ({ ...item, approved_role_id: item.approved_role_id ?? item.requested_role_id })),
      domains: ap.domains.map((item) => ({ ...item, approved_role_id: item.approved_role_id ?? item.requested_role_id })),
    }
    domainRoles.value = dr
    projectRoles.value = pr
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '加载总览失败')
  } finally {
    loading.value = false
  }
}

onMounted(loadAll)

const totals = computed(() => overview.value?.totals ?? { projects: 0, cases: 0, running_tasks: 0, pending_promotions: 0, pending_requests: 0 })
const kpis = computed(() => [
  { label: '可见团队', value: totals.value.projects },
  { label: '用例总数', value: totals.value.cases },
  { label: '运行中任务', value: totals.value.running_tasks },
  { label: '待审提交到 QA', value: totals.value.pending_promotions },
  { label: '待审加入 / 升权', value: totals.value.pending_requests },
])

function rateText(value: number | null): string {
  return value === null ? '—' : `${(value * 100).toFixed(1)}%`
}

function openProject(project: { code: string }): void {
  if (workspace.selectProjectByCode(project.code)) {
    void router.push(firstProjectEntryPath(project.code, auth, workspace))
  } else {
    toast.error('该团队对你不可访问（当前项目角色未配置该团队权限）')
  }
}

function domainRoleLabel(code: string | null | undefined): string {
  if (!code) return ''
  const matched = domainRoles.value.find((item) => item.code === code)
  if (matched) return matched.name
  const fallback: Record<string, string> = {
    DOMAIN_OWNER: '项目负责人',
    DOMAIN_DEV_LEAD: '开发主管',
    DOMAIN_QA_LEAD: '测试主管',
    DOMAIN_VIEWER: '项目访客',
  }
  return fallback[code] ?? code
}

// ---- 聚合审批 ----
async function review(item: JoinRequestItem, action: 'approve' | 'reject', approvedRoleId?: number | null): Promise<void> {
  try {
    await onboardingApi.joinRequests.review(item.id, { action, approved_role_id: approvedRoleId ?? null })
    toast.success(action === 'approve' ? '已通过' : '已拒绝')
    await loadAll()
    await workspace.loadWorkspaces()
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '审批失败')
  }
}

async function reviewRegistration(item: DomainRegistrationItem, action: 'approve' | 'reject'): Promise<void> {
  try {
    await onboardingApi.domainRegistrations.review(item.id, { action })
    toast.success(action === 'approve' ? '已创建项目及旗下 DEV/QA 团队' : '已拒绝')
    await loadAll()
    await workspace.loadWorkspaces()
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '审批失败')
  }
}

function joinApprovalRowActions(item: JoinRequestItem): RowActionItem[] {
  return [
    {
      key: 'approve',
      label: '通过',
      tone: 'primary',
      onSelect: () =>
        void review(item, 'approve', item.approved_role_id ?? item.requested_role_id),
    },
    {
      key: 'reject',
      label: '拒绝',
      tone: 'danger',
      danger: true,
      onSelect: () => void review(item, 'reject'),
    },
  ]
}

function registrationRowActions(item: DomainRegistrationItem): RowActionItem[] {
  return [
    {
      key: 'approve',
      label: '通过并创建',
      tone: 'primary',
      onSelect: () => void reviewRegistration(item, 'approve'),
    },
    {
      key: 'reject',
      label: '拒绝',
      tone: 'danger',
      danger: true,
      onSelect: () => void reviewRegistration(item, 'reject'),
    },
  ]
}

function memberRowActions(member: DomainMemberItem): RowActionItem[] {
  if (member.can_manage === false) return []
  return [
    {
      key: 'remove',
      label: '移出',
      tone: 'danger',
      danger: true,
      title: '移出项目成员',
      onSelect: () => void removeMember(member),
    },
  ]
}

// ---- 领域成员与邀请码抽屉 ----
const memberDomain = ref<DomainOverview | null>(null)
const members = ref<DomainMemberItem[]>([])
const memberModalRoles = ref<WorkspaceRole[]>([])
const grantableMemberRoles = computed(() =>
  memberModalRoles.value.filter((role) => role.grantable !== false),
)
const candidates = ref<MemberCandidate[]>([])
const invites = ref<InviteItem[]>([])
const memberKeyword = ref('')
const inviteRoleId = ref<number | null>(null)
const issuedInvite = ref<InviteItem | null>(null)

async function openMembers(domain: DomainOverview): Promise<void> {
  memberDomain.value = domain
  issuedInvite.value = null
  try {
    const [m, i, r] = await Promise.all([
      onboardingApi.domainMembers.list(domain.domain.id),
      onboardingApi.invites.listForDomain(domain.domain.id),
      onboardingApi.roles('DOMAIN', { domainId: domain.domain.id }),
    ])
    members.value = m
    invites.value = i
    memberModalRoles.value = r
    candidates.value = []
    const grantable = r.filter((item) => item.grantable !== false)
    inviteRoleId.value = grantable.find((item) => item.code === 'DOMAIN_VIEWER')?.id ?? grantable[0]?.id ?? null
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '加载项目成员失败')
  }
}

async function searchCandidates(): Promise<void> {
  if (!memberDomain.value || !memberKeyword.value.trim()) return
  try {
    candidates.value = await onboardingApi.domainMembers.candidates(memberDomain.value.domain.id, memberKeyword.value.trim())
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '搜索失败')
  }
}

async function addMember(userId: number): Promise<void> {
  if (!memberDomain.value) return
  try {
    await onboardingApi.domainMembers.upsert(memberDomain.value.domain.id, { user_id: userId, role_id: inviteRoleId.value as number })
    toast.success('已任命项目角色')
    candidates.value = []
    memberKeyword.value = ''
    members.value = await onboardingApi.domainMembers.list(memberDomain.value.domain.id)
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '任命失败')
  }
}

async function changeMemberRole(item: DomainMemberItem, roleId: number): Promise<void> {
  if (!memberDomain.value || roleId === item.role_id) return
  try {
    await onboardingApi.domainMembers.update(memberDomain.value.domain.id, item.id, { role_id: roleId })
    members.value = await onboardingApi.domainMembers.list(memberDomain.value.domain.id)
    toast.success('角色已更新')
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '更新失败')
  }
}

async function removeMember(item: DomainMemberItem): Promise<void> {
  if (!memberDomain.value) return
  try {
    await onboardingApi.domainMembers.remove(memberDomain.value.domain.id, item.id)
    members.value = await onboardingApi.domainMembers.list(memberDomain.value.domain.id)
    toast.success('已移出项目成员')
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '移出失败')
  }
}

async function issueInvite(): Promise<void> {
  if (!memberDomain.value || !inviteRoleId.value) return
  try {
    issuedInvite.value = await onboardingApi.invites.createForDomain(memberDomain.value.domain.id, { role_id: inviteRoleId.value, max_uses: 10, expires_in_hours: 24 * 7 })
    invites.value = await onboardingApi.invites.listForDomain(memberDomain.value.domain.id)
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '签发邀请码失败')
  }
}

async function revokeInvite(item: InviteItem): Promise<void> {
  if (!memberDomain.value) return
  try {
    await onboardingApi.invites.revokeForDomain(memberDomain.value.domain.id, item.id)
    invites.value = await onboardingApi.invites.listForDomain(memberDomain.value.domain.id)
    toast.success('邀请码已吊销')
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '吊销失败')
  }
}

// 新建项目统一走右上角「加入或新建」→ /onboarding（申请后在本页「聚合待审批」审批），
// 本页不再重复提供内嵌新建表单，避免两套入口口径不一致。

const statusLabel: Record<string, string> = { PENDING: '待审批', APPROVED: '已通过', REJECTED: '已拒绝', CANCELLED: '已撤销' }

// ---- 超管：编辑业务域 / 补建阶段项目 ----
const editDomainOpen = ref(false)
const editDomainSaving = ref(false)
const editDomainForm = reactive({ id: 0, code: '', name: '', description: '' })

function openEditDomain(group: DomainOverview): void {
  editDomainForm.id = group.domain.id
  editDomainForm.code = group.domain.code
  editDomainForm.name = group.domain.name
  editDomainForm.description = group.domain.description ?? ''
  editDomainOpen.value = true
}

async function saveEditDomain(): Promise<void> {
  if (!editDomainForm.name.trim()) {
    toast.error('请填写项目名称')
    return
  }
  editDomainSaving.value = true
  try {
    await workspaceApi.updateDomain(editDomainForm.id, {
      name: editDomainForm.name.trim(),
      description: editDomainForm.description.trim() || null,
    })
    editDomainOpen.value = false
    await loadAll()
    await workspace.loadWorkspaces()
    toast.success('项目信息已更新')
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '更新项目失败')
  } finally {
    editDomainSaving.value = false
  }
}

const addProjectOpen = ref(false)
const addProjectSaving = ref(false)
const addProjectForm = reactive({
  domain_id: 0,
  domain_name: '',
  code: '',
  name: '',
  stage: 'QA' as 'DEV' | 'QA',
})

function missingStage(group: DomainOverview): 'DEV' | 'QA' | null {
  const stages = new Set(group.projects.map((p) => p.stage))
  if (!stages.has('QA')) return 'QA'
  if (!stages.has('DEV')) return 'DEV'
  return null
}

function openAddProject(group: DomainOverview): void {
  const stage = missingStage(group) ?? 'QA'
  addProjectForm.domain_id = group.domain.id
  addProjectForm.domain_name = group.domain.name
  addProjectForm.stage = stage
  addProjectForm.code = `${group.domain.code}-${stage.toLowerCase()}`
  // 阶段由阶段徽标展示，项目名默认沿用项目名，避免再拼「DEV / QA」造成重复。
  addProjectForm.name = group.domain.name
  addProjectOpen.value = true
}

async function submitAddProject(): Promise<void> {
  if (!addProjectForm.code.trim() || !addProjectForm.name.trim()) {
    toast.error('请填写项目编码与名称')
    return
  }
  addProjectSaving.value = true
  try {
    await workspaceApi.createProject({
      domain_id: addProjectForm.domain_id,
      code: addProjectForm.code.trim(),
      name: addProjectForm.name.trim(),
      stage: addProjectForm.stage,
    })
    addProjectOpen.value = false
    await loadAll()
    await workspace.loadWorkspaces()
    toast.success(`已补建 ${addProjectForm.stage} 阶段项目`)
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '补建阶段项目失败')
  } finally {
    addProjectSaving.value = false
  }
}
</script>

<template>
  <div class="space-y-5">
    <PageHeader
      eyebrow="PROJECTS · 项目总览"
      title="项目总览"
      description="集中查看已加入的项目与旗下 DEV / QA 团队，处理跨团队待审事项。"
    >
      <template #actions>
        <button type="button" class="btn-primary" @click="router.push('/onboarding')">加入或新建</button>
      </template>
    </PageHeader>

    <div class="grid gap-3 sm:grid-cols-5">
      <div v-for="kpi in kpis" :key="kpi.label" class="card p-4">
        <p class="text-[11px] font-medium text-slate-500">{{ kpi.label }}</p>
        <p class="mt-1 text-2xl font-semibold text-ink">{{ kpi.value }}</p>
      </div>
    </div>

    <div v-if="loading" class="py-10 text-center text-xs text-slate-400">加载中…</div>

    <div v-else-if="!overview?.domains.length" class="card p-8 text-center text-xs text-slate-500">
      你尚未加入任何团队或项目。
      <button type="button" class="ml-1 font-semibold text-brand hover:underline" @click="router.push('/onboarding')">前往团队与项目中心</button>
    </div>

    <section v-for="group in overview?.domains ?? []" v-else :key="group.domain.id" class="card p-5">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="flex flex-wrap items-center gap-2">
          <h2 class="panel-title">{{ group.domain.name }}</h2>
          <span class="font-mono text-xs text-slate-400">{{ group.domain.code }}</span>
          <span v-if="group.domain_role" class="rounded-full bg-brand-soft px-2.5 py-0.5 text-[11px] font-semibold text-brand">{{ domainRoleLabel(group.domain_role) }}</span>
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <button v-if="auth.isAdmin && missingStage(group)" type="button" class="btn-ghost btn-xs" @click="openAddProject(group)">
            补建 {{ missingStage(group) }} 团队
          </button>
          <button v-if="auth.isAdmin" type="button" class="btn-ghost btn-xs" @click="openEditDomain(group)">编辑项目</button>
          <button v-if="group.can_manage_members" type="button" class="btn btn-xs" @click="openMembers(group)">成员与邀请码</button>
        </div>
      </div>
      <div class="mt-3 grid gap-3 md:grid-cols-2">
        <button
          v-for="project in group.projects"
          :key="project.id"
          type="button"
          class="rounded-xl border border-line bg-white p-4 text-left transition hover:border-brand-edge hover:shadow-xs"
          @click="openProject(project)"
        >
          <div class="flex items-center justify-between">
            <span class="font-mono text-[11px] text-slate-500">{{ project.code }}</span>
            <span class="rounded-full px-2 py-0.5 text-[11px] font-semibold" :class="project.stage === 'QA' ? 'bg-violet-50 text-violet-700' : 'bg-sky-50 text-sky-700'">{{ project.stage }}</span>
          </div>
          <p class="mt-1 text-sm font-semibold text-ink">{{ project.name }}</p>
          <p class="text-[11px] text-slate-500">{{ project.role_name ?? project.role }}<span v-if="project.role_source === 'DOMAIN'"> · 来自项目角色</span></p>
          <div class="mt-3 grid grid-cols-4 gap-2 text-center">
            <div><p class="text-sm font-semibold text-ink">{{ project.case_count }}</p><p class="text-[11px] text-slate-500">用例</p></div>
            <div><p class="text-sm font-semibold text-ink">{{ rateText(project.recent_pass_rate) }}</p><p class="text-[11px] text-slate-500">近 30 天通过率</p></div>
            <div><p class="text-sm font-semibold text-ink">{{ project.running_tasks }}</p><p class="text-[11px] text-slate-500">运行中任务</p></div>
            <div><p class="text-sm font-semibold" :class="project.pending_promotions ? 'text-rose-600' : 'text-ink'">{{ project.pending_promotions }}</p><p class="text-[11px] text-slate-500">待审提交</p></div>
          </div>
        </button>
      </div>
    </section>

    <section class="card p-5">
      <div class="flex items-center justify-between">
        <h2 class="panel-title">聚合待审批</h2>
        <span class="rounded-full bg-rose-50 px-2.5 py-0.5 text-[11px] font-semibold text-rose-600">{{ approvals?.total ?? 0 }} 项</span>
      </div>
      <div v-if="!approvals || approvals.total === 0" class="py-6 text-center text-xs text-slate-400">暂无待你审批的事项</div>
      <div v-else class="mt-3 divide-y divide-line-soft text-xs">
        <div v-for="item in approvals.domains" :key="`d${item.id}`" class="flex flex-wrap items-center gap-2 py-2.5">
          <span class="rounded-full bg-violet-50 px-2 py-0.5 text-[11px] font-semibold text-violet-700">项目</span>
          <span class="font-mono text-[11px] text-slate-500">{{ item.domain_code }}</span>
          <span class="min-w-0 flex-1">{{ item.display_name ?? item.username }} 申请{{ item.request_kind === 'UPGRADE' ? '升权为' : '加入为' }} {{ item.requested_role_code }}</span>
          <select v-if="item.status === 'PENDING'" v-model="item.approved_role_id" class="input !w-40 !py-1 text-xs">
            <SelectButton />
            <option v-for="role in domainRoles" :key="role.id" :value="role.id" :selected="role.id === item.requested_role_id">{{ role.name }}</option>
          </select>
          <template v-if="item.status === 'PENDING'">
            <RowActions :items="joinApprovalRowActions(item)" />
          </template>
          <span v-else class="text-slate-400">{{ statusLabel[item.status] }}</span>
        </div>
        <div v-for="item in approvals.projects" :key="`p${item.id}`" class="flex flex-wrap items-center gap-2 py-2.5">
          <span class="rounded-full bg-sky-50 px-2 py-0.5 text-[11px] font-semibold text-sky-700">团队</span>
          <span class="font-mono text-[11px] text-slate-500">{{ item.project_code }}</span>
          <span class="min-w-0 flex-1">{{ item.display_name ?? item.username }} 申请{{ item.request_kind === 'UPGRADE' ? '升权为' : '加入为' }} {{ item.requested_role_code }}</span>
          <select v-if="item.status === 'PENDING'" v-model="item.approved_role_id" class="input !w-40 !py-1 text-xs">
            <SelectButton />
            <option v-for="role in projectRoles" :key="role.id" :value="role.id" :selected="role.id === item.requested_role_id">{{ role.name }}</option>
          </select>
          <template v-if="item.status === 'PENDING'">
            <RowActions :items="joinApprovalRowActions(item)" />
          </template>
        </div>
        <div v-for="item in approvals.domain_registrations" :key="`r${item.id}`" class="flex flex-wrap items-center gap-2 py-2.5">
          <span class="rounded-full bg-indigo-50 px-2 py-0.5 text-[11px] font-semibold text-indigo-700">新项目</span>
          <span class="font-mono text-[11px] text-slate-500">{{ item.domain_code }}</span>
          <span class="min-w-0 flex-1">{{ item.applicant_display_name ?? item.applicant_username }} 申请新建项目「{{ item.domain_name }}」（{{ (item.stages ?? []).join(' / ') }}）</span>
          <RowActions :items="registrationRowActions(item)" />
        </div>
      </div>
    </section>

    <BaseModal :model-value="memberDomain !== null" title="项目成员与邀请码" :subtitle="memberDomain?.domain.name" width="lg" @update:model-value="memberDomain = null">
      <div v-if="memberDomain" class="space-y-4">
        <div class="flex flex-wrap items-end gap-2">
          <div class="min-w-[200px] flex-1">
            <label class="label">搜索候选成员</label>
            <input v-model="memberKeyword" class="input" placeholder="用户名 / 显示名 / 邮箱" @keyup.enter="searchCandidates" />
          </div>
          <div>
            <label class="label">任命角色</label>
            <select v-model="inviteRoleId" class="input !w-40">
              <SelectButton />
              <option v-if="grantableMemberRoles.length === 0" :value="null" disabled>暂无可选角色</option>
              <option v-for="role in grantableMemberRoles" :key="role.id" :value="role.id">{{ role.name }}</option>
            </select>
          </div>
          <button type="button" class="btn" @click="searchCandidates">搜索</button>
        </div>
        <div v-if="candidates.length" class="grid gap-1.5 sm:grid-cols-2">
          <button v-for="c in candidates" :key="c.id" type="button" class="flex items-center justify-between gap-2 rounded-lg border border-line-soft px-2.5 py-1.5 text-left text-xs hover:bg-canvas" @click="addMember(c.id)">
            <span class="truncate">{{ candidateLabel(c) }}</span>
            <span class="shrink-0 font-medium text-brand">任命</span>
          </button>
        </div>

        <div class="overflow-x-auto">
          <table class="table-shell min-w-[680px]">
            <thead>
              <tr>
                <th class="th w-[50%]">成员</th>
                <th class="th w-[26%]">角色</th>
                <th class="th w-[24%] text-right">操作</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="m in members" :key="m.id">
                <td class="td text-xs">{{ m.display_name }} <span class="font-mono text-[11px] text-slate-500">{{ m.username }}{{ m.email_masked ? ` · ${m.email_masked}` : '' }}</span></td>
                <td class="td">
                  <select v-if="m.can_manage !== false" class="input w-full max-w-[240px] !py-1 text-xs" :value="m.role_id" @change="changeMemberRole(m, Number(($event.target as HTMLSelectElement).value))">
                    <SelectButton />
                    <option v-for="role in grantableMemberRoles" :key="role.id" :value="role.id">{{ role.name }}</option>
                  </select>
                  <span v-else class="tag" title="同级或更高权限成员，不可由当前账号调整">{{ m.role_name }}</span>
                </td>
                <td class="td whitespace-nowrap text-right"><RowActions :items="memberRowActions(m)" /></td>
              </tr>
            </tbody>
          </table>
        </div>

        <div class="rounded-xl border border-line-soft p-3.5">
          <div class="flex items-center justify-between gap-2">
            <p class="text-xs font-semibold text-ink">项目邀请码</p>
            <button type="button" class="btn btn-xs" @click="issueInvite">签发邀请码</button>
          </div>
          <p v-if="issuedInvite" class="mt-2 rounded-lg bg-emerald-50 px-2.5 py-1.5 font-mono text-xs text-emerald-700">邀请码：{{ issuedInvite.code }}（仅展示一次）</p>
          <ul class="mt-2 divide-y divide-line-soft text-xs">
            <li v-for="inv in invites" :key="inv.id" class="flex items-center gap-2 py-2">
              <span class="font-mono text-slate-600">{{ inv.code_prefix }}…</span>
              <span class="tag">{{ inv.role_code }}</span>
              <span class="text-slate-500">{{ inv.used_count }}/{{ inv.max_uses }}</span>
              <span class="flex-1" />
              <span v-if="inv.revoked_at" class="text-slate-400">已吊销</span>
              <button v-else type="button" class="btn-danger btn-xs" @click="revokeInvite(inv)">吊销</button>
            </li>
          </ul>
        </div>
      </div>
    </BaseModal>

    <BaseModal v-model="editDomainOpen" title="编辑项目" :subtitle="editDomainForm.code" width="sm">
      <div class="space-y-3">
        <div>
          <label class="label">项目名称</label>
          <input v-model="editDomainForm.name" class="input" maxlength="128" />
        </div>
        <div>
          <label class="label">描述（可选）</label>
          <textarea v-model="editDomainForm.description" class="input min-h-20" maxlength="500" />
        </div>
      </div>
      <template #footer>
        <button type="button" class="btn-ghost" @click="editDomainOpen = false">取消</button>
        <button type="button" class="btn-primary" :disabled="editDomainSaving" @click="saveEditDomain">
          {{ editDomainSaving ? '保存中…' : '保存修改' }}
        </button>
      </template>
    </BaseModal>

    <BaseModal v-model="addProjectOpen" title="补建团队" :subtitle="addProjectForm.domain_name" width="sm">
      <div class="space-y-3">
        <div>
          <label class="label">团队类型</label>
          <select v-model="addProjectForm.stage" class="input">
            <SelectButton />
            <option value="DEV">DEV（开发团队）</option>
            <option value="QA">QA（测试团队）</option>
          </select>
        </div>
        <div>
          <label class="label">团队编码</label>
          <input v-model="addProjectForm.code" class="input font-mono" placeholder="如 ask-bill-qa" />
        </div>
        <div>
          <label class="label">团队名称</label>
          <input v-model="addProjectForm.name" class="input" placeholder="如 问账 QA" />
        </div>
      </div>
      <template #footer>
        <button type="button" class="btn-ghost" @click="addProjectOpen = false">取消</button>
        <button type="button" class="btn-primary" :disabled="addProjectSaving" @click="submitAddProject">
          {{ addProjectSaving ? '创建中…' : '确认创建' }}
        </button>
      </template>
    </BaseModal>
  </div>
</template>
