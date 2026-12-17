<script setup lang="ts">
import { computed, nextTick, onMounted, ref } from 'vue'
import { api } from '../api'
import { ApiError } from '../api/client'
import { useToastStore } from '../stores/toast'
import { matchesAnyKeyword } from '../utils/search'
import AccessTabs from './AccessTabs.vue'
import BaseModal from '../components/BaseModal.vue'
import PageHeader from '../components/PageHeader.vue'
import type { Permission, Role, RoleDetail } from '../types'
import { usePermissions } from '../composables/usePermissions'
import { filterPermissionCodesByScope, rolePermissionProgress } from '../utils/rolePermissionProgress'
import SelectButton from '../components/SelectButton.vue'

const toast = useToastStore()
const { canPlatform } = usePermissions()

type RoleScope = 'PLATFORM' | 'DOMAIN' | 'PROJECT'
type ScopeFilter = 'ALL' | RoleScope
type PermissionFilter = 'all' | 'selected' | 'unselected'

interface PermissionGroupView {
  key: string
  label: string
  modules: string[]
  items: Permission[]
  total: number
  selected: number
  allSelected: boolean
  percent: number
}

const SCOPE_ORDER: RoleScope[] = ['PLATFORM', 'DOMAIN', 'PROJECT']
const SCOPE_LABEL: Record<RoleScope, string> = {
  PLATFORM: '平台角色',
  DOMAIN: '项目角色',
  PROJECT: '团队角色',
}
const SCOPE_SHORT: Record<RoleScope, string> = { PLATFORM: '平台', DOMAIN: '项目', PROJECT: '团队' }
const SCOPE_PILL: Record<RoleScope, string> = {
  PLATFORM: 'border-indigo-200 bg-indigo-50 text-indigo-700',
  DOMAIN: 'border-sky-200 bg-sky-50 text-sky-700',
  PROJECT: 'border-emerald-200 bg-emerald-50 text-emerald-700',
}

const roles = ref<Role[]>([])
const permissions = ref<Permission[]>([])
const selectedRole = ref<RoleDetail | null>(null)
const selectedCodes = ref<string[]>([])
const roleSearch = ref('')
const permissionSearch = ref('')
const roleFilter = ref<ScopeFilter>('ALL')
const permFilter = ref<PermissionFilter>('all')
const collapsedGroups = ref<string[]>([])
const roleListRef = ref<HTMLElement | null>(null)
const loading = ref(false)
const saving = ref(false)

const GROUP_DEFS = [
  { key: 'case', label: '用例资产', modules: ['case'] },
  { key: 'task', label: '批量任务与执行', modules: ['task', 'execution'] },
  { key: 'env-model', label: '环境与模型', modules: ['environment', 'model'] },
  {
    key: 'project-flow',
    label: '项目协作与流转',
    modules: ['project', 'case_flow', 'maintenance'],
  },
  {
    key: 'asset-ops',
    label: 'Prompt 与运营能力',
    modules: ['dashboard', 'prompt', 'capability', 'caliber', 'candidate', 'stats', 'grader', 'ops'],
  },
  {
    key: 'system',
    label: '用户、权限与通知',
    modules: ['user', 'role', 'audit', 'notification'],
  },
  { key: 'domain', label: '项目治理', modules: ['domain'] },
]

const KNOWN_MODULES = new Set(GROUP_DEFS.flatMap((g) => g.modules))

const roleIcons: Record<string, string> = {
  SYSTEM_ADMIN: 'M12 3l7 4v5c0 4.4-3 8.4-7 9-4-.6-7-4.6-7-9V7l7-4Z',
  PLATFORM_AUDITOR: 'm9 12 2 2 4-4M12 3l7 4v5c0 4.4-3 8.4-7 9-4-.6-7-4.6-7-9V7l7-4Z',
  PLATFORM_MEMBER: 'M12 12a4 4 0 1 0 0-8 4 4 0 0 0 0 8Zm-7 9a7 7 0 0 1 14 0',
  DOMAIN_OWNER: 'M4 21V8l8-4 8 4v13M9 21v-6h6v6M9 11h.01M15 11h.01',
  DOMAIN_QA_LEAD: 'M4 21V8l8-4 8 4v13m-11-8 2 2 4-4',
  DOMAIN_DEV_LEAD: 'M4 21V8l8-4 8 4v13m-11-5-2-2 2-2m6-4 2 2-2 2',
  DOMAIN_VIEWER: 'M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7-10-7-10-7Zm10 2.5a2.5 2.5 0 1 0 0-5 2.5 2.5 0 0 0 0 5Z',
  PROJECT_OWNER: 'M12 3l7 4v5c0 4.4-3 8.4-7 9-4-.6-7-4.6-7-9V7l7-4Z',
  PROJECT_MAINTAINER: 'm9 12 2 2 4-4M5 5h14v14H5z',
  PROJECT_RUNNER: 'M5 3v4M3 5h4M6 17v4m-2-2h4M13 3l2.5 6.5L22 12l-6.5 2.5L13 21l-2.5-6.5L4 12l6.5-2.5L13 3Z',
  PROJECT_VIEWER: 'M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7-10-7-10-7Z',
}

