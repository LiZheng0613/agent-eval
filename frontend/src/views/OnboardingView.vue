<script setup lang="ts">
/**
 * 项目与领域中心（ARCH-001 §6.2 / §10）：
 * 零项目欢迎引导 + 邀请码一键兑换 + 加入 / 晋升 / 多领域主管申请目录 + 新业务域注册 + 我的申请记录。
 */
import { computed, onMounted, ref } from 'vue'
import { ApiError } from '../api/client'
import { onboardingApi } from '../api/onboarding'
import PageHeader from '../components/PageHeader.vue'
import { useToastStore } from '../stores/toast'
import { useWorkspaceStore } from '../stores/workspace'
import type {
  DirectoryEntry,
  DirectoryProject,
  DomainRegistrationItem,
  JoinRequestItem,
  WorkspaceDirectory,
  WorkspaceRole,
} from '../types'
import { applyJoinOutcomeToSelection, submitProjectJoinRequests } from '../utils/joinRequests'
import SelectButton from '../components/SelectButton.vue'

const toast = useToastStore()
const workspace = useWorkspaceStore()

const directory = ref<WorkspaceDirectory | null>(null)
const roles = ref<{ PROJECT: WorkspaceRole[]; DOMAIN: WorkspaceRole[] }>({ PROJECT: [], DOMAIN: [] })
const myRequests = ref<JoinRequestItem[]>([])
const visibleJoinRequests = computed(() =>
  myRequests.value.filter((item) =>
    item.target_type === 'DOMAIN' ? item.domain_id != null : item.project_id != null,
  ),
)
const registrations = ref<DomainRegistrationItem[]>([])
const loading = ref(false)
const busy = ref(false)

const inviteCode = ref('')
const selectedProjects = ref<number[]>([])
const selectedProjectRole = ref<number | null>(null)
const selectedDomains = ref<number[]>([])
const selectedDomainRole = ref<number | null>(null)
const reason = ref('')

// 新业务域注册表单
const regCode = ref('')
const regName = ref('')
const regStages = ref<string[]>(['DEV', 'QA'])
const regReason = ref('')
const codePreview = computed(() => {
  const code = regCode.value.trim().toLowerCase()
  if (!code) return '—'
  const selected = ['DEV', 'QA'].filter((stage) => regStages.value.includes(stage))
  if (!selected.length) return '请选择团队'
  return selected.map((stage) => `${code}-${stage.toLowerCase()}`).join(' / ')
})

const zeroProject = computed(() => workspace.projects.length === 0)
const projects = computed<DirectoryProject[]>(() => directory.value?.projects ?? [])
const domains = computed<DirectoryEntry[]>(() => directory.value?.domains ?? [])
// R1-A42 / R1-D11：待审批徽章统计入组/升权申请与新项目注册两项 PENDING 的准确并集。
const pendingRequestCount = computed(() => {
  const ids = new Set<number>()
  for (const item of visibleJoinRequests.value) {
    if (item.status === 'PENDING') ids.add(item.id)
  }
  for (const item of registrations.value) {
    if (item.status === 'PENDING') ids.add(item.id)
  }
  return ids.size
})

function dedupeRows<T extends { id: number }>(rows: T[]): T[] {
  const seen = new Set<number>()
  return rows.filter((row) => {
    if (seen.has(row.id)) return false
    seen.add(row.id)
    return true
  })
}

async function loadAll(): Promise<void> {
  loading.value = true
  try {
    const [dir, projectRoles, domainRoles, mine, regs] = await Promise.all([
      onboardingApi.directory(),
      onboardingApi.roles('PROJECT'),
      onboardingApi.roles('DOMAIN'),
      onboardingApi.joinRequests.mine(),
      onboardingApi.domainRegistrations.list(),
    ])
    directory.value = dir
    roles.value = { PROJECT: projectRoles, DOMAIN: domainRoles }
    myRequests.value = dedupeRows(mine)
    registrations.value = dedupeRows(regs)
    selectedProjectRole.value = projectRoles.find((r) => r.code === 'PROJECT_RUNNER')?.id ?? projectRoles[0]?.id ?? null
    selectedDomainRole.value = domainRoles.find((r) => r.code === 'DOMAIN_VIEWER')?.id ?? domainRoles[0]?.id ?? null
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '加载目录失败')
  } finally {
    loading.value = false
  }
}

onMounted(loadAll)

