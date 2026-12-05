<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { api } from '../api'
import { ApiError } from '../api/client'
import { useToastStore } from '../stores/toast'
import { matchesAnyKeyword } from '../utils/search'
import AccessTabs from './AccessTabs.vue'
import BaseModal from '../components/BaseModal.vue'
import type { Permission, Role, RoleDetail } from '../types'
import { usePermissions } from '../composables/usePermissions'
import { filterPermissionCodesByScope, rolePermissionProgress } from '../utils/rolePermissionProgress'

const toast = useToastStore()
const { canPlatform } = usePermissions()

type RoleScope = 'PLATFORM' | 'DOMAIN' | 'PROJECT'
const SCOPE_LABEL: Record<RoleScope, string> = { PLATFORM: '平台级角色', DOMAIN: '业务域级角色', PROJECT: '项目级角色' }

const roles = ref<Role[]>([])
const permissions = ref<Permission[]>([])
const selectedRole = ref<RoleDetail | null>(null)
const selectedCodes = ref<string[]>([])
const search = ref('')
const loading = ref(false)
const saving = ref(false)

const GROUP_DEFS = [
  { key: 'case', label: '用例资产', modules: ['case'] },
  { key: 'task', label: '批量任务', modules: ['task', 'execution'] },
  {
    key: 'asset',
    label: '资产与配置',
    modules: [
      'dashboard',
      'prompt',
      'environment',
      'model',
      'capability',
      'caliber',
      'candidate',
      'grader',
      'stats',
    ],
  },
  { key: 'system', label: '用户与系统', modules: ['user', 'role', 'audit', 'maintenance'] },
]

const KNOWN_MODULES = new Set(GROUP_DEFS.flatMap((g) => g.modules))

const roleIcons: Record<string, string> = {
  SYSTEM_ADMIN: 'M12 3l7 4v5c0 4.4-3 8.4-7 9-4-.6-7-4.6-7-9V7l7-4Z',
  PLATFORM_AUDITOR: 'm9 12 2 2 4-4M12 3l7 4v5c0 4.4-3 8.4-7 9-4-.6-7-4.6-7-9V7l7-4Z',
  PLATFORM_MEMBER: 'M12 12a4 4 0 1 0 0-8 4 4 0 0 0 0 8Zm-7 9a7 7 0 0 1 14 0',
  PROJECT_OWNER: 'M12 3l7 4v5c0 4.4-3 8.4-7 9-4-.6-7-4.6-7-9V7l7-4Z',
  PROJECT_MAINTAINER: 'm9 12 2 2 4-4M5 5h14v14H5z',
  PROJECT_RUNNER: 'M5 3v4M3 5h4M6 17v4m-2-2h4M13 3l2.5 6.5L22 12l-6.5 2.5L13 21l-2.5-6.5L4 12l6.5-2.5L13 3Z',
  PROJECT_VIEWER: 'M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7-10-7-10-7Z',
}

function errorMessage(exc: unknown): string {
  return exc instanceof ApiError ? exc.message : '操作失败，请稍后重试'
}

// ARCH-001 §3.1：权限树严格按所选角色作用域过滤（三类权限互斥）
const selectedScope = computed<RoleScope>(() =>
  selectedRole.value?.scope === 'DOMAIN' || selectedRole.value?.scope === 'PROJECT'
    ? (selectedRole.value.scope as RoleScope)
    : 'PLATFORM',
)
const scopedPermissions = computed(() =>
  permissions.value.filter((item) => (item.scope ?? 'PROJECT') === selectedScope.value),
)

