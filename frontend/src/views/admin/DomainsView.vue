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
import BaseModal from '../../components/BaseModal.vue'
import { useAuthStore } from '../../stores/auth'
import { useToastStore } from '../../stores/toast'
import { useWorkspaceStore } from '../../stores/workspace'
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

const auth = useAuthStore()
const workspace = useWorkspaceStore()
const toast = useToastStore()
const router = useRouter()

const overview = ref<DomainsOverview | null>(null)
const approvals = ref<PendingApprovals | null>(null)
const registrations = ref<DomainRegistrationItem[]>([])
const loading = ref(false)

const domainRoles = ref<WorkspaceRole[]>([])
const projectRoles = ref<WorkspaceRole[]>([])

async function loadAll(): Promise<void> {
  loading.value = true
  try {
    const [ov, ap, dr, pr] = await Promise.all([
      onboardingApi.domainsOverview(),
      onboardingApi.pendingApprovals(),
      auth.isAdmin ? onboardingApi.domainRegistrations.list('PENDING') : Promise.resolve([]),
      onboardingApi.roles('PROJECT'),
    ])
    overview.value = ov
    approvals.value = {
      ...ap,
      // 待审批角色下拉初始值：默认选中申请人请求的角色，避免空白
      projects: ap.projects.map((item) => ({ ...item, approved_role_id: item.approved_role_id ?? item.requested_role_id })),
      domains: ap.domains.map((item) => ({ ...item, approved_role_id: item.approved_role_id ?? item.requested_role_id })),
    }
    registrations.value = dr
    domainRoles.value = await onboardingApi.roles('DOMAIN')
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
  { label: '可见项目', value: totals.value.projects },
  { label: '用例总数', value: totals.value.cases },
  { label: '运行中任务', value: totals.value.running_tasks },
  { label: '待审晋级', value: totals.value.pending_promotions },
  { label: '待审入组 / 晋升', value: totals.value.pending_requests },
])

function rateText(value: number | null): string {
  return value === null ? '—' : `${(value * 100).toFixed(1)}%`
}

function openProject(project: { code: string }): void {
  if (workspace.selectProjectByCode(project.code)) void router.push(`/p/${project.code}/dashboard`)
  else toast.error('该阶段对你不可访问（域角色未派生该阶段权限）')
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
    toast.success(action === 'approve' ? '已创建业务域与 DEV/QA 项目' : '已拒绝')
    await loadAll()
    await workspace.loadWorkspaces()
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '审批失败')
  }
}

// ---- 领域成员与邀请码抽屉 ----
const memberDomain = ref<DomainOverview | null>(null)
const members = ref<DomainMemberItem[]>([])
const candidates = ref<MemberCandidate[]>([])
const invites = ref<InviteItem[]>([])
const memberKeyword = ref('')
const inviteRoleId = ref<number | null>(null)
const issuedInvite = ref<InviteItem | null>(null)

async function openMembers(domain: DomainOverview): Promise<void> {
  memberDomain.value = domain
  issuedInvite.value = null
  try {
    const [m, i] = await Promise.all([
      onboardingApi.domainMembers.list(domain.domain.id),
      onboardingApi.invites.listForDomain(domain.domain.id),
    ])
    members.value = m
    invites.value = i
    candidates.value = []
    inviteRoleId.value = domainRoles.value.find((r) => r.code === 'DOMAIN_VIEWER')?.id ?? domainRoles.value[0]?.id ?? null
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '加载领域成员失败')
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
    toast.success('已任命领域角色')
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
    toast.success('已移出领域成员')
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

// ---- 超管：新建业务域 ----
const createForm = reactive({ code: '', name: '', description: '' })
const creating = ref(false)
async function createDomain(): Promise<void> {
  if (!createForm.code.trim() || !createForm.name.trim()) {
    toast.error('请填写业务域编码与名称')
    return
  }
  creating.value = true
  try {
    await workspaceApi.createDomain({ code: createForm.code.trim(), name: createForm.name.trim(), description: createForm.description.trim() || undefined, provision_default_projects: true })
    createForm.code = ''
    createForm.name = ''
    createForm.description = ''
    await loadAll()
    await workspace.loadWorkspaces()
    toast.success('业务域已创建')
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '创建业务域失败')
  } finally {
    creating.value = false
  }
}

