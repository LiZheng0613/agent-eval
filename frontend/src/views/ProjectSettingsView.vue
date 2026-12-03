<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { workspaceApi } from '../api'
import { ApiError } from '../api/client'
import { useToastStore } from '../stores/toast'
import { useWorkspaceStore } from '../stores/workspace'
import type { ProjectMemberItem, ProjectTokenItem } from '../types'

const workspace = useWorkspaceStore()
const toast = useToastStore()

const members = ref<ProjectMemberItem[]>([])
const tokens = ref<ProjectTokenItem[]>([])
const loading = ref(false)
const saving = ref(false)
const issuedToken = ref('')

const memberForm = reactive({ user_id: 0, role_code: 'PROJECT_RUNNER' })
const tokenForm = reactive({ name: '', tier: 'viewer', scopes: ['project:read'] })
const configForm = reactive({
  max_concurrency: 5,
  trace_retention_days: 14,
  execution_retention_days: 30,
  task_retention_days: 30,
})

const READ_SCOPES = [
  'project:read',
  'dashboard:read',
  'case:read',
  'task:read',
  'execution:read',
  'prompt:read',
  'environment:read',
  'model:read',
  'capability:read',
  'caliber:read',
  'candidate:read',
  'stats:read',
  'maintenance:read',
]
const RUNNER_SCOPES = [
  ...READ_SCOPES,
  'case:create',
  'case:update',
  'case:delete',
  'case:import',
  'case:export',
  'case:debug',
  'task:create',
  'task:stop',
  'task:export',
  'execution:retry',
  'execution:export',
  'execution:annotate',
  'prompt:write',
  'environment:write',
  'capability:execute',
  'candidate:triage',
  'candidate:promote',
  'case_flow:pull',
  'case_flow:promote_submit',
]
const MAINTAINER_SCOPES = [
  ...RUNNER_SCOPES,
  'case:review',
  'case:freeze',
  'case:rollback',
  'case:tier_golden',
  'task:delete',
  'prompt:rollback',
  'environment:secret_read',
  'model:secret_read',
  'model:write',
  'model:test',
  'env:manage_shared',
  'capability:write',
  'caliber:write',
  'maintenance:write',
  'case_flow:promote_approve',
]
const TIER_SCOPES: Record<string, string[]> = {
  viewer: READ_SCOPES,
  runner: RUNNER_SCOPES,
  maintainer: MAINTAINER_SCOPES,
}
const TIER_OPTIONS = [
  { value: 'viewer', label: '只读查询' },
  { value: 'runner', label: '运行与调试' },
  { value: 'maintainer', label: '维护管理' },
]
const SCOPES = MAINTAINER_SCOPES

function applyTier(): void {
  tokenForm.scopes = [...(TIER_SCOPES[tokenForm.tier] ?? READ_SCOPES)]
}

function toggleScope(code: string): void {
  tokenForm.scopes = tokenForm.scopes.includes(code)
    ? tokenForm.scopes.filter((item) => item !== code)
    : [...tokenForm.scopes, code]
}

const project = computed(() => workspace.currentProject)
const canManage = computed(() => workspace.can('project:manage'))
const canMembers = computed(() => workspace.can('project:members:manage'))
const canTokens = computed(() => workspace.can('project:tokens:manage'))

const ROLE_OPTIONS = [
  { value: 'PROJECT_OWNER', label: '项目负责人' },
  { value: 'PROJECT_MAINTAINER', label: '项目维护者' },
  { value: 'PROJECT_RUNNER', label: '项目执行者' },
  { value: 'PROJECT_VIEWER', label: '项目观察者' },
]