const groups = computed(() => {
  const mapped = GROUP_DEFS.map((group) => {
    const items = scopedPermissions.value.filter(
      (item) =>
        group.modules.includes(item.module) &&
        matchesAnyKeyword(search.value, [item.name, item.code]),
    )
    const selected = items.filter((item) => selectedCodes.value.includes(item.code)).length
    return { ...group, items, selected, total: items.length }
  }).filter((group) => group.items.length > 0)

  const extraItems = scopedPermissions.value.filter(
    (item) =>
      !KNOWN_MODULES.has(item.module) &&
      matchesAnyKeyword(search.value, [item.name, item.code]),
  )
  if (extraItems.length > 0) {
    const selected = extraItems.filter((item) => selectedCodes.value.includes(item.code)).length
    mapped.push({
      key: 'other',
      label: '其他权限',
      modules: [...new Set(extraItems.map((item) => item.module))],
      items: extraItems,
      selected,
      total: extraItems.length,
    })
  }
  return mapped
})

const canWriteRole = computed(() => canPlatform('role:write'))
const isAdminRole = computed(() => selectedRole.value?.code === 'SYSTEM_ADMIN')
// ARCH-001 §3.2：SYSTEM_ADMIN 与 PLATFORM_MEMBER 为内置锁定角色
const isLockedRole = computed(() => Boolean(selectedRole.value?.locked) || isAdminRole.value || selectedRole.value?.code === 'PLATFORM_MEMBER')
// 锁定角色（含 PLATFORM_MEMBER 空权限底座）一律只读：不可勾选、不可保存
const isReadOnly = computed(() => isLockedRole.value || !canWriteRole.value)
const hasUnsavedChanges = computed(() => {
  if (!selectedRole.value) return false
  const orig = [...selectedRole.value.permission_codes].sort()
  const curr = [...selectedCodes.value].sort()
  if (orig.length !== curr.length) return true
  if (orig.some((code, idx) => code !== curr[idx])) return true
  // 业务域角色的 DEV / QA 派生角色变更同样属于未保存修改
  if (selectedScope.value === 'DOMAIN') {
    if ((devRoleId.value ?? null) !== (selectedRole.value.dev_role_id ?? null)) return true
    if ((qaRoleId.value ?? null) !== (selectedRole.value.qa_role_id ?? null)) return true
  }
  return false
})

// ARCH-001 尾项：分子取「已选权限 ∩ 当前 scope 权限」；仅 SYSTEM_ADMIN（持全平台全量权限）按全量统计，
// 保证 分子 <= 分母、进度环 <= 100%（修复超管显示 50+/11、>400%）
const progress = computed(() =>
  rolePermissionProgress(selectedCodes.value, permissions.value, selectedScope.value, { isAdmin: isAdminRole.value }),
)
const totalSelected = computed(() => progress.value.selected)
const progressTotal = computed(() => progress.value.total)
const isDomainRole = computed(() => selectedScope.value === 'DOMAIN')
const devRoleId = ref<number | null>(null)
const qaRoleId = ref<number | null>(null)
const projectRoleOptions = computed(() => roles.value.filter((role) => role.scope === 'PROJECT' && role.status === 'ACTIVE'))

function roleIcon(code: string): string {
  return roleIcons[code] ?? 'M4 7h16M4 12h10M4 17h7'
}

const roleSections = computed(() =>
  (['PLATFORM', 'DOMAIN', 'PROJECT'] as RoleScope[]).map((scope) => ({
    scope,
    label: SCOPE_LABEL[scope],
    items: roles.value.filter((role) => (role.scope ?? 'PLATFORM') === scope),
  })),
)

function isChecked(code: string): boolean {
  return selectedCodes.value.includes(code)
}

