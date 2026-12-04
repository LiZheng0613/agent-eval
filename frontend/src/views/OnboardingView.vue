<script setup lang="ts">
/**
 * 项目与领域中心（ARCH-001 §6.2 / §10）：
 * 零项目欢迎引导 + 邀请码一键兑换 + 加入 / 晋升 / 多领域主管申请目录 + 新业务域注册 + 我的申请记录。
 */
import { computed, onMounted, ref } from 'vue'
import { ApiError } from '../api/client'
import { onboardingApi } from '../api/onboarding'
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

const toast = useToastStore()
const workspace = useWorkspaceStore()

const directory = ref<WorkspaceDirectory | null>(null)
const roles = ref<{ PROJECT: WorkspaceRole[]; DOMAIN: WorkspaceRole[] }>({ PROJECT: [], DOMAIN: [] })
const myRequests = ref<JoinRequestItem[]>([])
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
const codePreview = computed(() => (regCode.value.trim() ? `${regCode.value.trim().toLowerCase()}-dev / ${regCode.value.trim().toLowerCase()}-qa` : '—'))

const zeroProject = computed(() => workspace.projects.length === 0)
const projects = computed<DirectoryProject[]>(() => directory.value?.projects ?? [])
const domains = computed<DirectoryEntry[]>(() => directory.value?.domains ?? [])
const pendingRequests = computed(() => myRequests.value.filter((r) => r.status === 'PENDING'))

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
    myRequests.value = mine
    registrations.value = regs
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
    toast.success(`已加入${result.target_type === 'DOMAIN' ? '业务域' : '项目'}，角色：${result.role_code}`)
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
    toast.error('请先选择要加入的项目或业务域')
    return
  }
  busy.value = true
  let count = 0
  try {
    if (selectedProjects.value.length) {
      for (const projectId of selectedProjects.value) {
        await onboardingApi.joinRequests.create({
          target_type: 'PROJECT',
          requested_role_id: selectedProjectRole.value as number,
          project_id: projectId,
          reason: reason.value || null,
        })
        count += 1
      }
    }
    if (selectedDomains.value.length) {
      const result = await onboardingApi.joinRequests.create({
        target_type: 'DOMAIN',
        requested_role_id: selectedDomainRole.value as number,
        domain_ids: selectedDomains.value,
        reason: reason.value || null,
      })
      count += result.count
    }
    toast.success(`已提交 ${count} 份申请，等待对应负责人审批`)
    selectedProjects.value = []
    selectedDomains.value = []
    reason.value = ''
    myRequests.value = await onboardingApi.joinRequests.mine()
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '提交申请失败')
  } finally {
    busy.value = false
  }
}

async function cancelRequest(id: number): Promise<void> {
  try {
    await onboardingApi.joinRequests.cancel(id)
    myRequests.value = await onboardingApi.joinRequests.mine()
    toast.success('已撤销申请')
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '撤销失败')
  }
}

async function cancelRegistration(id: number): Promise<void> {
  try {
    await onboardingApi.domainRegistrations.cancel(id)
    registrations.value = await onboardingApi.domainRegistrations.list()
    toast.success('已撤销新业务域注册申请')
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '撤销失败')
  }
}