async function redeem(): Promise<void> {
  const code = inviteCode.value.trim()
  if (!code || busy.value) return
  busy.value = true
  try {
    const result = await onboardingApi.invites.redeem(code)
    toast.success(`已加入${result.target_type === 'DOMAIN' ? '项目' : '团队'}，角色：${result.role_code}`)
    inviteCode.value = ''
    await workspace.loadWorkspaces()
    await loadAll()
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '邀请码兑换失败')
  } finally {
    busy.value = false
  }
}

async function submitJoinRequests(): Promise<void> {
  if (busy.value) return
  if (!selectedProjects.value.length && !selectedDomains.value.length) {
    toast.error('请先选择要加入的团队或项目')
    return
  }
  busy.value = true
  const reasonText = reason.value.trim()
  const requestedRoleId = selectedProjectRole.value as number
  try {
    // AUDIT-033：按项目逐条容错（Promise.allSettled）——成功项立即移出选中列表，
    // 失败项保留并逐条提示，不再因单项失败让后续项目被后端 dedupe 409 锁死。
    if (selectedProjects.value.length && requestedRoleId) {
      const outcome = await submitProjectJoinRequests(
        (payload) => onboardingApi.joinRequests.create(payload),
        selectedProjects.value.map((projectId) => ({ projectId, requestedRoleId, reason: reasonText })),
      )
      selectedProjects.value = applyJoinOutcomeToSelection(selectedProjects.value, outcome)
      if (outcome.succeeded.length) toast.success(`已提交 ${outcome.succeeded.length} 份团队加入申请，等待负责人审批`)
      for (const failure of outcome.failed) {
        const name = projects.value.find((item) => item.id === failure.projectId)?.name ?? `项目 #${failure.projectId}`
        toast.error(`${name}：${failure.message}`)
      }
    }
    if (selectedDomains.value.length) {
      // 业务域申请走单次请求（后端单事务），与团队申请部分失败无关，照常提交
      const result = await onboardingApi.joinRequests.create({
        target_type: 'DOMAIN',
        requested_role_id: selectedDomainRole.value as number,
        domain_ids: selectedDomains.value,
        reason: reasonText || null,
      })
      toast.success(`已提交 ${result.count} 份业务域申请，等待负责人审批`)
      selectedDomains.value = []
    }
    // E-08：项目与业务域两个分支都完成后再清空理由，避免先清空导致业务域申请丢失原因。
    if (!selectedProjects.value.length && !selectedDomains.value.length) {
      reason.value = ''
    }
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '提交申请失败')
  } finally {
    // 无论全部成功还是部分失败都刷新「我的申请」与目录 pending 标记
    busy.value = false
    await refreshRequestsAndDirectory()
  }
}

/** 刷新我的申请（入组/升权 + 新建项目）与目录（pending 标记）；失败只提示，不影响已完成的提交结果。 */
async function refreshRequestsAndDirectory(): Promise<void> {
  try {
    const [mine, regs, dir] = await Promise.all([
      onboardingApi.joinRequests.mine(),
      onboardingApi.domainRegistrations.list(),
      onboardingApi.directory(),
    ])
    myRequests.value = dedupeRows(mine)
    registrations.value = dedupeRows(regs)
    directory.value = dir
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '刷新申请记录失败')
  }
}

async function cancelRequest(id: number): Promise<void> {
  try {
    await onboardingApi.joinRequests.cancel(id)
    await refreshRequestsAndDirectory()
    toast.success('已撤销申请')
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '撤销失败')
  }
}

async function cancelRegistration(id: number): Promise<void> {
  try {
    await onboardingApi.domainRegistrations.cancel(id)
    await refreshRequestsAndDirectory()
    toast.success('已撤销新建项目申请')
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '撤销失败')
  }
}

async function submitRegistration(): Promise<void> {
  if (!regCode.value.trim() || !regName.value.trim()) {
    toast.error('请填写项目编码与名称')
    return
  }
  if (!regStages.value.length) {
    toast.error('请至少选择一个团队（DEV / QA）')
    return
  }
  busy.value = true
  try {
    await onboardingApi.domainRegistrations.create({
      domain_code: regCode.value.trim(),
      domain_name: regName.value.trim(),
      stages: regStages.value,
      reason: regReason.value || null,
    })
    toast.success('新建项目申请已提交，等待平台管理员审批')
    regCode.value = ''
    regName.value = ''
    regStages.value = ['DEV', 'QA']
    regReason.value = ''
    await refreshRequestsAndDirectory()
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '提交失败')
  } finally {
    busy.value = false
  }
}