const statusLabel: Record<string, string> = { PENDING: '待审批', APPROVED: '已通过', REJECTED: '已拒绝', CANCELLED: '已撤销' }
</script>

<template>
  <div class="space-y-6">
    <section class="card p-5">
      <div class="flex flex-wrap items-start justify-between gap-3">
        <div>
          <p class="eyebrow">Multi-domain Overview</p>
          <h1 class="mt-1 text-lg font-semibold text-ink">多项目总览</h1>
          <p class="mt-1 text-xs text-slate-500">仅聚合你所负责或已加入的领域与项目；未授权领域 100% 不可见。</p>
        </div>
        <button type="button" class="btn" @click="router.push('/onboarding')">加入 / 晋升 / 注册新项目</button>
      </div>
      <div class="mt-4 grid gap-3 sm:grid-cols-5">
        <div v-for="kpi in kpis" :key="kpi.label" class="rounded-xl border border-line bg-white p-3">
          <p class="text-[10px] uppercase tracking-wide text-slate-500">{{ kpi.label }}</p>
          <p class="mt-1 text-xl font-semibold text-ink">{{ kpi.value }}</p>
        </div>
      </div>
    </section>

    <div v-if="loading" class="py-10 text-center text-xs text-slate-400">加载中…</div>

    <div v-else-if="!overview?.domains.length" class="card p-8 text-center text-xs text-slate-500">
      你尚未加入任何项目或业务域。
      <button type="button" class="ml-1 font-semibold text-brand hover:underline" @click="router.push('/onboarding')">前往项目与领域中心</button>
    </div>

    <section v-for="group in overview?.domains ?? []" v-else :key="group.domain.id" class="card p-5">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="flex items-center gap-2">
          <h2 class="text-[13.5px] font-semibold text-ink">{{ group.domain.name }}</h2>
          <span class="font-mono text-[10px] text-slate-400">{{ group.domain.code }}</span>
          <span v-if="group.domain_role" class="rounded-full bg-brand-soft px-2 py-0.5 text-[10px] font-semibold text-brand">{{ group.domain_role }}</span>
        </div>
        <button v-if="group.can_manage_members" type="button" class="btn" @click="openMembers(group)">领域成员与邀请码</button>
      </div>
      <div class="mt-3 grid gap-3 md:grid-cols-2">
        <button
          v-for="project in group.projects"
          :key="project.id"
          type="button"
          class="rounded-xl border border-line bg-white p-4 text-left transition hover:border-brand-edge"
          @click="openProject(project)"
        >
          <div class="flex items-center justify-between">
            <span class="font-mono text-[10px] text-slate-500">{{ project.code }}</span>
            <span class="rounded-full px-2 py-0.5 text-[9.5px] font-semibold" :class="project.stage === 'QA' ? 'bg-violet-50 text-violet-700' : 'bg-sky-50 text-sky-700'">{{ project.stage }}</span>
          </div>
          <p class="mt-1 text-[12.5px] font-semibold text-ink">{{ project.name }}</p>
          <p class="text-[10px] text-slate-500">{{ project.role_name ?? project.role }}<span v-if="project.role_source === 'DOMAIN'"> · 域继承</span></p>
          <div class="mt-3 grid grid-cols-4 gap-2 text-center">
            <div><p class="text-sm font-semibold text-ink">{{ project.case_count }}</p><p class="text-[9px] text-slate-500">用例</p></div>
            <div><p class="text-sm font-semibold text-ink">{{ rateText(project.recent_pass_rate) }}</p><p class="text-[9px] text-slate-500">近 30 天通过率</p></div>
            <div><p class="text-sm font-semibold text-ink">{{ project.running_tasks }}</p><p class="text-[9px] text-slate-500">运行中任务</p></div>
            <div><p class="text-sm font-semibold" :class="project.pending_promotions ? 'text-rose-600' : 'text-ink'">{{ project.pending_promotions }}</p><p class="text-[9px] text-slate-500">待审晋级</p></div>
          </div>
        </button>
      </div>
    </section>

    <section class="card p-5">
      <div class="flex items-center justify-between">
        <h2 class="text-[13.5px] font-semibold text-ink">聚合待审批</h2>
        <span class="rounded-full bg-rose-50 px-2 py-0.5 text-[10px] font-semibold text-rose-600">{{ approvals?.total ?? 0 }} 项</span>
      </div>
      <div v-if="!approvals || approvals.total === 0" class="py-6 text-center text-xs text-slate-400">暂无待你审批的事项</div>
      <div v-else class="mt-3 divide-y divide-line-soft text-[11.5px]">
        <div v-for="item in approvals.domains" :key="`d${item.id}`" class="flex flex-wrap items-center gap-2 py-2">
          <span class="rounded-full bg-violet-50 px-2 py-0.5 text-[9.5px] font-semibold text-violet-700">领域</span>
          <span class="font-mono text-[10px] text-slate-500">{{ item.domain_code }}</span>
          <span class="flex-1">{{ item.display_name ?? item.username }} 申请 {{ item.request_kind === 'UPGRADE' ? '晋升为' : '加入为' }} {{ item.requested_role_code }}</span>
          <select v-if="item.status === 'PENDING'" v-model="item.approved_role_id" class="input sm:max-w-[160px]">
            <option v-for="role in domainRoles" :key="role.id" :value="role.id" :selected="role.id === item.requested_role_id">{{ role.name }}</option>
          </select>
          <template v-if="item.status === 'PENDING'">
            <button type="button" class="text-emerald-600 hover:underline" @click="review(item, 'approve', item.approved_role_id ?? item.requested_role_id)">通过</button>
            <button type="button" class="text-rose-600 hover:underline" @click="review(item, 'reject')">拒绝</button>
          </template>
          <span v-else class="text-slate-400">{{ statusLabel[item.status] }}</span>
        </div>
        <div v-for="item in approvals.projects" :key="`p${item.id}`" class="flex flex-wrap items-center gap-2 py-2">
          <span class="rounded-full bg-sky-50 px-2 py-0.5 text-[9.5px] font-semibold text-sky-700">项目</span>
          <span class="font-mono text-[10px] text-slate-500">{{ item.project_code }}</span>
          <span class="flex-1">{{ item.display_name ?? item.username }} 申请 {{ item.request_kind === 'UPGRADE' ? '晋升为' : '加入为' }} {{ item.requested_role_code }}</span>
          <select v-if="item.status === 'PENDING'" v-model="item.approved_role_id" class="input sm:max-w-[160px]">
            <option v-for="role in projectRoles" :key="role.id" :value="role.id" :selected="role.id === item.requested_role_id">{{ role.name }}</option>
          </select>
          <template v-if="item.status === 'PENDING'">
            <button type="button" class="text-emerald-600 hover:underline" @click="review(item, 'approve', item.approved_role_id ?? item.requested_role_id)">通过</button>
            <button type="button" class="text-rose-600 hover:underline" @click="review(item, 'reject')">拒绝</button>
          </template>
        </div>
        <div v-for="item in approvals.domain_registrations" :key="`r${item.id}`" class="flex flex-wrap items-center gap-2 py-2">
          <span class="rounded-full bg-indigo-50 px-2 py-0.5 text-[9.5px] font-semibold text-indigo-700">新域</span>
          <span class="font-mono text-[10px] text-slate-500">{{ item.domain_code }}</span>
          <span class="flex-1">{{ item.applicant_display_name ?? item.applicant_username }} 申请注册「{{ item.domain_name }}」（{{ (item.stages ?? []).join(' / ') }}）</span>
          <button type="button" class="text-emerald-600 hover:underline" @click="reviewRegistration(item, 'approve')">通过并建域</button>
          <button type="button" class="text-rose-600 hover:underline" @click="reviewRegistration(item, 'reject')">拒绝</button>
        </div>
      </div>
    </section>

    <section v-if="auth.isAdmin" class="card p-5">
      <h2 class="text-[13.5px] font-semibold text-ink">新建业务域（平台管理员）</h2>
      <div class="mt-3 grid gap-2 sm:grid-cols-3">
        <input v-model="createForm.code" class="input" placeholder="编码，如 ask-risk" />
        <input v-model="createForm.name" class="input" placeholder="名称" maxlength="128" />
        <button type="button" class="btn-primary" :disabled="creating" @click="createDomain">创建业务域</button>
      </div>
    </section>

    <BaseModal :model-value="memberDomain !== null" title="领域成员与邀请码" :subtitle="memberDomain?.domain.name" width="lg" @update:model-value="memberDomain = null">
      <div v-if="memberDomain" class="space-y-4">
        <div class="flex flex-wrap items-end gap-2">
          <div class="flex-1">
            <label class="label">远程搜索候选成员（邮箱脱敏）</label>
            <input v-model="memberKeyword" class="input" placeholder="用户名 / 显示名 / 邮箱" @keyup.enter="searchCandidates" />
          </div>
          <div>
            <label class="label">任命角色</label>
            <select v-model="inviteRoleId" class="input">
              <option v-for="role in domainRoles" :key="role.id" :value="role.id">{{ role.name }}</option>
            </select>
          </div>
          <button type="button" class="btn" @click="searchCandidates">搜索</button>
        </div>
        <div v-if="candidates.length" class="grid gap-1 sm:grid-cols-2">
          <button v-for="c in candidates" :key="c.id" type="button" class="flex items-center justify-between rounded-lg border border-line-soft px-2.5 py-1.5 text-left text-[11.5px] hover:bg-canvas" @click="addMember(c.id)">
            <span>{{ candidateLabel(c) }}</span>
            <span class="text-brand">任命</span>
          </button>
        </div>

        <table class="w-full text-left text-[11.5px]">
          <thead class="text-[10px] uppercase tracking-wide text-slate-500"><tr><th class="py-1">成员</th><th class="py-1">角色</th><th class="py-1 text-right">操作</th></tr></thead>
          <tbody>
            <tr v-for="m in members" :key="m.id" class="border-t border-line-soft">
              <td class="py-1.5">{{ m.display_name }} <span class="font-mono text-[10px] text-slate-500">{{ m.username }} · {{ m.email_masked ?? '' }}</span></td>
              <td class="py-1.5">
                <select class="input sm:max-w-[180px]" :value="m.role_id" @change="changeMemberRole(m, Number(($event.target as HTMLSelectElement).value))">
                  <option v-for="role in domainRoles" :key="role.id" :value="role.id">{{ role.name }}</option>
                </select>
              </td>
              <td class="py-1.5 text-right"><button type="button" class="text-rose-600 hover:underline" @click="removeMember(m)">移出</button></td>
            </tr>
          </tbody>
        </table>

        <div class="rounded-xl border border-line-soft p-3">
          <div class="flex items-center justify-between">
            <p class="text-[12px] font-semibold text-ink">领域邀请码</p>
            <button type="button" class="btn" @click="issueInvite">签发邀请码（10 次 / 7 天）</button>
          </div>
          <p v-if="issuedInvite" class="mt-2 rounded-lg bg-emerald-50 px-2 py-1 font-mono text-[11px] text-emerald-700">邀请码：{{ issuedInvite.code }}（仅展示一次）</p>
          <ul class="mt-2 divide-y divide-line-soft text-[11px]">
            <li v-for="inv in invites" :key="inv.id" class="flex items-center gap-2 py-1.5">
              <span class="font-mono text-slate-600">{{ inv.code_prefix }}…</span>
              <span>{{ inv.role_code }}</span>
              <span class="text-slate-500">{{ inv.used_count }}/{{ inv.max_uses }}</span>
              <span class="flex-1" />
              <span v-if="inv.revoked_at" class="text-slate-400">已吊销</span>
              <button v-else type="button" class="text-rose-600 hover:underline" @click="revokeInvite(inv)">吊销</button>
            </li>
          </ul>
        </div>
      </div>
    </BaseModal>
  </div>
</template>