function errorMessage(exc: unknown): string {
  return exc instanceof ApiError ? exc.message : '操作失败，请稍后重试'
}

function scopeOf(role: Pick<Role, 'scope'>): RoleScope {
  return role.scope === 'DOMAIN' || role.scope === 'PROJECT' ? role.scope : 'PLATFORM'
}

function roleLocked(role: Role): boolean {
  return Boolean(role.locked) || role.code === 'SYSTEM_ADMIN' || role.code === 'PLATFORM_MEMBER'
}

function roleMatches(role: Role): boolean {
  return matchesAnyKeyword(roleSearch.value, [role.name, role.code, role.description])
}

function permissionMatches(item: Permission): boolean {
  return matchesAnyKeyword(permissionSearch.value, [item.name, item.code, item.description])
}

function permissionMatchesStatus(code: string): boolean {
  const checked = selectedCodes.value.includes(code)
  if (permFilter.value === 'selected') return checked
  if (permFilter.value === 'unselected') return !checked
  return true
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

const roleFilterCounts = computed<Record<ScopeFilter, number>>(() => {
  const counts: Record<ScopeFilter, number> = {
    ALL: roles.value.length,
    PLATFORM: 0,
    DOMAIN: 0,
    PROJECT: 0,
  }
  for (const role of roles.value) counts[scopeOf(role)] += 1
  return counts
})

const scopeOptions = computed(() =>
  [
    { key: 'ALL' as ScopeFilter, label: '全部', count: roleFilterCounts.value.ALL },
    ...SCOPE_ORDER.map((scope) => ({
      key: scope as ScopeFilter,
      label: SCOPE_SHORT[scope],
      count: roleFilterCounts.value[scope],
    })),
  ],
)

const filteredRoleSections = computed(() => {
  const scopes: RoleScope[] = roleFilter.value === 'ALL' ? SCOPE_ORDER : [roleFilter.value]
  return scopes
    .map((scope) => ({
      scope,
      label: SCOPE_LABEL[scope],
      items: roles.value.filter((role) => scopeOf(role) === scope && roleMatches(role)),
    }))
    .filter((section) => section.items.length > 0)
})

const canWriteRole = computed(() => canPlatform('role:write'))
const isAdminRole = computed(() => selectedRole.value?.code === 'SYSTEM_ADMIN')
// ARCH-001 §3.2：SYSTEM_ADMIN 与 PLATFORM_MEMBER 为内置锁定角色
const isLockedRole = computed(
  () => Boolean(selectedRole.value?.locked) || isAdminRole.value || selectedRole.value?.code === 'PLATFORM_MEMBER',
)
const canManageSelected = computed(() => selectedRole.value?.can_manage !== false)
// 锁定角色或权限不低于自身的角色一律只读：不可勾选、不可保存、不可删改
const isReadOnly = computed(() => isLockedRole.value || !canWriteRole.value || !canManageSelected.value)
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
const derivedInvalid = computed(() => isDomainRole.value && !devRoleId.value && !qaRoleId.value)
const projectRoleOptions = computed(() => roles.value.filter((role) => scopeOf(role) === 'PROJECT' && role.status === 'ACTIVE'))
const grantableProjectRoleOptions = computed(() =>
  projectRoleOptions.value.filter((role) => role.grantable !== false),
)

const permissionStatusCounts = computed(() => {
  const total = scopedPermissions.value.length
  const selected = scopedPermissions.value.filter((item) => selectedCodes.value.includes(item.code)).length
  return { all: total, selected, unselected: total - selected }
})

const permissionFilterChips = computed<Array<{ key: PermissionFilter; label: string; count: number }>>(() => [
  { key: 'all', label: '全部', count: permissionStatusCounts.value.all },
  { key: 'selected', label: '已选', count: permissionStatusCounts.value.selected },
  { key: 'unselected', label: '未选', count: permissionStatusCounts.value.unselected },
])

const permissionGroups = computed<PermissionGroupView[]>(() => {
  const buildGroup = (group: { key: string; label: string; modules: string[] }): PermissionGroupView => {
    const items = scopedPermissions.value.filter(
      (item) =>
        group.modules.includes(item.module) &&
        permissionMatches(item) &&
        permissionMatchesStatus(item.code),
    )
    const selected = items.filter((item) => selectedCodes.value.includes(item.code)).length
    return {
      ...group,
      items,
      total: items.length,
      selected,
      allSelected: items.length > 0 && selected === items.length,
      percent: items.length ? Math.round((selected / items.length) * 100) : 0,
    }
  }

  const mapped = GROUP_DEFS.map(buildGroup).filter((group) => group.items.length > 0)

  const extraItems = scopedPermissions.value.filter(
    (item) =>
      !KNOWN_MODULES.has(item.module) &&
      permissionMatches(item) &&
      permissionMatchesStatus(item.code),
  )
  if (extraItems.length > 0) {
    const selected = extraItems.filter((item) => selectedCodes.value.includes(item.code)).length
    mapped.push({
      key: 'other',
      label: '其他权限',
      modules: [...new Set(extraItems.map((item) => item.module))],
      items: extraItems,
      total: extraItems.length,
      selected,
      allSelected: selected === extraItems.length,
      percent: Math.round((selected / extraItems.length) * 100),
    })
  }

  return mapped
})

const allGroupsCollapsed = computed(
  () => permissionGroups.value.length > 0 && permissionGroups.value.every((group) => collapsedGroups.value.includes(group.key)),
)

const saveStateText = computed(() => {
  if (!canWriteRole.value) return '只读：当前账号无角色管理权限'
  if (isLockedRole.value) {
    return isAdminRole.value ? '内置锁定角色：权限固定为全量' : '内置锁定角色：权限固定，不可编辑'
  }
  if (!canManageSelected.value) return '只读：权限不低于当前账号，不可修改或删除'
  if (derivedInvalid.value) return '至少保留一个 DEV / QA 派生角色后才能保存'
  return hasUnsavedChanges.value ? '有未保存的权限变更' : '已保存 · 关联用户会话保持有效'
})
const saveStateDirty = computed(() => hasUnsavedChanges.value || derivedInvalid.value)
const saveDotClass = computed(() =>
  isReadOnly.value ? 'bg-slate-300' : saveStateDirty.value ? 'bg-amber-500' : 'bg-emerald-500',
)

function roleIcon(code: string): string {
  return roleIcons[code] ?? 'M4 7h16M4 12h10M4 17h7'
}

function isChecked(code: string): boolean {
  return selectedCodes.value.includes(code)
}

function isGroupCollapsed(key: string): boolean {
  return collapsedGroups.value.includes(key)
}

async function loadRoles(): Promise<void> {
  try {
    roles.value = await api.roles.list()
    const preferred = roles.value.find((role) => role.code === 'SYSTEM_ADMIN') ?? roles.value[0]
    if (preferred) await selectRole(preferred.id)
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

function alignActiveRole(): void {
  const container = roleListRef.value
  const active = container?.querySelector<HTMLElement>('.role-row.is-active')
  if (!container || !active) return
  const rect = container.getBoundingClientRect()
  const activeRect = active.getBoundingClientRect()
  const activeTop = activeRect.top - rect.top + container.scrollTop
  const activeBottom = activeTop + active.offsetHeight
  if (activeTop >= container.scrollTop && activeBottom <= container.scrollTop + container.clientHeight) return
  const section = active.closest<HTMLElement>('[data-role-section]')
  const label = section?.querySelector<HTMLElement>('[data-role-section-label]')
  const anchor = label ?? active
  const anchorTop = anchor.getBoundingClientRect().top - rect.top + container.scrollTop
  container.scrollTop = Math.max(0, anchorTop - 4)
}

async function selectRole(roleId: number): Promise<void> {
  loading.value = true
  try {
    const detail = await api.roles.get(roleId)
    selectedRole.value = detail
    selectedCodes.value = [...detail.permission_codes]
    devRoleId.value = detail.dev_role_id ?? null
    qaRoleId.value = detail.qa_role_id ?? null
    permissionSearch.value = ''
    permFilter.value = 'all'
    await nextTick()
    alignActiveRole()
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    loading.value = false
  }
}

async function changeScopeFilter(scope: ScopeFilter): Promise<void> {
  if (roleFilter.value === scope) return
  roleFilter.value = scope
  const current = selectedRole.value
  const inScope = !current || scope === 'ALL' || scopeOf(current) === scope
  if (!inScope) {
    const candidates = roles.value.filter((role) => scopeOf(role) === scope)
    const next = candidates.find((role) => roleMatches(role)) ?? candidates[0]
    if (next) {
      await selectRole(next.id)
      return
    }
  }
  await nextTick()
  alignActiveRole()
}

function toggleCode(code: string): void {
  if (isReadOnly.value) return
  selectedCodes.value = isChecked(code)
    ? selectedCodes.value.filter((item) => item !== code)
    : [...selectedCodes.value, code]
}

function toggleGroup(key: string): void {
  if (isReadOnly.value) return
  const group = permissionGroups.value.find((item) => item.key === key)
  if (!group || group.items.length === 0) return
  const allChecked = group.items.every((item) => selectedCodes.value.includes(item.code))
  const codes = new Set(group.items.map((item) => item.code))
  selectedCodes.value = allChecked
    ? selectedCodes.value.filter((code) => !codes.has(code))
    : [...new Set([...selectedCodes.value, ...codes])]
}

function toggleGroupCollapsed(key: string): void {
  collapsedGroups.value = isGroupCollapsed(key)
    ? collapsedGroups.value.filter((item) => item !== key)
    : [...collapsedGroups.value, key]
}

function toggleAllGroups(): void {
  collapsedGroups.value = allGroupsCollapsed.value ? [] : permissionGroups.value.map((group) => group.key)
}

function clearPermissionFilters(): void {
  permissionSearch.value = ''
  permFilter.value = 'all'
}

function resetChanges(): void {
  if (!selectedRole.value) return
  void selectRole(selectedRole.value.id)
}

async function save(): Promise<void> {
  if (!selectedRole.value || isReadOnly.value || saving.value) return
  if (derivedInvalid.value) {
    toast.error('至少保留一个 DEV / QA 派生角色')
    return
  }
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
  <PageHeader
    eyebrow="ACCESS CONTROL · 角色与权限"
    title="角色与权限"
    description="配置平台、项目与团队角色的权限边界。保存后关联用户会话立即失效。"
    class="mb-3"
  >
    <template v-if="canWriteRole" #actions>
      <button class="btn-primary" @click="openCreate(selectedScope)">新建{{ SCOPE_LABEL[selectedScope] }}</button>
    </template>
  </PageHeader>

  <AccessTabs class="mb-3" />

  <div class="roles-workspace grid items-stretch gap-3 max-lg:gap-2 lg:grid-cols-[clamp(250px,24vw,320px)_minmax(0,1fr)]">
    <!-- 角色清单 -->
    <aside class="card flex min-h-0 flex-col overflow-hidden bg-[#fcfcfe]">
      <div class="flex flex-none flex-col gap-2 border-b border-line-soft p-3">
        <div class="grid grid-cols-4 gap-0.5 rounded-[10px] bg-[#f1f1f5] p-0.5" role="group" aria-label="按作用域筛选角色">
          <button
            v-for="item in scopeOptions"
            :key="item.key"
            type="button"
            class="flex items-center justify-center gap-1 whitespace-nowrap rounded-lg px-1 py-1 text-[11px] transition-colors"
            :class="roleFilter === item.key ? 'bg-white font-semibold text-brand-deep shadow-[0_1px_2px_rgba(17,24,39,0.08)]' : 'text-slate-500 hover:text-ink'"
            :aria-pressed="roleFilter === item.key"
            @click="changeScopeFilter(item.key)"
          >
            {{ item.label }}<span class="text-[10px] text-slate-400 max-[359px]:hidden">{{ item.count }}</span>
          </button>
        </div>
        <label class="flex h-8 items-center gap-1.5 rounded-[10px] border border-line bg-white px-2.5 text-slate-400 transition focus-within:border-[#a5b4fc] focus-within:ring-2 focus-within:ring-brand/10">
          <svg class="h-3.5 w-3.5 flex-none" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
            <circle cx="11" cy="11" r="7" />
            <path stroke-linecap="round" d="m20 20-3.5-3.5" />
          </svg>
          <input
            v-model="roleSearch"
            type="search"
            class="w-full border-0 bg-transparent text-xs text-ink outline-hidden placeholder:text-slate-400"
            placeholder="搜索角色名称或编码"
            autocomplete="off"
          />
        </label>
      </div>

      <div ref="roleListRef" class="min-h-0 flex-1 overflow-y-auto p-1.5 max-lg:max-h-[230px]">
        <div v-for="section in filteredRoleSections" :key="section.scope" data-role-section>
          <p data-role-section-label class="flex items-center gap-1.5 px-2 pb-1 pt-2.5 text-[10px] font-semibold uppercase tracking-[0.08em] text-slate-400">
            {{ section.label }}<span class="h-px flex-1 bg-line-soft"></span>{{ section.items.length }}
          </p>
          <button
            v-for="role in section.items"
            :key="role.id"
            type="button"
            class="role-row group mb-0.5 flex w-full items-center gap-2.5 rounded-[11px] border px-2 py-2 text-left transition-colors"
            :class="selectedRole?.id === role.id ? 'is-active border-brand-edge bg-brand-soft' : 'border-transparent hover:bg-[#f6f6ff]'"
            :aria-pressed="selectedRole?.id === role.id"
            :title="role.code"
            @click="selectRole(role.id)"
          >
            <span
              class="grid h-[30px] w-[30px] shrink-0 place-items-center rounded-[9px]"
              :class="selectedRole?.id === role.id ? 'bg-brand text-white' : 'bg-brand-soft text-brand'"
            >
              <svg class="h-[15px] w-[15px]" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                <path :d="roleIcon(role.code)" />
              </svg>
            </span>
            <span class="min-w-0 flex-1">
              <span class="flex items-center gap-1.5">
                <span class="truncate text-[12px] font-semibold leading-tight" :class="selectedRole?.id === role.id ? 'text-brand-deep' : 'text-ink-soft'">{{ role.name }}</span>
                <span v-if="roleLocked(role)" class="shrink-0 rounded bg-amber-50 px-1 text-[9px] leading-[15px] font-medium text-amber-700">锁定</span>
                <span v-else-if="role.is_system" class="shrink-0 rounded bg-indigo-50 px-1 text-[9px] leading-[15px] font-medium text-indigo-700">内置</span>
                <span v-else class="shrink-0 rounded bg-slate-100 px-1 text-[9px] leading-[15px] font-medium text-slate-600">自定义</span>
              </span>
              <span class="mt-0.5 block text-[10.5px] text-slate-400">{{ role.user_count }} 人 · {{ role.permission_count }} 项</span>
            </span>
          </button>
        </div>
        <p v-if="!filteredRoleSections.length" class="px-3 py-8 text-center text-[11px] leading-relaxed text-slate-400">
          {{ loading ? '加载中…' : '没有匹配的角色' }}<br />
          <span v-if="!loading">试试其他关键词或作用域</span>
        </p>
      </div>

      <div v-if="canWriteRole" class="flex flex-none border-t border-line-soft bg-white p-2.5">
        <button class="btn btn-xs flex-1" @click="openCreate(selectedScope)">＋ 新建角色</button>
      </div>
    </aside>

    <!-- 权限编辑 -->
    <section v-if="selectedRole" class="card flex min-h-0 flex-col overflow-hidden">
      <header class="flex flex-wrap items-start gap-3 px-4 pt-3.5">
        <span class="grid h-[38px] w-[38px] shrink-0 place-items-center rounded-xl bg-brand-soft text-brand">
          <svg class="h-[18px] w-[18px]" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <path :d="roleIcon(selectedRole.code)" />
          </svg>
        </span>
        <div class="min-w-0 flex-1">
          <div class="flex flex-wrap items-center gap-1.5">
            <h2 class="text-[16px] font-semibold leading-tight tracking-[-0.01em] text-ink">{{ selectedRole.name }}</h2>
            <span class="inline-flex items-center rounded-full border px-1.5 py-0.5 text-[10px] font-medium" :class="SCOPE_PILL[selectedScope]">{{ SCOPE_LABEL[selectedScope] }}</span>
            <span v-if="selectedRole.is_system" class="inline-flex items-center rounded-full border border-indigo-200 bg-indigo-50 px-1.5 py-0.5 text-[10px] font-medium text-indigo-700">内置</span>
            <span v-else class="inline-flex items-center rounded-full border border-slate-200 bg-slate-50 px-1.5 py-0.5 text-[10px] font-medium text-slate-600">自定义</span>
            <span v-if="isLockedRole" class="inline-flex items-center rounded-full border border-amber-200 bg-amber-50 px-1.5 py-0.5 text-[10px] font-medium text-amber-700">锁定</span>
            <span
              v-if="isAdminRole"
              class="inline-flex items-center rounded-full border border-line bg-slate-50 px-1.5 py-0.5 text-[10px] text-slate-600"
              title="系统管理员同时持有项目与团队作用域的全部权限"
            >全量 {{ permissions.length }} 项</span>
          </div>
          <div class="mt-0.5 flex flex-wrap items-center gap-1.5 text-[11px] text-slate-500">
            <code class="font-mono text-[10.5px] text-slate-500">{{ selectedRole.code }}</code>
            <span>·</span>
            <span>{{ selectedRole.user_count }} 人 / {{ selectedRole.seat_count ?? selectedRole.user_count }} 席</span>
          </div>
          <p v-if="selectedRole.description" class="mt-1 text-[11.5px] text-slate-500">{{ selectedRole.description }}</p>
        </div>
        <div v-if="canWriteRole" class="ml-auto flex flex-none flex-wrap justify-end gap-1.5 max-sm:order-last max-sm:ml-0 max-sm:w-full max-sm:justify-start">
          <button class="btn btn-xs" :disabled="!selectedRole || selectedRole.grantable === false" @click="copyRole">复制角色</button>
          <button class="btn btn-xs btn-ghost" :disabled="!hasUnsavedChanges || isReadOnly" @click="resetChanges">重置</button>
          <button v-if="!selectedRole.is_system && canManageSelected" class="btn-danger btn-xs" :disabled="saving" @click="deleteOpen = true">删除</button>
        </div>
      </header>

      <div class="flex items-center gap-2.5 px-4 pb-3 pt-1">
        <span class="shrink-0 text-[11px] text-slate-500">{{ totalSelected }} / {{ progressTotal }} 项权限已授权</span>
        <div class="h-[5px] min-w-10 flex-1 overflow-hidden rounded-full bg-brand-soft" role="progressbar" :aria-valuenow="progress.percent" aria-valuemin="0" aria-valuemax="100" aria-label="权限授权进度">
          <div class="h-full rounded-full bg-gradient-to-r from-indigo-400 to-brand transition-[width] duration-200" :style="{ width: `${progress.percent}%` }"></div>
        </div>
        <span class="w-9 shrink-0 text-right text-[11.5px] font-semibold text-brand-deep">{{ progress.percent }}%</span>
      </div>

      <div v-if="isDomainRole" class="flex flex-wrap items-center gap-2.5 border-t border-line-soft bg-[#fbfcff] px-4 py-2.5 text-[11px]">
        <span class="flex items-center gap-1.5 font-semibold text-ink-soft">旗下 DEV / QA 团队默认角色</span>
        <label class="flex items-center gap-1.5 text-slate-500">DEV
          <select v-model="devRoleId" class="input !w-40 !py-1 text-[11px]" :disabled="isReadOnly">
            <SelectButton />
            <option :value="null">无访问权限</option>
            <option v-for="role in projectRoleOptions" :key="role.id" :value="role.id" :disabled="role.grantable === false">{{ role.name }}</option>
          </select>
        </label>
        <label class="flex items-center gap-1.5 text-slate-500">QA
          <select v-model="qaRoleId" class="input !w-40 !py-1 text-[11px]" :disabled="isReadOnly">
            <SelectButton />
            <option :value="null">无访问权限</option>
            <option v-for="role in projectRoleOptions" :key="role.id" :value="role.id" :disabled="role.grantable === false">{{ role.name }}</option>
          </select>
        </label>
        <span v-if="derivedInvalid" class="font-medium text-amber-700">至少保留一个 DEV / QA 团队角色后才能保存。</span>
        <span v-else class="text-[10.5px] text-slate-400">{{ isReadOnly ? '内置锁定角色，派生关系固定。' : '至少保留一个团队角色；设为「无访问权限」后该团队立即不可见。' }}</span>
      </div>

      <div class="flex flex-wrap items-center gap-2 border-y border-line-soft bg-[#fcfcfe] px-4 py-2">
        <div class="inline-flex gap-0.5 rounded-lg bg-[#f1f1f5] p-0.5" role="group" aria-label="按授权状态筛选权限">
          <button
            v-for="chip in permissionFilterChips"
            :key="chip.key"
            type="button"
            class="inline-flex items-center gap-1 rounded-[7px] px-2 py-1 text-[11px] text-slate-500 transition-colors hover:text-ink"
            :class="permFilter === chip.key ? 'bg-white font-semibold text-ink-soft shadow-[0_1px_2px_rgba(17,24,39,0.08)]' : ''"
            :aria-pressed="permFilter === chip.key"
            @click="permFilter = chip.key"
          >
            {{ chip.label }}<span class="text-[10px] text-slate-400">{{ chip.count }}</span>
          </button>
        </div>
        <span class="text-[10.5px] text-slate-400">
          {{ isReadOnly ? '内置锁定角色，仅可查看' : `${permissionGroups.length} 个分组 · ${scopedPermissions.length} 项权限` }}
        </span>
        <label class="ml-auto flex h-[30px] w-[min(340px,100%)] items-center gap-1.5 rounded-lg border border-line bg-white px-2.5 text-slate-400 transition focus-within:border-[#a5b4fc] focus-within:ring-2 focus-within:ring-brand/10">
          <svg class="h-3.5 w-3.5 flex-none" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
            <circle cx="11" cy="11" r="7" />
            <path stroke-linecap="round" d="m20 20-3.5-3.5" />
          </svg>
          <input
            v-model="permissionSearch"
            type="search"
            class="w-full border-0 bg-transparent text-xs text-ink outline-hidden placeholder:text-slate-400"
            placeholder="搜索权限名称、权限码或说明"
            autocomplete="off"
          />
        </label>
        <button
          type="button"
          class="shrink-0 rounded px-1 py-0.5 text-[10.5px] font-medium text-slate-500 transition-colors hover:bg-brand-soft hover:text-brand-deep"
          @click="toggleAllGroups"
        >{{ allGroupsCollapsed ? '展开全部' : '收起全部' }}</button>
      </div>

      <div class="min-h-0 flex-1 overflow-y-auto px-4 pb-4 max-lg:max-h-[560px]">
        <template v-if="permissionGroups.length">
          <section v-for="group in permissionGroups" :key="group.key" class="border-b border-line-soft last:border-b-0">
            <div class="sticky top-0 z-[2] flex items-center gap-2 border-b border-line-soft bg-white px-0.5 py-2.5">
              <button
                type="button"
                class="grid h-[18px] w-[18px] shrink-0 place-items-center rounded text-slate-400 transition-colors hover:bg-slate-100 hover:text-slate-600"
                :aria-expanded="!isGroupCollapsed(group.key)"
                :aria-label="`${isGroupCollapsed(group.key) ? '展开' : '收起'}${group.label}`"
                @click="toggleGroupCollapsed(group.key)"
              >
                <svg class="h-3 w-3 transition-transform duration-150" :class="isGroupCollapsed(group.key) ? '-rotate-90' : ''" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
                  <path stroke-linecap="round" stroke-linejoin="round" d="m6 9 6 6 6-6" />
                </svg>
              </button>
              <span class="text-[12px] font-semibold text-ink">{{ group.label }}</span>
              <span class="text-[10.5px] text-slate-400"><b class="font-semibold text-slate-500">{{ group.selected }}</b> / {{ group.total }} 项</span>
              <div class="hidden h-[3px] w-[88px] overflow-hidden rounded-full bg-slate-100 sm:block" aria-hidden="true">
                <div class="h-full rounded-full bg-indigo-300" :style="{ width: `${group.percent}%` }"></div>
              </div>
              <div class="ml-auto">
                <button
                  type="button"
                  class="rounded px-1 py-0.5 text-[10.5px] font-medium text-slate-500 transition-colors hover:bg-brand-soft hover:text-brand-deep disabled:cursor-not-allowed disabled:opacity-40"
                  :disabled="isReadOnly"
                  @click="toggleGroup(group.key)"
                >{{ group.allSelected ? '清空' : '全选' }}</button>
              </div>
            </div>

            <table v-show="!isGroupCollapsed(group.key)" class="w-full table-fixed border-collapse">
              <colgroup>
                <col />
                <col class="perm-col-state" />
                <col class="perm-col-switch" />
              </colgroup>
              <tbody>
                <tr
                  v-for="item in group.items"
                  :key="item.code"
                  class="border-b border-dashed border-[#f2f2f6] last:border-b-0"
                  :class="isReadOnly ? '' : 'cursor-pointer hover:bg-[#fbfbff]'"
                  @click="toggleCode(item.code)"
                >
                  <td class="py-2 pl-6 pr-1 align-middle">
                    <div class="flex flex-wrap items-baseline gap-x-2 gap-y-0.5">
                      <span class="text-[12px] text-ink-soft">{{ item.name }}</span>
                      <code class="inline-block max-w-full overflow-hidden text-ellipsis whitespace-nowrap rounded border border-[#f1f5f9] bg-slate-50 px-1 align-baseline font-mono text-[9.5px] leading-[15px] text-slate-400">{{ item.code }}</code>
                    </div>
                    <p class="mt-0.5 truncate text-[10.5px] leading-snug text-slate-400" :title="item.description ?? ''">{{ item.description }}</p>
                  </td>
                  <td class="perm-state px-1 py-2 align-middle">
                    <span class="text-[10.5px]" :class="isChecked(item.code) ? 'text-emerald-700' : 'text-slate-300'">{{ isChecked(item.code) ? '已授权' : '未授权' }}</span>
                  </td>
                  <td class="py-2 pl-2 pr-1 text-right align-middle">
                    <button
                      type="button"
                      role="switch"
                      class="relative inline-flex h-5 w-[34px] shrink-0 items-center rounded-full transition-colors disabled:cursor-not-allowed disabled:opacity-60"
                      :class="isChecked(item.code) ? 'bg-brand' : 'bg-slate-200'"
                      :aria-checked="isChecked(item.code)"
                      :aria-label="item.name"
                      :disabled="isReadOnly"
                      @click.stop="toggleCode(item.code)"
                    >
                      <span class="inline-block h-4 w-4 rounded-full bg-white shadow-sm transition-transform" :class="isChecked(item.code) ? 'translate-x-[16px]' : 'translate-x-[2px]'"></span>
                    </button>
                  </td>
                </tr>
              </tbody>
            </table>
          </section>
        </template>
        <div v-else class="flex flex-col items-center justify-center gap-1 py-14 text-center text-xs text-slate-400">
          <p class="text-[13px] font-semibold text-slate-600">当前筛选下没有权限项</p>
          <p>试试切换「全部」或清空搜索关键词</p>
          <button class="btn btn-xs mt-2" @click="clearPermissionFilters">清空筛选</button>
        </div>
      </div>

      <footer class="flex flex-wrap items-center gap-2 border-t border-line bg-white px-4 py-2.5">
        <span class="flex items-center gap-1.5 text-[11px]" :class="saveStateDirty && !isReadOnly ? 'text-amber-700' : 'text-slate-500'">
          <span class="h-[7px] w-[7px] shrink-0 rounded-full" :class="saveDotClass"></span>
          {{ saveStateText }}
        </span>
        <span class="text-[10.5px] text-slate-400 max-sm:hidden">权限变更后关联用户会话立即失效</span>
        <div v-if="canWriteRole" class="ml-auto flex gap-1.5">
          <button class="btn btn-xs" :disabled="saving || !hasUnsavedChanges || isReadOnly" @click="resetChanges">放弃修改</button>
          <button class="btn btn-xs btn-primary" :disabled="saving || !selectedRole || isReadOnly || !hasUnsavedChanges || derivedInvalid" @click="save">保存权限</button>
        </div>
      </footer>
    </section>

    <section v-else class="card grid min-h-[320px] place-items-center p-8 text-xs text-slate-400">
      {{ loading ? '加载中…' : '选择左侧角色查看权限' }}
    </section>
  </div>

  <BaseModal v-model="createOpen" :title="createMode === 'copy' ? '复制角色' : '新建角色'" width="lg">
    <div class="space-y-3 text-xs">
      <div class="grid gap-3 sm:grid-cols-2">
        <div><label class="label">角色编码（大写字母 / 数字 / 下划线）</label><input v-model="createForm.code" class="input font-mono" maxlength="64" /></div>
        <div><label class="label">角色名称</label><input v-model="createForm.name" class="input" maxlength="64" /></div>
      </div>
      <div><label class="label">说明</label><input v-model="createForm.description" class="input" maxlength="255" /></div>
      <p class="text-[11px] text-slate-500">作用域：{{ SCOPE_LABEL[createForm.scope] }}（仅可勾选同作用域权限）</p>
      <div v-if="createForm.scope === 'DOMAIN'" class="grid gap-3 sm:grid-cols-2">
        <div><label class="label">派生 DEV 角色</label>
          <select v-model="createForm.dev_role_id" class="input">
            <SelectButton /><option :value="null">无访问权限</option><option v-for="role in grantableProjectRoleOptions" :key="role.id" :value="role.id">{{ role.name }}</option></select>
        </div>
        <div><label class="label">派生 QA 角色</label>
          <select v-model="createForm.qa_role_id" class="input">
            <SelectButton /><option :value="null">无访问权限</option><option v-for="role in grantableProjectRoleOptions" :key="role.id" :value="role.id">{{ role.name }}</option></select>
        </div>
      </div>
      <div class="max-h-72 overflow-y-auto rounded-xl border border-line p-2">
        <label v-for="item in createScopePermissions" :key="item.code" class="flex cursor-pointer items-center gap-2 border-t border-line-soft px-1.5 py-2 first:border-t-0 hover:bg-canvas">
          <span class="min-w-0 flex-1"><span class="block text-xs text-ink-soft">{{ item.name }}</span><span class="block font-mono text-[11px] text-slate-400">{{ item.code }}</span></span>
          <input type="checkbox" :checked="createForm.permission_codes.includes(item.code)" @change="toggleCreateCode(item.code)" />
        </label>
        <p v-if="!createScopePermissions.length" class="py-3 text-center text-slate-400">该作用域暂无可配置权限</p>
      </div>
    </div>
    <template #footer>
      <button class="btn" @click="createOpen = false">取消</button>
      <button class="btn-primary" :disabled="saving" @click="submitCreate">{{ createMode === 'copy' ? '创建副本' : '创建角色' }}</button>
    </template>
  </BaseModal>

  <BaseModal v-model="deleteOpen" title="删除角色" width="sm">
    <div class="space-y-3 text-xs">
      <p>确认删除角色 <span class="font-semibold text-ink">{{ selectedRole?.name }}</span>（{{ selectedRole?.code }}）？</p>
      <p class="text-[11px] text-slate-500">若该角色仍被用户、成员、派生配置、有效邀请码或待审申请引用，则无法删除。</p>
    </div>
    <template #footer>
      <button class="btn" @click="deleteOpen = false">取消</button>
      <button class="btn-danger" :disabled="saving" @click="confirmDelete">确认删除</button>
    </template>
  </BaseModal>
</template>

<style scoped>
@media (min-width: 1024px) {
  .roles-workspace {
    height: clamp(520px, calc(100vh - 240px), 880px);
  }
}

.perm-col-state {
  width: 16%;
}

.perm-col-switch {
  width: 12%;
}

@media (max-width: 767px) {
  .perm-col-state,
  .perm-state {
    display: none;
  }
}
</style>