async function submitRegistration(): Promise<void> {
  if (!regCode.value.trim() || !regName.value.trim()) {
    toast.error('请填写业务域编码与名称')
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
    toast.success('新业务域注册申请已提交，等待平台管理员审批')
    regCode.value = ''
    regName.value = ''
    regReason.value = ''
    registrations.value = await onboardingApi.domainRegistrations.list()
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

const statusLabel: Record<string, string> = { PENDING: '待审批', APPROVED: '已通过', REJECTED: '已拒绝', CANCELLED: '已撤销' }
</script>

<template>
  <div class="space-y-6">
    <section class="card p-5">
      <p class="eyebrow">Onboarding</p>
      <h1 class="mt-1 text-lg font-semibold text-ink">
        {{ zeroProject ? '欢迎加入，先选择你的项目或业务域' : '加入 / 晋升 / 注册新项目' }}
      </h1>
      <p class="mt-1 text-xs leading-relaxed text-slate-500">
        三条自助路径：凭邀请码一键加入；浏览目录申请加入项目 / 领域或申请角色晋升（多领域主管申请按域拆单，由各域负责人独立审批）；提交新业务域注册申请。
      </p>
      <div class="mt-4 flex flex-col gap-2 sm:flex-row">
        <input v-model="inviteCode" class="input sm:flex-1" placeholder="输入项目或领域邀请码" @keyup.enter="redeem" />
        <button type="button" class="btn-primary" :disabled="busy || !inviteCode.trim()" @click="redeem">一键兑换</button>
      </div>
    </section>

    <div v-if="loading" class="py-10 text-center text-xs text-slate-400">加载目录中…</div>

    <div v-else class="grid gap-6 xl:grid-cols-[1.2fr_1fr]">
      <section class="card p-5">
        <h2 class="text-[13.5px] font-semibold text-ink">浏览目录并申请</h2>
        <p class="mt-1 text-[10.5px] text-slate-500">目录仅公开名称 / 编码 / 阶段 / 人数 / 负责人展示名，不含任何个人信息。</p>

        <div class="mt-4">
          <p class="label">申请加入 / 晋升项目（可多选；已是成员的项目将提交角色晋升申请）</p>
          <div class="grid max-h-56 gap-1.5 overflow-y-auto sm:grid-cols-2">
            <label
              v-for="item in projects"
              :key="item.id"
              class="flex cursor-pointer items-center gap-2 rounded-lg border border-line-soft px-2.5 py-1.5 text-[11.5px] hover:bg-canvas"
            >
              <input type="checkbox" :checked="selectedProjects.includes(item.id)" :disabled="item.pending" @change="toggle(selectedProjects, item.id)" />
              <span class="font-mono text-[9.5px] text-slate-500">{{ item.code }}</span>
              <span class="flex-1 truncate text-ink-soft">{{ item.name }}</span>
              <span class="rounded-full px-1.5 py-0.5 text-[9px] font-semibold" :class="item.stage === 'QA' ? 'bg-violet-50 text-violet-700' : 'bg-sky-50 text-sky-700'">{{ item.stage }}</span>
              <!-- 已是成员的项目仍可勾选发起 UPGRADE（角色晋升）申请；仅待审批中禁止重复提交 -->
              <span v-if="item.joined" class="text-[9px] text-emerald-600">已加入 · 可申请晋升</span>
              <span v-else-if="item.pending" class="text-[9px] text-amber-600">待审批</span>
            </label>
          </div>
          <div class="mt-2 flex items-center gap-2">
            <span class="text-[11px] text-slate-500">申请角色</span>
            <select v-model="selectedProjectRole" class="input sm:max-w-xs">
              <option v-for="role in roles.PROJECT" :key="role.id" :value="role.id">{{ role.name }}</option>
            </select>
          </div>
        </div>

        <div class="mt-4">
          <p class="label">申请业务域角色（多领域主管申请：按域拆单）</p>
          <div class="grid gap-1.5 sm:grid-cols-2">
            <label
              v-for="item in domains"
              :key="item.id"
              class="flex cursor-pointer items-center gap-2 rounded-lg border border-line-soft px-2.5 py-1.5 text-[11.5px] hover:bg-canvas"
            >
              <input type="checkbox" :checked="selectedDomains.includes(item.id)" @change="toggle(selectedDomains, item.id)" />
              <span class="flex-1 truncate text-ink-soft">{{ item.name }}</span>
              <span class="font-mono text-[9.5px] text-slate-500">{{ item.code }}</span>
              <span class="text-[9px] text-slate-400">{{ item.member_count }} 人</span>
            </label>
          </div>
          <div class="mt-2 flex items-center gap-2">
            <span class="text-[11px] text-slate-500">申请领域角色</span>
            <select v-model="selectedDomainRole" class="input sm:max-w-xs">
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
          <h2 class="text-[13.5px] font-semibold text-ink">注册新业务域</h2>
          <p class="mt-1 text-[10.5px] text-slate-500">审批通过后自动创建业务域与 DEV / QA 项目，并将你设为领域负责人。</p>
          <div class="mt-3 grid gap-2">
            <input v-model="regCode" class="input" placeholder="业务域编码，如 ask-risk" />
            <p class="text-[10px] text-slate-500">项目预览：<span class="font-mono">{{ codePreview }}</span></p>
            <input v-model="regName" class="input" placeholder="业务域名称，如 问险" maxlength="128" />
            <div class="flex items-center gap-3 text-[11.5px]">
              <label class="flex items-center gap-1.5"><input v-model="regStages" type="checkbox" value="DEV" /> 开发空间 DEV</label>
              <label class="flex items-center gap-1.5"><input v-model="regStages" type="checkbox" value="QA" /> 测试空间 QA</label>
            </div>
            <textarea v-model="regReason" class="input" rows="2" placeholder="注册理由（可选）" />
            <button type="button" class="btn-primary" :disabled="busy" @click="submitRegistration">提交注册申请</button>
          </div>
        </section>

        <section class="card p-5">
          <h2 class="text-[13.5px] font-semibold text-ink">我的申请记录 <span v-if="pendingRequests.length" class="rounded-full bg-amber-50 px-2 py-0.5 text-[10px] font-semibold text-amber-700">{{ pendingRequests.length }} 待审批</span></h2>
          <ul class="mt-2 divide-y divide-line-soft text-[11.5px]">
            <li v-if="!myRequests.length && !registrations.length" class="py-3 text-center text-slate-400">暂无申请</li>
            <li v-for="item in myRequests" :key="`j${item.id}`" class="flex items-center gap-2 py-2">
              <span class="font-mono text-[9.5px] text-slate-500">{{ item.target_type === 'DOMAIN' ? `领域 #${item.domain_id}` : `项目 #${item.project_id}` }}</span>
              <span class="flex-1 truncate">{{ item.request_kind === 'UPGRADE' ? '角色晋升' : '加入' }} · {{ item.requested_role_code }}</span>
              <span class="rounded-full px-2 py-0.5 text-[9.5px] font-semibold" :class="item.status === 'PENDING' ? 'bg-amber-50 text-amber-700' : item.status === 'APPROVED' ? 'bg-emerald-50 text-emerald-700' : 'bg-slate-100 text-slate-500'">
                {{ statusLabel[item.status] ?? item.status }}
              </span>
              <button v-if="item.status === 'PENDING'" type="button" class="text-[10.5px] text-rose-600 hover:underline" @click="cancelRequest(item.id)">撤销</button>
            </li>
            <li v-for="item in registrations" :key="`r${item.id}`" class="flex items-center gap-2 py-2">
              <span class="font-mono text-[9.5px] text-slate-500">新域 {{ item.domain_code }}</span>
              <span class="flex-1 truncate">{{ item.domain_name }}</span>
              <span class="rounded-full px-2 py-0.5 text-[9.5px] font-semibold" :class="item.status === 'PENDING' ? 'bg-amber-50 text-amber-700' : item.status === 'APPROVED' ? 'bg-emerald-50 text-emerald-700' : 'bg-slate-100 text-slate-500'">
                {{ statusLabel[item.status] ?? item.status }}
              </span>
              <button v-if="item.status === 'PENDING'" type="button" class="text-[10.5px] text-rose-600 hover:underline" @click="cancelRegistration(item.id)">撤销</button>
            </li>
          </ul>
        </section>
      </div>
    </div>
  </div>
</template>