async function load(): Promise<void> {
  if (!project.value) return
  loading.value = true
  try {
    const id = project.value.id
    configForm.max_concurrency = project.value.max_concurrency
    configForm.trace_retention_days = project.value.trace_retention_days
    configForm.execution_retention_days = project.value.execution_retention_days
    configForm.task_retention_days = project.value.task_retention_days
    const [memberRows, tokenRows] = await Promise.all([
      canMembers.value ? workspaceApi.members(id) : Promise.resolve([]),
      canTokens.value ? workspaceApi.tokens(id) : Promise.resolve([]),
    ])
    members.value = memberRows
    tokens.value = tokenRows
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

async function addMember(): Promise<void> {
  if (!project.value || !memberForm.user_id) {
    toast.error('请填写用户 ID')
    return
  }
  try {
    await workspaceApi.addMember(project.value.id, {
      user_id: Number(memberForm.user_id),
      role_code: memberForm.role_code,
    })
    memberForm.user_id = 0
    await load()
    toast.success('成员已添加')
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '添加成员失败')
  }
}

async function removeMember(member: ProjectMemberItem): Promise<void> {
  if (!project.value) return
  try {
    await workspaceApi.removeMember(project.value.id, member.id)
    await load()
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '移除成员失败')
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
    const result = await workspaceApi.createToken(project.value.id, {
      name: tokenForm.name.trim(),
      scopes: [...tokenForm.scopes],
    })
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

onMounted(load)
</script>

<template>
  <section class="space-y-5">
    <header class="flex flex-wrap items-end justify-between gap-3">
      <div>
        <h1 class="text-[22px] font-semibold tracking-[-0.02em] text-ink">项目设置</h1>
        <p class="mt-1 text-[12px] text-slate-500">
          {{ project?.name }}（{{ project?.code }}）· {{ project?.stage }}
        </p>
      </div>
    </header>

    <div class="grid gap-5 xl:grid-cols-2">
      <div class="rounded-tile border border-line bg-white p-5 shadow-rail">
        <h2 class="text-[14px] font-semibold text-ink">配额与留存</h2>
        <div class="mt-4 grid gap-3 sm:grid-cols-2">
          <label class="text-[12px] text-slate-600">
            最大并发
            <input v-model.number="configForm.max_concurrency" class="input mt-1" type="number" min="1" />
          </label>
          <label class="text-[12px] text-slate-600">
            Trace 留存天数
            <input v-model.number="configForm.trace_retention_days" class="input mt-1" type="number" min="1" />
          </label>
          <label class="text-[12px] text-slate-600">
            执行记录留存天数
            <input v-model.number="configForm.execution_retention_days" class="input mt-1" type="number" min="1" />
          </label>
          <label class="text-[12px] text-slate-600">
            任务留存天数
            <input v-model.number="configForm.task_retention_days" class="input mt-1" type="number" min="1" />
          </label>
        </div>
        <button class="btn-primary btn-sm mt-4" :disabled="!canManage || saving" @click="saveConfig">
          保存配置
        </button>
      </div>

      <div class="rounded-tile border border-line bg-white p-5 shadow-rail">
        <h2 class="text-[14px] font-semibold text-ink">项目成员</h2>
        <div v-if="canMembers" class="mt-3 flex flex-wrap items-end gap-2">
          <label class="text-[12px] text-slate-600">
            用户 ID
            <input v-model.number="memberForm.user_id" class="input mt-1 w-28" type="number" min="1" />
          </label>
          <label class="text-[12px] text-slate-600">
            项目角色
            <select v-model="memberForm.role_code" class="input mt-1 w-40">
              <option v-for="role in ROLE_OPTIONS" :key="role.value" :value="role.value">
                {{ role.label }}
              </option>
            </select>
          </label>
          <button class="btn-primary btn-sm" @click="addMember">添加成员</button>
        </div>
        <ul class="mt-4 divide-y divide-line-soft text-[12px]">
          <li v-for="member in members" :key="member.id" class="flex items-center justify-between py-2">
            <span>
              <strong class="text-ink">{{ member.display_name }}</strong>
              <span class="ml-2 text-slate-500">@{{ member.username }}</span>
            </span>
            <span class="flex items-center gap-2">
              <span class="rounded-full bg-slate-100 px-2 py-0.5 text-[10px] text-slate-600">
                {{ member.role_name }}
              </span>
              <button
                v-if="canMembers"
                class="text-[11px] text-rose-600 hover:underline"
                @click="removeMember(member)"
              >
                移除
              </button>
            </span>
          </li>
          <li v-if="!loading && members.length === 0" class="py-3 text-slate-500">暂无成员</li>
        </ul>
      </div>

      <div class="rounded-tile border border-line bg-white p-5 shadow-rail xl:col-span-2">
        <h2 class="text-[14px] font-semibold text-ink">API Token</h2>
        <div v-if="canTokens" class="mt-3 space-y-3">
          <div class="flex flex-wrap items-end gap-2">
            <label class="text-[12px] text-slate-600">
              名称
              <input v-model="tokenForm.name" class="input mt-1 w-52" placeholder="如 ci-pipeline" />
            </label>
            <label class="text-[12px] text-slate-600">
              权限档位
              <select v-model="tokenForm.tier" class="input mt-1 w-40" @change="applyTier">
                <option v-for="tier in TIER_OPTIONS" :key="tier.value" :value="tier.value">
                  {{ tier.label }}
                </option>
              </select>
            </label>
            <button
              class="btn-primary btn-sm"
              :disabled="tokenForm.scopes.length === 0"
              @click="createToken"
            >
              签发令牌
            </button>
          </div>
          <details class="rounded-lg border border-line-soft px-3 py-2">
            <summary class="cursor-pointer text-[11px] text-slate-600">
              细粒度权限（已选 {{ tokenForm.scopes.length }} 项，至少 1 项）
            </summary>
            <div class="mt-2 grid grid-cols-2 gap-x-4 gap-y-1 md:grid-cols-3">
              <label
                v-for="code in SCOPES"
                :key="code"
                class="flex items-center gap-2 text-[11px] text-slate-600"
              >
                <input
                  type="checkbox"
                  :checked="tokenForm.scopes.includes(code)"
                  @change="toggleScope(code)"
                />
                <span class="font-mono">{{ code }}</span>
              </label>
            </div>
          </details>
        </div>
        <div
          v-if="issuedToken"
          class="mt-3 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-[12px] text-amber-900"
        >
          明文令牌仅显示一次：<code class="break-all font-mono">{{ issuedToken }}</code>
        </div>
        <ul class="mt-4 divide-y divide-line-soft text-[12px]">
          <li v-for="token in tokens" :key="token.id" class="flex items-center justify-between py-2">
            <span>
              <strong class="text-ink">{{ token.name }}</strong>
              <span class="ml-2 font-mono text-[11px] text-slate-500">{{ token.token_prefix }}…</span>
              <span v-if="token.revoked_at" class="ml-2 text-[10px] text-rose-600">已吊销</span>
            </span>
            <button
              v-if="canTokens && !token.revoked_at"
              class="text-[11px] text-rose-600 hover:underline"
              @click="revokeToken(token)"
            >
              吊销
            </button>
          </li>
          <li v-if="!loading && tokens.length === 0" class="py-3 text-slate-500">暂无令牌</li>
        </ul>
      </div>
    </div>
  </section>
</template>