function toggle<T>(list: T[], value: T): void {
  const index = list.indexOf(value)
  if (index >= 0) list.splice(index, 1)
  else list.push(value)
}

const statusLabel: Record<string, string> = {
  PENDING: '待审批',
  APPROVED: '已通过',
  REJECTED: '已拒绝',
  CANCELLED: '已撤销',
  WITHDRAWN: '已撤销',
  EXPIRED: '已过期',
  STALE: '已失效',
  CHANGES_REQUESTED: '需修改',
  RESUBMITTED: '待审批',
}
</script>

<template>
  <div class="space-y-5">
    <PageHeader
      eyebrow="ONBOARDING · 团队与项目中心"
      :title="zeroProject ? '欢迎加入，选择你的团队或项目' : '加入或新建'"
      description="凭邀请码加入，或从下方目录申请加入团队、申请项目角色与新建项目。"
    />

    <section class="card p-5">
      <div class="flex flex-col gap-2.5 sm:flex-row">
        <input v-model="inviteCode" class="input sm:flex-1" placeholder="输入团队或项目邀请码" @keyup.enter="redeem" />
        <button type="button" class="btn-primary shrink-0" :disabled="busy || !inviteCode.trim()" @click="redeem">兑换邀请码</button>
      </div>
    </section>

    <div v-if="loading" class="py-10 text-center text-xs text-slate-400">加载目录中…</div>

    <div v-else class="grid gap-6 xl:grid-cols-[1.2fr_1fr]">
      <section class="card p-5">
        <h2 class="panel-title">浏览目录并申请</h2>

        <div class="mt-4">
          <p class="label">申请加入 / 升权团队</p>
          <div class="grid max-h-56 gap-2 overflow-y-auto sm:grid-cols-2">
            <label
              v-for="item in projects"
              :key="item.id"
              class="flex min-w-0 cursor-pointer flex-wrap items-center gap-1.5 rounded-lg border border-line-soft px-2.5 py-2 text-xs hover:bg-canvas"
            >
              <input type="checkbox" class="shrink-0" :checked="selectedProjects.includes(item.id)" :disabled="item.pending" @change="toggle(selectedProjects, item.id)" />
              <span class="min-w-0 flex-1 truncate font-medium text-ink-soft" :title="`${item.name} (${item.code})`">{{ item.name }}</span>
              <span class="shrink-0 rounded-full px-1.5 py-0.5 text-[10.5px] font-semibold" :class="item.stage === 'QA' ? 'bg-violet-50 text-violet-700' : 'bg-sky-50 text-sky-700'">{{ item.stage }}</span>
              <!-- 已是成员的团队仍可勾选发起 UPGRADE（角色升权）申请；仅待审批中禁止重复提交 -->
              <span v-if="item.joined" class="shrink-0 text-[10.5px] text-emerald-600">已加入 · 可申请升权</span>
              <span v-else-if="item.pending" class="shrink-0 text-[10.5px] text-amber-600">待审批</span>
            </label>
          </div>
          <div class="mt-2.5 flex items-center gap-2">
            <span class="shrink-0 text-xs text-slate-500">团队角色</span>
            <select v-model="selectedProjectRole" class="input !w-52 !py-1.5 text-xs">
              <SelectButton />
              <option v-for="role in roles.PROJECT" :key="role.id" :value="role.id">{{ role.name }}</option>
            </select>
          </div>
        </div>

        <div class="mt-4">
          <p class="label">申请项目角色</p>
          <div class="grid gap-2 sm:grid-cols-2">
            <label
              v-for="item in domains"
              :key="item.id"
              class="flex min-w-0 cursor-pointer items-center gap-2 rounded-lg border border-line-soft px-2.5 py-2 text-xs hover:bg-canvas"
            >
              <input type="checkbox" class="shrink-0" :checked="selectedDomains.includes(item.id)" @change="toggle(selectedDomains, item.id)" />
              <span class="min-w-0 flex-1 truncate text-ink-soft">{{ item.name }}</span>
              <span class="shrink-0 font-mono text-[11px] text-slate-500">{{ item.code }}</span>
              <span class="shrink-0 text-[11px] text-slate-400">{{ item.member_count }} 人</span>
            </label>
          </div>
          <div class="mt-2 flex items-center gap-2">
            <span class="text-[11px] text-slate-500">项目角色</span>
            <select v-model="selectedDomainRole" class="input sm:max-w-xs">
              <SelectButton />
              <option v-for="role in roles.DOMAIN" :key="role.id" :value="role.id">{{ role.name }}</option>
            </select>
          </div>
        </div>

        <textarea v-model="reason" class="input mt-3" rows="2" placeholder="申请理由（可选）" />
        <div class="mt-3 flex justify-end">
          <button type="button" class="btn-primary" :disabled="busy" @click="submitJoinRequests">提交申请</button>
        </div>
      </section>

      <div class="space-y-6">
        <section class="card p-5">
          <h2 class="text-[13.5px] font-semibold text-ink">新建项目</h2>
          <p class="mt-1 text-[10.5px] text-slate-500">审批通过后自动创建项目及所选 DEV / QA 团队，并将你设为项目负责人。</p>
          <div class="mt-3 grid gap-2">
            <input v-model="regCode" class="input" placeholder="项目编码，如 ask-risk" />
            <p class="text-[10px] text-slate-500">团队预览：<span class="font-mono">{{ codePreview }}</span></p>
            <input v-model="regName" class="input" placeholder="项目名称，如 问险" maxlength="128" />
            <div class="flex items-center gap-3 text-[11.5px]">
              <label class="flex items-center gap-1.5"><input v-model="regStages" type="checkbox" value="DEV" /> 开发团队 DEV</label>
              <label class="flex items-center gap-1.5"><input v-model="regStages" type="checkbox" value="QA" /> 测试团队 QA</label>
            </div>
            <p class="text-[10px] text-slate-500">至少选择一个团队；两个都不选将无法提交。</p>
            <textarea v-model="regReason" class="input" rows="2" placeholder="申请理由（可选）" />
            <button type="button" class="btn-primary" :disabled="busy" @click="submitRegistration">提交新建项目</button>
          </div>
        </section>

        <section class="card p-5">
          <h2 class="text-[13.5px] font-semibold text-ink">我的申请记录 <span v-if="pendingRequestCount" class="rounded-full bg-amber-50 px-2 py-0.5 text-[10px] font-semibold text-amber-700">{{ pendingRequestCount }} 待审批</span></h2>
          <ul class="mt-2 divide-y divide-line-soft text-[11.5px]">
            <li v-if="!visibleJoinRequests.length && !registrations.length" class="py-3 text-center text-slate-400">暂无申请</li>
            <li v-for="item in visibleJoinRequests" :key="`j${item.id}`" class="flex items-center gap-2 py-2">
              <span class="font-mono text-[9.5px] text-slate-500">{{ item.target_type === 'DOMAIN' ? `项目 #${item.domain_id}` : `团队 #${item.project_id}` }}</span>
              <span class="flex-1 truncate">{{ item.request_kind === 'UPGRADE' ? '角色升权' : '加入' }}<template v-if="item.requested_role_code"> · {{ item.requested_role_code }}</template></span>
              <span class="rounded-full px-2 py-0.5 text-[9.5px] font-semibold" :class="item.status === 'PENDING' ? 'bg-amber-50 text-amber-700' : item.status === 'APPROVED' ? 'bg-emerald-50 text-emerald-700' : 'bg-slate-100 text-slate-500'">
                {{ statusLabel[item.status] ?? item.status }}
              </span>
              <button v-if="item.status === 'PENDING'" type="button" class="btn-danger btn-xs shrink-0" @click="cancelRequest(item.id)">撤销</button>
            </li>
            <li v-for="item in registrations" :key="`r${item.id}`" class="flex items-center gap-2 py-2">
              <span class="font-mono text-[9.5px] text-slate-500">新项目 {{ item.domain_code }}</span>
              <span class="flex-1 truncate">{{ item.domain_name }}</span>
              <span class="rounded-full px-2 py-0.5 text-[9.5px] font-semibold" :class="item.status === 'PENDING' ? 'bg-amber-50 text-amber-700' : item.status === 'APPROVED' ? 'bg-emerald-50 text-emerald-700' : 'bg-slate-100 text-slate-500'">
                {{ statusLabel[item.status] ?? item.status }}
              </span>
              <button v-if="item.status === 'PENDING'" type="button" class="btn-danger btn-xs shrink-0" @click="cancelRegistration(item.id)">撤销</button>
            </li>
          </ul>
        </section>
      </div>
    </div>
  </div>
</template>