async function loadRoles(): Promise<void> {
  try {
    roles.value = await api.roles.list()
    const preferred =
      roles.value.find((role) => role.code === 'SYSTEM_ADMIN') ?? roles.value[0]
    if (preferred) await selectRole(preferred.id)
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

async function selectRole(roleId: number): Promise<void> {
  loading.value = true
  try {
    const detail = await api.roles.get(roleId)
    selectedRole.value = detail
    selectedCodes.value = [...detail.permission_codes]
    devRoleId.value = detail.dev_role_id ?? null
    qaRoleId.value = detail.qa_role_id ?? null
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    loading.value = false
  }
}

function toggleCode(code: string): void {
  if (isReadOnly.value) return
  selectedCodes.value = isChecked(code)
    ? selectedCodes.value.filter((item) => item !== code)
    : [...selectedCodes.value, code]
}

function toggleGroup(modules: string[]): void {
  if (isReadOnly.value) return
  const items = scopedPermissions.value.filter((item) => modules.includes(item.module))
  const allChecked = items.every((item) => selectedCodes.value.includes(item.code))
  const codes = new Set(items.map((item) => item.code))
  selectedCodes.value = allChecked
    ? selectedCodes.value.filter((code) => !codes.has(code))
    : [...new Set([...selectedCodes.value, ...codes])]
}

async function save(): Promise<void> {
  if (!selectedRole.value || isReadOnly.value) return
  saving.value = true
  try {
    let detail = await api.roles.setPermissions(selectedRole.value.id, selectedCodes.value)
    if (isDomainRole.value) {
      detail = await api.roles.update(selectedRole.value.id, {
        dev_role_id: devRoleId.value,
        qa_role_id: qaRoleId.value,
        update_derived_roles: true,
      })
      detail = await api.roles.get(selectedRole.value.id)
    }
    selectedRole.value = detail
    selectedCodes.value = [...detail.permission_codes]
    devRoleId.value = detail.dev_role_id ?? null
    qaRoleId.value = detail.qa_role_id ?? null
    toast.success('权限已保存；降权 / 禁用角色的关联用户会话已失效')
    roles.value = await api.roles.list()
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    saving.value = false
  }
}

// ---- 新建 / 复制 / 删除弹窗（ARCH-001 §10）----
const createOpen = ref(false)
const createMode = ref<'create' | 'copy'>('create')
const createForm = ref<{ scope: RoleScope; code: string; name: string; description: string; permission_codes: string[]; dev_role_id: number | null; qa_role_id: number | null }>({
  scope: 'PROJECT',
  code: '',
  name: '',
  description: '',
  permission_codes: [],
  dev_role_id: null,
  qa_role_id: null,
})
const deleteOpen = ref(false)
const createScopePermissions = computed(() =>
  permissions.value.filter((item) => (item.scope ?? 'PROJECT') === createForm.value.scope),
)

function openCreate(scope: RoleScope): void {
  createMode.value = 'create'
  createForm.value = { scope, code: '', name: '', description: '', permission_codes: [], dev_role_id: null, qa_role_id: null }
  createOpen.value = true
}

function copyRole(): void {
  if (!selectedRole.value) return
  createMode.value = 'copy'
  const scope = selectedScope.value
  createForm.value = {
    scope,
    code: `${selectedRole.value.code}_COPY`,
    name: `${selectedRole.value.name}（副本）`,
    description: selectedRole.value.description ?? '',
    // 仅保留属于副本作用域的权限码：复制 SYSTEM_ADMIN 生成 PLATFORM 角色时不得携带跨作用域权限（后端 422）
    permission_codes: filterPermissionCodesByScope(selectedRole.value.permission_codes, permissions.value, scope),
    dev_role_id: selectedRole.value.dev_role_id ?? null,
    qa_role_id: selectedRole.value.qa_role_id ?? null,
  }
  createOpen.value = true
}

function toggleCreateCode(code: string): void {
  const list = createForm.value.permission_codes
  createForm.value.permission_codes = list.includes(code) ? list.filter((item) => item !== code) : [...list, code]
}

async function submitCreate(): Promise<void> {
  if (saving.value) return
  if (!createForm.value.code.trim() || !createForm.value.name.trim()) {
    toast.error('请填写角色编码与名称')
    return
  }
  saving.value = true
  try {
    // 提交前再次按表单作用域裁剪，杜绝任何跨作用域权限码进入创建请求
    const permissionCodes = filterPermissionCodesByScope(createForm.value.permission_codes, permissions.value, createForm.value.scope)
    await api.roles.create({
      code: createForm.value.code.trim(),
      name: createForm.value.name.trim(),
      description: createForm.value.description.trim() || null,
      permission_codes: permissionCodes,
      scope: createForm.value.scope,
      dev_role_id: createForm.value.scope === 'DOMAIN' ? createForm.value.dev_role_id : null,
      qa_role_id: createForm.value.scope === 'DOMAIN' ? createForm.value.qa_role_id : null,
    })
    toast.success('角色已创建')
    createOpen.value = false
    await loadRoles()
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    saving.value = false
  }
}

async function confirmDelete(): Promise<void> {
  if (!selectedRole.value || saving.value) return
  saving.value = true
  try {
    await api.roles.remove(selectedRole.value.id)
    toast.success('角色已删除')
    deleteOpen.value = false
    selectedRole.value = null
    await loadRoles()
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    saving.value = false
  }
}

onMounted(async () => {
  try {
    permissions.value = await api.roles.permissions()
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
  await loadRoles()
})
</script>

<template>
  <section class="flex items-end justify-between gap-5 pb-4 pt-2 max-md:flex-col max-md:items-start">
    <div>
      <div class="mb-1 flex items-center gap-2.5">
        <p class="eyebrow">Access Control</p>
        <span class="inline-flex h-[18px] items-center gap-1 rounded-full border border-brand-edge bg-brand-soft px-2 text-[8.5px] font-semibold text-brand">
          <svg class="h-2.5 w-2.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
            <rect x="5" y="10" width="14" height="10" rx="2" />
            <path stroke-linecap="round" d="M8 10V7a4 4 0 0 1 8 0v3" />
          </svg>
          仅系统管理员可见
        </span>
      </div>
      <h1 class="text-[23px] font-semibold leading-tight tracking-[-0.035em] text-ink">角色与权限</h1>
      <p class="mt-1.5 max-w-xl text-[11.5px] leading-relaxed text-slate-500">
        配置内置角色的权限边界。保存后，关联用户的现有会话立即失效。
      </p>
    </div>
    <div v-if="canWriteRole" class="flex items-center gap-2">
      <button class="btn" :disabled="!selectedRole" @click="copyRole">复制角色</button>
      <button class="btn-primary" @click="openCreate(selectedScope)">新建{{ SCOPE_LABEL[selectedScope] }}</button>
    </div>
  </section>

  <AccessTabs class="mb-4" />

  <div class="card mb-2.5 p-1.5">
    <div v-for="section in roleSections" :key="section.scope" class="py-1">
      <p class="px-1.5 pb-1 text-[9px] font-semibold uppercase tracking-wide text-slate-400">
        {{ section.label }}
      </p>
      <div class="flex gap-1.5 overflow-x-auto">
        <button
          v-for="role in section.items"
          :key="role.id"
          class="group flex min-w-[112px] flex-none items-center gap-1.5 rounded-[11px] border p-1.5 text-left transition-colors duration-150"
          :class="selectedRole?.id === role.id
            ? 'border-brand-edge bg-brand-soft/60 shadow-[0_1px_2px_rgba(79,70,229,0.08)]'
            : 'border-transparent hover:border-brand-edge/70 hover:bg-[#fafaff]'"
          :aria-pressed="selectedRole?.id === role.id"
          @click="selectRole(role.id)"
        >
          <span
            class="grid h-7 w-7 flex-none place-items-center rounded-lg transition-colors duration-150"
            :class="selectedRole?.id === role.id
              ? 'bg-brand text-white shadow-xs'
              : 'bg-brand-soft text-brand group-hover:bg-brand-edge'"
          >
            <svg class="h-3.5 w-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8">
              <path stroke-linecap="round" stroke-linejoin="round" :d="roleIcon(role.code)" />
            </svg>
          </span>
          <span class="min-w-0 flex-1">
            <span
              class="block truncate text-[10.5px] font-semibold transition-colors"
              :class="selectedRole?.id === role.id ? 'text-brand-deep' : 'text-ink-soft'"
            >{{ role.name }}</span>
            <span
              class="block text-[8.5px] transition-colors"
              :class="selectedRole?.id === role.id ? 'text-brand/70' : 'text-slate-400'"
            >{{ role.user_count }} 人 · {{ role.seat_count ?? role.user_count }} 席 · {{ role.permission_count }} 项</span>
          </span>
        </button>
      </div>
    </div>
  </div>

  <div v-if="selectedRole" class="card mb-2.5 flex items-center gap-3 p-3.5">
    <span class="grid h-9 w-9 place-items-center rounded-xl bg-indigo-50 text-indigo-600">
      <svg class="h-4 w-4" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8">
        <path stroke-linecap="round" stroke-linejoin="round" :d="roleIcon(selectedRole.code)" />
      </svg>
    </span>
    <div class="min-w-0">
      <div class="flex flex-wrap items-center gap-1.5">
        <p class="text-[14px] font-semibold text-ink">{{ selectedRole.name }}</p>
        <span
          v-if="selectedRole.is_system"
          class="rounded-full border border-indigo-200 bg-indigo-50 px-1.5 py-0.5 text-[8px] font-semibold text-indigo-700"
        >内置</span>
        <span
          v-else
          class="rounded-full border border-slate-200 bg-slate-50 px-1.5 py-0.5 text-[8px] font-semibold text-slate-600"
        >自定义</span>
        <span class="rounded-full border border-line bg-slate-50 px-1.5 py-0.5 text-[8px] text-slate-500">{{ selectedRole.user_count }} 人 · {{ selectedRole.seat_count ?? selectedRole.user_count }} 席</span>
        <span v-if="isLockedRole" class="rounded-full border border-amber-200 bg-amber-50 px-1.5 py-0.5 text-[8px] font-semibold text-amber-700">内置锁定</span>
      </div>
      <p class="mt-0.5 font-mono text-[9px] text-slate-400">{{ selectedRole.code }}</p>
      <p class="mt-1 text-[9px] text-slate-400">{{ selectedRole.description || '—' }}</p>
    </div>
    <div class="ml-auto flex flex-none items-center gap-3 max-md:hidden">
      <div class="relative grid h-[46px] w-[46px] place-items-center rounded-full" :style="{ background: `conic-gradient(#4f46e5 ${progress}%, #eef2ff 0)` }">
        <span class="absolute inset-1 rounded-full bg-white" />
        <span class="relative text-[8.5px] font-bold text-indigo-700">{{ progress }}%</span>
      </div>
      <div class="text-right">
        <p class="text-[13px] font-semibold text-ink">{{ totalSelected }} / {{ progressTotal }}</p>
        <p class="text-[8.5px] text-slate-400">已授权 / 全部权限</p>
      </div>
    </div>
    <div class="flex flex-none items-center gap-1.5">
      <button class="btn btn-xs btn-ghost" @click="selectRole(selectedRole.id)">重置</button>
      <button v-if="canWriteRole" class="btn btn-xs btn-primary" :disabled="saving || isReadOnly" @click="save">保存</button>
      <button
        v-if="canWriteRole && !selectedRole.is_system"
        class="btn btn-xs btn-ghost text-rose-600"
        :disabled="saving"
        @click="deleteOpen = true"
      >删除</button>
    </div>
  </div>

  <div v-if="selectedRole && isDomainRole" class="card mb-2.5 flex flex-wrap items-center gap-3 p-3.5 text-[11px]">
    <span class="font-semibold text-ink">DEV / QA 派生项目角色</span>
    <label class="flex items-center gap-1.5 text-slate-500">派生 DEV 角色
      <select v-model="devRoleId" class="input sm:max-w-[180px]" :disabled="isReadOnly">
        <option :value="null">无访问权限</option>
        <option v-for="role in projectRoleOptions" :key="role.id" :value="role.id">{{ role.name }}</option>
      </select>
    </label>
    <label class="flex items-center gap-1.5 text-slate-500">派生 QA 角色
      <select v-model="qaRoleId" class="input sm:max-w-[180px]" :disabled="isReadOnly">
        <option :value="null">无访问权限</option>
        <option v-for="role in projectRoleOptions" :key="role.id" :value="role.id">{{ role.name }}</option>
      </select>
    </label>
    <button v-if="canWriteRole" class="btn btn-xs btn-primary" :disabled="saving || isReadOnly || (!devRoleId && !qaRoleId)" @click="save">保存派生配置</button>
    <span class="text-[9px] text-slate-400">至少保留一个派生角色；改为「无访问权限」后该阶段立即不可见。</span>
  </div>

  <div class="mb-2.5 flex flex-wrap items-center gap-2">
    <label class="flex h-[30px] items-center gap-1.5 rounded-lg border border-line bg-white px-2.5 text-slate-400 focus-within:border-indigo-200">
      <svg class="h-3 w-3" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="11" cy="11" r="7" /><path stroke-linecap="round" d="m20 20-3.5-3.5" /></svg>
      <input v-model="search" class="w-40 border-0 bg-transparent text-[11px] text-ink outline-hidden" placeholder="搜索权限名称或权限码（分号分隔多词）" />
    </label>
    <span class="text-[9px] text-slate-400">{{ SCOPE_LABEL[selectedScope] }} · {{ scopedPermissions.length }} 项权限 · {{ groups.length }} 个模块组</span>
    <span v-if="isLockedRole" class="ml-auto rounded-md border border-amber-200 bg-amber-50 px-2 py-1 text-[8.5px] text-amber-800">{{ isAdminRole ? '系统管理员权限固定为全量' : '普通平台成员为内置空权限底座' }}</span>
  </div>

  <div class="columns-1 gap-2.5 lg:columns-2">
    <article v-for="group in groups" :key="group.key" class="card mb-2.5 break-inside-avoid p-3">
      <div class="flex items-center gap-2">
        <span class="grid h-7 w-7 place-items-center rounded-lg bg-indigo-50 text-indigo-600">
          <svg class="h-3.5 w-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8">
            <path stroke-linecap="round" stroke-linejoin="round" d="M4 7h16M4 12h10M4 17h7" />
          </svg>
        </span>
        <div class="min-w-0">
          <p class="text-[11px] font-semibold text-ink">{{ group.label }}</p>
          <p class="text-[8.5px] text-slate-400">{{ group.selected }} / {{ group.total }} 项</p>
        </div>
        <button class="ml-auto text-[9px] font-semibold text-slate-400 hover:text-indigo-600" :disabled="isReadOnly" @click="toggleGroup(group.modules)">全选</button>
      </div>
      <div class="mt-2 h-[3px] overflow-hidden rounded-full bg-slate-100">
        <div class="h-full rounded-full bg-indigo-400" :style="{ width: group.total ? `${(group.selected / group.total) * 100}%` : '0%' }" />
      </div>
      <div class="mt-1">
        <label
          v-for="item in group.items"
          :key="item.code"
          class="flex cursor-pointer items-center gap-2 border-t border-line-soft px-1 py-1.5 first:border-t-0 hover:bg-[#fcfcff]"
        >
          <span class="min-w-0 flex-1">
            <span class="block text-[10px] text-ink-soft">{{ item.name }}</span>
            <span class="block truncate font-mono text-[8px] text-slate-400">{{ item.code }}</span>
          </span>
          <label class="relative inline-flex h-4 w-7 flex-none cursor-pointer items-center">
            <input
              type="checkbox"
              class="peer sr-only"
              :checked="isChecked(item.code)"
              :disabled="isReadOnly"
              @change="toggleCode(item.code)"
            />
            <span class="h-4 w-7 rounded-full bg-slate-200 transition peer-checked:bg-indigo-600 peer-disabled:opacity-50" />
            <span class="absolute left-0.5 h-3 w-3 rounded-full bg-white shadow-sm transition peer-checked:translate-x-3" />
          </label>
        </label>
      </div>
    </article>
  </div>

  <div class="mt-2.5 flex items-center justify-between rounded-xl border border-line bg-white px-3 py-2.5 shadow-panel">
    <div class="flex items-center gap-1.5 text-[9px] text-slate-400">
      <span class="h-1.5 w-1.5 rounded-full" :class="hasUnsavedChanges ? 'bg-amber-500' : 'bg-emerald-500'" />
      {{ hasUnsavedChanges ? '有未保存的权限变更' : '已保存' }} · 权限变更后关联用户会话立即失效
    </div>
    <div v-if="canWriteRole" class="flex gap-1.5">
      <button class="btn btn-xs btn-ghost" :disabled="!hasUnsavedChanges" @click="selectedRole && selectRole(selectedRole.id)">取消</button>
      <button class="btn btn-xs btn-primary" :disabled="saving || !selectedRole || isReadOnly || !hasUnsavedChanges" @click="save">保存权限</button>
    </div>
  </div>
  <BaseModal v-model="createOpen" :title="createMode === 'copy' ? '复制角色' : '新建角色'" width="lg">
    <div class="space-y-3 text-[12px]">
      <div class="grid gap-2 sm:grid-cols-2">
        <div><label class="label">角色编码（大写字母 / 数字 / 下划线）</label><input v-model="createForm.code" class="input font-mono" maxlength="64" /></div>
        <div><label class="label">角色名称</label><input v-model="createForm.name" class="input" maxlength="64" /></div>
      </div>
      <div><label class="label">说明</label><input v-model="createForm.description" class="input" maxlength="255" /></div>
      <p class="text-[10px] text-slate-500">作用域：{{ SCOPE_LABEL[createForm.scope] }}（仅可勾选同作用域权限）</p>
      <div v-if="createForm.scope === 'DOMAIN'" class="grid gap-2 sm:grid-cols-2">
        <div><label class="label">派生 DEV 角色</label>
          <select v-model="createForm.dev_role_id" class="input"><option :value="null">无访问权限</option><option v-for="role in projectRoleOptions" :key="role.id" :value="role.id">{{ role.name }}</option></select>
        </div>
        <div><label class="label">派生 QA 角色</label>
          <select v-model="createForm.qa_role_id" class="input"><option :value="null">无访问权限</option><option v-for="role in projectRoleOptions" :key="role.id" :value="role.id">{{ role.name }}</option></select>
        </div>
      </div>
      <div class="max-h-72 overflow-y-auto rounded-xl border border-line p-2">
        <label v-for="item in createScopePermissions" :key="item.code" class="flex cursor-pointer items-center gap-2 border-t border-line-soft px-1 py-1.5 first:border-t-0 hover:bg-canvas">
          <span class="min-w-0 flex-1"><span class="block text-[10.5px] text-ink-soft">{{ item.name }}</span><span class="block font-mono text-[8.5px] text-slate-400">{{ item.code }}</span></span>
          <input type="checkbox" :checked="createForm.permission_codes.includes(item.code)" @change="toggleCreateCode(item.code)" />
        </label>
        <p v-if="!createScopePermissions.length" class="py-3 text-center text-slate-400">该作用域暂无可配置权限</p>
      </div>
      <div class="flex justify-end gap-2">
        <button class="btn" @click="createOpen = false">取消</button>
        <button class="btn-primary" :disabled="saving" @click="submitCreate">{{ createMode === 'copy' ? '创建副本' : '创建角色' }}</button>
      </div>
    </div>
  </BaseModal>

  <BaseModal v-model="deleteOpen" title="删除角色" width="sm">
    <div class="space-y-3 text-[12px]">
      <p>确认删除角色 <span class="font-semibold text-ink">{{ selectedRole?.name }}</span>（{{ selectedRole?.code }}）？</p>
      <p class="text-[10.5px] text-slate-500">仍被用户、领域成员、项目成员、其他域角色的派生配置、未吊销邀请码或待审申请引用时将返回 409，禁止删除。</p>
      <div class="flex justify-end gap-2">
        <button class="btn" @click="deleteOpen = false">取消</button>
        <button class="btn bg-rose-600 text-white hover:bg-rose-700" :disabled="saving" @click="confirmDelete">确认删除</button>
      </div>
    </div>
  </BaseModal>
</template>

