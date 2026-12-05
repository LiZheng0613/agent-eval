<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { api } from '../api'
import { ApiError } from '../api/client'
import { useBackdropDismiss } from '../composables/useBackdropDismiss'
import { useAuthStore } from '../stores/auth'
import { useToastStore } from '../stores/toast'
import AccessTabs from './AccessTabs.vue'
import type {
  Permission,
  Role,
  SystemUser,
  SystemUserDetail,
} from '../types'
import { usePermissions } from '../composables/usePermissions'
import { onboardingApi } from '../api/onboarding'

const auth = useAuthStore()

const { canPlatform } = usePermissions()
const toast = useToastStore()

const users = ref<SystemUser[]>([])
const roles = ref<Role[]>([])
const permissions = ref<Permission[]>([])
// ARCH-001 §6.3：多业务域角色批量编辑
const domainRoles = ref<Role[]>([])
const domainDirectory = ref<Array<{ id: number; code: string; name: string }>>([])
const domainAssignments = ref<Array<{ domain_id: number; role_id: number }>>([])
const total = ref(0)
const page = ref(1)
const pageSize = 20
const keyword = ref('')
const statusFilter = ref('all')
const roleFilter = ref<'all' | number>('all')
const loading = ref(false)

const selectedIds = ref<number[]>([])
const drawerOpen = ref(false)
const createMode = ref(false)
const selected = ref<SystemUserDetail | null>(null)
const selectedRoleIds = ref<number[]>([])
const effectiveCodes = ref<string[]>([])
const tempPassword = ref<string | null>(null)
const saving = ref(false)

const createForm = reactive({
  username: '',
  display_name: '',
  email: '',
  phone: '',
  password: '',
  role_ids: [] as number[],
})

const permissionMap = computed(
  () => new Map(permissions.value.map((item) => [item.code, item])),
)

const effectiveChips = computed(() =>
  effectiveCodes.value
    .slice(0, 5)
    .map((code) => permissionMap.value.get(code)?.name ?? code),
)

const pageCount = computed(() => Math.max(1, Math.ceil(total.value / pageSize)))
const allChecked = computed(
  () => users.value.length > 0 && users.value.every((user) => selectedIds.value.includes(user.id)),
)

function errorMessage(exc: unknown): string {
  return exc instanceof ApiError ? exc.message : '操作失败，请稍后重试'
}

function roleTone(code: string): string {
  const map: Record<string, string> = {
    SYSTEM_ADMIN: 'indigo',
    PLATFORM_AUDITOR: 'amber',
    PLATFORM_MEMBER: 'slate',
  }
  return map[code] ?? 'slate'
}

const platformRoles = computed(() =>
  roles.value.filter((role) => role.scope === 'PLATFORM'),
)

function statusTone(status: string): string {
  if (status === 'ACTIVE') return 'text-emerald-700 bg-emerald-50 border-emerald-200'
  if (status === 'DISABLED') return 'text-slate-500 bg-slate-100 border-slate-200'
  if (status === 'PENDING') return 'text-indigo-700 bg-indigo-50 border-indigo-200'
  return 'text-amber-700 bg-amber-50 border-amber-200'
}

function statusLabel(status: string): string {
  if (status === 'ACTIVE') return '启用'
  if (status === 'DISABLED') return '已禁用'
  if (status === 'PENDING') return '待审批'
  return '已锁定'
}

function dateLabel(value: string | null): string {
  if (!value) return '—'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return value
  return date.toLocaleString('zh-CN', {
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
  })
}

function dayLabel(value: string | null): string {
  if (!value) return '—'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return value
  return date.toLocaleDateString('zh-CN')
}

async function loadRoles(): Promise<void> {
  if (!canPlatform('role:read')) return
  try {
    roles.value = await api.roles.list()
    domainRoles.value = roles.value.filter((role) => role.scope === 'DOMAIN' && role.status === 'ACTIVE')
    // 域目录仅对具备 domain:manage（可编辑用户域角色）的管理员加载，避免无权用户触发无谓请求
    if (canPlatform('domain:manage')) {
      const directory = await onboardingApi.directory()
      domainDirectory.value = directory.domains.map((item) => ({ id: item.id, code: item.code, name: item.name }))
    }
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

async function loadPermissions(): Promise<void> {
  if (!canPlatform('role:read')) return
  try {
    permissions.value = await api.roles.permissions()
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

async function loadUsers(): Promise<void> {
  loading.value = true
  try {
    const result = await api.users.list({
      keyword: keyword.value || undefined,
      status: statusFilter.value === 'all' ? undefined : statusFilter.value,
      role_id: roleFilter.value === 'all' ? undefined : roleFilter.value,
      page: page.value,
      page_size: pageSize,
    })
    users.value = result.items
    total.value = result.total
    selectedIds.value = selectedIds.value.filter((id) =>
      result.items.some((user) => user.id === id),
    )
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    loading.value = false
  }
}

async function loadEffectivePermissions(): Promise<void> {
  if (!selectedRoleIds.value.length || !canPlatform('role:read')) {
    effectiveCodes.value = []
    return
  }
  try {
    const details = await Promise.all(
      selectedRoleIds.value.map((id) => api.roles.get(id)),
    )
    // 与后端 security.py 口径一致：仅汇总启用状态（ACTIVE）角色的权限
    effectiveCodes.value = [
      ...new Set(
        details
          .filter((item) => item.status === 'ACTIVE')
          .flatMap((item) => item.permission_codes),
      ),
    ]
  } catch {
    effectiveCodes.value = []
  }
}

async function openUser(user: SystemUser): Promise<void> {
  createMode.value = false
  drawerOpen.value = true
  selected.value = null
  selectedRoleIds.value = user.roles
    .filter((role) => role.scope === 'PLATFORM')
    .map((role) => role.id)
  tempPassword.value = null
  try {
    const detail = await api.users.get(user.id)
    selected.value = detail
    selectedRoleIds.value = detail.roles
      .filter((role) => role.scope === 'PLATFORM')
      .map((role) => role.id)
    domainAssignments.value = (detail.domains ?? []).map((item) => ({ domain_id: item.domain_id, role_id: item.role_id }))
    await loadEffectivePermissions()
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

function openCreate(): void {
  createMode.value = true
  drawerOpen.value = true
  selected.value = null
  selectedRoleIds.value = []
  effectiveCodes.value = []
  tempPassword.value = null
  createForm.username = ''
  createForm.display_name = ''
  createForm.email = ''
  createForm.phone = ''
  createForm.password = ''
  const defaultRole = canPlatform('role:assign')
    ? roles.value.find((role) => role.code === 'PLATFORM_MEMBER' && role.status === 'ACTIVE')
    : undefined
  createForm.role_ids = defaultRole ? [defaultRole.id] : []
}

function closeDrawer(): void {
  drawerOpen.value = false
  createMode.value = false
  tempPassword.value = null
}

const { onBackdropPointerDown, onBackdropClick } = useBackdropDismiss(closeDrawer)

function onKeydown(event: KeyboardEvent): void {
  if (event.key === 'Escape' && drawerOpen.value) closeDrawer()
}

function toggleSelect(userId: number): void {
  selectedIds.value = selectedIds.value.includes(userId)
    ? selectedIds.value.filter((id) => id !== userId)
    : [...selectedIds.value, userId]
}

function toggleAll(): void {
  selectedIds.value = allChecked.value ? [] : users.value.map((user) => user.id)
}

// ---- PENDING 自助注册审批 ----
async function approveRegistration(): Promise<void> {
  if (!selected.value) return
  saving.value = true
  try {
    selected.value = await onboardingApi.users.approve(selected.value.id)
    toast.success('账号已批准激活')
    await loadUsers()
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    saving.value = false
  }
}

async function rejectRegistration(): Promise<void> {
  if (!selected.value) return
  saving.value = true
  try {
    selected.value = await onboardingApi.users.reject(selected.value.id)
    toast.success('注册申请已拒绝')
    await loadUsers()
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    saving.value = false
  }
}

// ---- 多业务域角色批量编辑（员工 → 主管一键提拔）----
function toggleDomain(domainId: number): void {
  const exists = domainAssignments.value.find((item) => item.domain_id === domainId)
  const defaultRole = domainRoles.value[0]?.id
  if (exists) domainAssignments.value = domainAssignments.value.filter((item) => item.domain_id !== domainId)
  else if (defaultRole) domainAssignments.value = [...domainAssignments.value, { domain_id: domainId, role_id: defaultRole }]
}

function setDomainRole(domainId: number, roleId: number): void {
  domainAssignments.value = domainAssignments.value.map((item) => (item.domain_id === domainId ? { ...item, role_id: roleId } : item))
}

async function saveDomainRoles(): Promise<void> {
  if (!selected.value || !canPlatform('domain:manage')) return
  saving.value = true
  try {
    const updated = await onboardingApi.users.setDomainRoles(
      selected.value.id,
      domainAssignments.value,
    )
    selected.value = { ...selected.value, ...updated }
    toast.success('多业务域角色已保存：升权即时生效，降权 / 移除会话与相关令牌立即失效')
    await loadUsers()
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    saving.value = false
  }
}

async function toggleRole(roleId: number): Promise<void> {
  selectedRoleIds.value = selectedRoleIds.value.includes(roleId)
    ? selectedRoleIds.value.filter((id) => id !== roleId)
    : [...selectedRoleIds.value, roleId]
  await loadEffectivePermissions()
}

async function saveRoles(): Promise<void> {
  if (!selected.value) return
  saving.value = true
  try {
    const updated = await api.users.setRoles(selected.value.id, selectedRoleIds.value)
    selected.value = { ...selected.value, ...updated }
    toast.success('角色已保存，关联用户会话已失效')
    await loadUsers()
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    saving.value = false
  }
}

async function saveCreate(): Promise<void> {
  if (!createForm.username.trim() || !createForm.display_name.trim() || !createForm.password) {
    toast.error('请填写用户名、展示名和初始密码')
    return
  }
  saving.value = true
  try {
    await api.users.create({
      username: createForm.username.trim(),
      display_name: createForm.display_name.trim(),
      email: createForm.email.trim() || null,
      phone: createForm.phone.trim() || null,
      password: createForm.password,
      role_ids: createForm.role_ids,
    })
    toast.success('用户已创建')
    closeDrawer()
    await loadUsers()
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    saving.value = false
  }
}

async function setStatus(status: 'ACTIVE' | 'DISABLED'): Promise<void> {
  if (!selected.value) return
  saving.value = true
  try {
    selected.value = await api.users.update(selected.value.id, { status })
    toast.success(status === 'ACTIVE' ? '账号已启用' : '账号已禁用，会话已失效')
    await loadUsers()
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    saving.value = false
  }
}

async function unlock(): Promise<void> {
  if (!selected.value) return
  saving.value = true
  try {
    selected.value = await api.users.unlock(selected.value.id)
    toast.success('账号已解锁')
    await loadUsers()
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    saving.value = false
  }
}

async function resetPassword(): Promise<void> {
  if (!selected.value) return
  saving.value = true
  try {
    const result = await api.users.resetPassword(selected.value.id)
    tempPassword.value = result.temp_password
    toast.success('临时密码已生成')
    await loadUsers()
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    saving.value = false
  }
}

async function bulkDisable(): Promise<void> {
  if (!selectedIds.value.length) return
  const ids = selectedIds.value.filter((id) => id !== auth.user?.id)
  if (!ids.length) {
    toast.error('不能禁用当前登录账号')
    return
  }
  saving.value = true
  try {
    const results = await Promise.allSettled(
      ids.map((id) => api.users.update(id, { status: 'DISABLED' })),
    )
    const okCount = results.filter((r) => r.status === 'fulfilled').length
    const failed = results.filter((r) => r.status === 'rejected')
    if (okCount > 0) toast.success(`已禁用 ${okCount} 个账号`)
    if (failed.length > 0) {
      const firstReason = failed[0].status === 'rejected' ? failed[0].reason : null
      toast.error(`${failed.length} 个账号禁用失败：${errorMessage(firstReason)}`)
    }
    selectedIds.value = []
  } finally {
    saving.value = false
    await loadUsers()
  }
}

async function copyTempPassword(): Promise<void> {
  if (!tempPassword.value) return
  try {
    await navigator.clipboard.writeText(tempPassword.value)
    toast.success('临时密码已复制')
  } catch {
    toast.error('复制失败，请手动选择密码')
  }
}

let searchTimer: number | undefined

function reloadFromFirstPage(): void {
  if (page.value !== 1) {
    page.value = 1
    return
  }
  void loadUsers()
}

watch(keyword, () => {
  window.clearTimeout(searchTimer)
  searchTimer = window.setTimeout(reloadFromFirstPage, 300)
})

watch([statusFilter, roleFilter], reloadFromFirstPage)

watch(page, () => void loadUsers())

onMounted(async () => {
  document.addEventListener('keydown', onKeydown)
  await Promise.all([loadRoles(), loadPermissions(), loadUsers()])
})

onBeforeUnmount(() => {
  window.clearTimeout(searchTimer)
  document.removeEventListener('keydown', onKeydown)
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
      <h1 class="text-[23px] font-semibold leading-tight tracking-[-0.035em] text-ink">用户管理</h1>
      <p class="mt-1.5 max-w-xl text-[11.5px] leading-relaxed text-slate-500">
        管理当前系统的全部账号。点击用户行打开右侧详情，支持批量勾选与批量禁用。
      </p>
    </div>
    <div class="flex items-center gap-2 max-md:w-full">
      <button v-if="canPlatform('user:write')" class="btn-primary max-md:ml-auto" @click="openCreate">
        <svg class="h-3.5 w-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
          <path stroke-linecap="round" d="M12 5v14M5 12h14" />
        </svg>
        新建用户
      </button>
    </div>
  </section>

  <AccessTabs class="mb-4" />

  <div class="card overflow-hidden">
    <div class="flex flex-wrap items-center gap-2 border-b border-line-soft px-3 py-2.5">
      <label class="flex h-[30px] items-center gap-1.5 rounded-lg border border-line bg-white px-2.5 text-slate-400 focus-within:border-indigo-200">
        <svg class="h-3 w-3" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
          <circle cx="11" cy="11" r="7" />
          <path stroke-linecap="round" d="m20 20-3.5-3.5" />
        </svg>
        <input
          v-model="keyword"
          class="w-40 border-0 bg-transparent text-[11px] text-ink outline-hidden"
          placeholder="搜索姓名或用户名（分号分隔多词）"
        />
      </label>
      <select v-model="roleFilter" class="h-[30px] rounded-lg border border-line bg-white px-2 text-[11px] text-ink-soft outline-hidden">
        <option value="all">全部角色</option>
        <option v-for="role in platformRoles" :key="role.id" :value="role.id">{{ role.name }}</option>
      </select>
      <select v-model="statusFilter" class="h-[30px] rounded-lg border border-line bg-white px-2 text-[11px] text-ink-soft outline-hidden">
        <option value="all">全部状态</option>
<option value="PENDING">待审批</option>
            <option value="ACTIVE">启用</option>
        <option value="DISABLED">已禁用</option>
        <option value="LOCKED">已锁定</option>
      </select>
      <span class="text-[9px] text-slate-400">点击行查看详情</span>
      <span class="ml-auto text-[9.5px] text-slate-500">已选 {{ selectedIds.length }} 项</span>
      <button v-if="canPlatform('user:write')" class="btn btn-xs" :disabled="!selectedIds.length || saving" @click="bulkDisable">批量禁用</button>
    </div>

    <div class="overflow-x-auto">
      <table class="min-w-[760px] w-full border-collapse text-left">
        <thead>
          <tr class="border-b border-line-soft bg-[#fcfcfd] text-[8.5px] uppercase tracking-[0.1em] text-slate-400">
            <th class="w-8 px-3 py-2.5">
              <input
                type="checkbox"
                class="h-3.5 w-3.5 rounded-sm border-slate-300 accent-indigo-600"
                :checked="allChecked"
                @change="toggleAll"
              />
            </th>
            <th class="px-3 py-2.5">用户</th>
<th class="px-3 py-2.5">角色</th>
            <th class="px-3 py-2.5 max-xl:hidden">领域 / 项目</th>
            <th class="px-3 py-2.5">状态</th>
            <th class="px-3 py-2.5 max-lg:hidden">最近登录</th>
            <th class="px-3 py-2.5 max-xl:hidden">创建时间</th>
            <th class="w-14 px-3 py-2.5">操作</th>
          </tr>
        </thead>
        <tbody>
          <tr
            v-for="user in users"
            :key="user.id"
            class="cursor-pointer border-b border-line-soft transition last:border-0 hover:bg-[#fafaff]"
            :class="selected?.id === user.id ? 'bg-[#f7f7ff] shadow-[inset_2px_0_0_#4f46e5]' : ''"
            @click="openUser(user)"
          >
            <td class="px-3 py-2.5" @click.stop>
              <input
                type="checkbox"
                class="h-3.5 w-3.5 rounded-sm border-slate-300 accent-indigo-600"
                :checked="selectedIds.includes(user.id)"
                @change="toggleSelect(user.id)"
              />
            </td>
            <td class="px-3 py-2.5">
              <div class="flex items-center gap-2">
                <span class="grid h-7 w-7 place-items-center rounded-lg bg-indigo-50 text-[10px] font-bold text-indigo-700">
                  {{ user.display_name.slice(0, 1) }}
                </span>
                <span>
                  <span class="block text-[11px] font-semibold text-ink">{{ user.display_name }}</span>
                  <span class="block text-[9px] text-slate-400">{{ user.username }}</span>
                </span>
              </div>
            </td>
            <td class="px-3 py-2.5">
              <span
                v-for="role in user.roles.slice(0, 1)"
                :key="role.id"
                class="inline-flex items-center rounded-full border px-2 py-0.5 text-[9px] font-semibold"
                :class="{
                  'border-indigo-200 bg-indigo-50 text-indigo-700': roleTone(role.code) === 'indigo',
                  'border-violet-200 bg-violet-50 text-violet-700': roleTone(role.code) === 'violet',
                  'border-amber-200 bg-amber-50 text-amber-700': roleTone(role.code) === 'amber',
                  'border-emerald-200 bg-emerald-50 text-emerald-700': roleTone(role.code) === 'emerald',
                  'border-slate-200 bg-slate-100 text-slate-600': roleTone(role.code) === 'slate',
                }"
              >
                {{ role.name }}
              </span>
              <span v-if="user.roles.length > 1" class="ml-1 text-[9px] text-slate-400">+{{ user.roles.length - 1 }}</span>
            </td>
<td class="px-3 py-2.5 text-[9.5px] text-slate-500 max-xl:hidden">{{ user.domain_count ?? 0 }} 域 · {{ user.project_count ?? 0 }} 项目</td>
            <td class="px-3 py-2.5">
              <span class="inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[9px] font-semibold" :class="statusTone(user.status)">
                <span class="h-1.5 w-1.5 rounded-full bg-current" />
                {{ statusLabel(user.status) }}
              </span>
            </td>
            <td class="px-3 py-2.5 text-[9.5px] text-slate-500 max-lg:hidden">{{ dateLabel(user.last_login_at) }}</td>
            <td class="px-3 py-2.5 text-[9.5px] text-slate-500 max-xl:hidden">{{ dayLabel(user.created_at) }}</td>
            <td class="px-3 py-2.5" @click.stop>
              <button class="btn btn-xs btn-ghost" @click="openUser(user)">详情</button>
            </td>
          </tr>
          <tr v-if="!users.length">
<td colspan="8" class="px-3 py-12 text-center text-[11px] text-slate-400">
              {{ loading ? '加载中…' : '暂无用户' }}
            </td>
          </tr>
        </tbody>
      </table>
    </div>

    <div class="flex items-center justify-between gap-3 border-t border-line-soft px-3 py-2.5 text-[9px] text-slate-400">
      <span>共 {{ total }} 个账号</span>
      <div class="flex items-center gap-1">
        <button class="btn btn-xs" :disabled="page <= 1" @click="page -= 1">‹</button>
        <span class="px-1 text-slate-500">{{ page }} / {{ pageCount }}</span>
        <button class="btn btn-xs" :disabled="page >= pageCount" @click="page += 1">›</button>
      </div>
    </div>
  </div>

  <Teleport to="body">
    <Transition name="drawer">
      <div v-if="drawerOpen" class="fixed inset-0 z-50 pointer-events-none">
        <div
          class="absolute inset-0 bg-slate-900/10 pointer-events-auto"
          @pointerdown="onBackdropPointerDown"
          @click="onBackdropClick"
        />
        <aside class="pointer-events-auto absolute right-4 top-20 bottom-4 flex w-[380px] max-w-[calc(100vw-2rem)] flex-col overflow-hidden rounded-2xl border border-line bg-white shadow-2xl max-md:right-2 max-md:top-16">
          <div class="flex items-center justify-between border-b border-line-soft px-4 py-3">
            <div>
              <p class="text-[11px] font-semibold text-ink">{{ createMode ? '新建用户' : '用户详情' }}</p>
              <p class="mt-0.5 text-[9px] text-slate-400">{{ createMode ? '账号创建后默认要求首次登录改密' : '账号、角色与权限' }}</p>
            </div>
            <button class="grid h-7 w-7 place-items-center rounded-lg text-slate-400 hover:bg-canvas hover:text-ink" @click="closeDrawer">
              <svg class="h-3.5 w-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                <path stroke-linecap="round" d="M6 6l12 12M18 6 6 18" />
              </svg>
            </button>
          </div>

          <div v-if="tempPassword" class="mx-4 mt-3 rounded-xl border border-amber-200 bg-amber-50 px-3 py-2.5">
            <p class="text-[9px] font-semibold text-amber-800">临时密码（仅展示一次）</p>
            <div class="mt-1 flex items-center gap-2">
              <code class="flex-1 break-all text-[11px] font-semibold text-amber-900">{{ tempPassword }}</code>
              <button class="btn btn-xs" @click="copyTempPassword">复制</button>
            </div>
          </div>

          <div v-if="createMode" class="flex-1 overflow-y-auto px-4 py-3">
            <div class="space-y-3">
              <label class="block">
                <span class="label">用户名</span>
                <input v-model="createForm.username" class="input" placeholder="如 zhangsan" />
              </label>
              <label class="block">
                <span class="label">展示名</span>
                <input v-model="createForm.display_name" class="input" placeholder="如 张三" />
              </label>
              <label class="block">
                <span class="label">初始密码</span>
                <input v-model="createForm.password" type="password" class="input" placeholder="请输入初始密码" />
              </label>
              <div class="grid grid-cols-2 gap-2">
                <label class="block">
                  <span class="label">邮箱</span>
                  <input v-model="createForm.email" class="input" placeholder="可选" />
                </label>
                <label class="block">
                  <span class="label">手机</span>
                  <input v-model="createForm.phone" class="input" placeholder="可选" />
                </label>
              </div>
              <div>
                <span class="label">角色</span>
                <div class="mt-1 space-y-1">
                  <label v-for="role in platformRoles" :key="role.id" class="flex cursor-pointer items-start gap-2 rounded-lg border border-transparent px-2 py-1.5 hover:border-indigo-100 hover:bg-indigo-50/40">
                    <input v-model="createForm.role_ids" type="checkbox" :value="role.id" :disabled="!canPlatform('role:assign')" class="mt-0.5 h-3.5 w-3.5 rounded-sm border-slate-300 accent-indigo-600" />
                    <span><span class="block text-[10px] font-semibold text-ink-soft">{{ role.name }}</span><span class="block text-[9px] text-slate-400">{{ role.description || role.code }}</span></span>
                  </label>
                </div>
              </div>
            </div>
          </div>

          <div v-else-if="selected" class="flex-1 overflow-y-auto">
            <div class="flex items-center gap-3 border-b border-line-soft px-4 py-3">
              <span class="grid h-11 w-11 place-items-center rounded-xl bg-amber-50 text-[14px] font-bold text-amber-700">{{ selected.display_name.slice(0, 1) }}</span>
              <div class="min-w-0">
                <div class="flex items-center gap-1.5">
                  <p class="text-[13px] font-semibold text-ink">{{ selected.display_name }}</p>
                  <span v-if="selected.roles[0]" class="rounded-full border border-indigo-200 bg-indigo-50 px-2 py-0.5 text-[8.5px] font-semibold text-indigo-700">{{ selected.roles[0].name }}</span>
                </div>
                <p class="mt-0.5 text-[9.5px] text-slate-400">{{ selected.username }}</p>
                <span class="mt-1 inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[8.5px] font-semibold" :class="statusTone(selected.status)">
                  <span class="h-1.5 w-1.5 rounded-full bg-current" />{{ statusLabel(selected.status) }}
                </span>
              </div>
            </div>

            <div class="flex gap-1.5 px-4 pt-3">
              <template v-if="selected.status === 'PENDING' && canPlatform('user:write')">
                <button class="btn btn-xs btn-primary" :disabled="saving" @click="approveRegistration">批准注册</button>
                <button class="btn btn-xs text-rose-600 border-rose-200" :disabled="saving" @click="rejectRegistration">拒绝注册</button>
              </template>
              <button v-if="canPlatform('user:reset_password')" class="btn btn-xs" :disabled="saving" @click="resetPassword">重置密码</button>
              <button v-if="selected.status === 'LOCKED' && canPlatform('user:write')" class="btn btn-xs" :disabled="saving" @click="unlock">解锁</button>
              <button
                v-else-if="canPlatform('user:write')"
                class="btn btn-xs"
                :class="selected.status === 'ACTIVE' ? 'text-rose-600 border-rose-200' : ''"
                :disabled="saving"
                @click="setStatus(selected.status === 'ACTIVE' ? 'DISABLED' : 'ACTIVE')"
              >
                {{ selected.status === 'ACTIVE' ? '禁用账号' : '启用账号' }}
              </button>
            </div>

            <div class="px-4 py-3">
              <p class="mb-1.5 text-[8.5px] font-semibold uppercase tracking-[0.1em] text-slate-400">基础信息</p>
              <div class="grid grid-cols-2 gap-2.5">
                <div><p class="text-[8.5px] text-slate-400">邮箱</p><p class="mt-0.5 truncate text-[10px] text-ink-soft">{{ selected.email || '—' }}</p></div>
                <div><p class="text-[8.5px] text-slate-400">手机</p><p class="mt-0.5 text-[10px] text-ink-soft">{{ selected.phone || '—' }}</p></div>
                <div><p class="text-[8.5px] text-slate-400">最近登录</p><p class="mt-0.5 text-[10px] text-ink-soft">{{ dateLabel(selected.last_login_at) }}</p></div>
                <div><p class="text-[8.5px] text-slate-400">创建时间</p><p class="mt-0.5 text-[10px] text-ink-soft">{{ dayLabel(selected.created_at) }}</p></div>
                <div><p class="text-[8.5px] text-slate-400">登录 IP</p><p class="mt-0.5 text-[9.5px] font-mono text-ink-soft">{{ selected.last_login_ip || '—' }}</p></div>
                <div><p class="text-[8.5px] text-slate-400">用户 ID</p><p class="mt-0.5 text-[9.5px] font-mono text-ink-soft">usr_{{ String(selected.id).padStart(3, '0') }}</p></div>
              </div>
            </div>

            <div class="border-t border-line-soft px-4 py-3">
              <div class="mb-1.5 flex items-center justify-between">
                <p class="text-[8.5px] font-semibold uppercase tracking-[0.1em] text-slate-400">角色</p>
                <span class="text-[8.5px] text-slate-400">已选 {{ selectedRoleIds.length }} 个</span>
              </div>
              <div class="space-y-0.5">
                <label v-for="role in platformRoles" :key="role.id" class="flex cursor-pointer items-start gap-2 rounded-lg border border-transparent px-2 py-1.5 hover:border-indigo-100 hover:bg-indigo-50/40">
                  <input
                    type="checkbox"
                    class="mt-0.5 h-3.5 w-3.5 rounded-sm border-slate-300 accent-indigo-600"
                    :checked="selectedRoleIds.includes(role.id)"
                    :disabled="!canPlatform('role:assign')"
                    @change="toggleRole(role.id)"
                  />
                  <span class="flex-1"><span class="block text-[10px] font-semibold text-ink-soft">{{ role.name }}</span><span class="block text-[8.5px] text-slate-400">{{ role.description || role.code }}</span></span>
                  <span class="text-[8.5px] text-slate-400">{{ role.user_count }} 人</span>
                </label>
              </div>
            </div>

            <div class="border-t border-line-soft px-4 py-3">
              <div class="mb-1.5 flex items-center justify-between">
                <p class="text-[8.5px] font-semibold uppercase tracking-[0.1em] text-slate-400">负责的业务域（多领域主管一键提拔）</p>
                <button v-if="canPlatform('domain:manage')" class="btn btn-xs btn-primary" :disabled="saving || !selected" @click="saveDomainRoles">保存领域角色</button>
              </div>
              <div v-if="!canPlatform('domain:manage')" class="text-[9px] text-slate-400">仅具备「全局领域治理」权限的管理员可批量编辑。</div>
              <div class="space-y-0.5">
                <div v-for="domain in domainDirectory" :key="domain.id" class="flex items-center gap-2 rounded-lg px-2 py-1.5 hover:bg-canvas">
                  <label class="flex flex-1 cursor-pointer items-center gap-2">
                    <input
                      v-if="canPlatform('domain:manage')"
                      type="checkbox"
                      class="h-3.5 w-3.5 rounded-sm border-slate-300 accent-indigo-600"
                      :checked="domainAssignments.some((item) => item.domain_id === domain.id)"
                      @change="toggleDomain(domain.id)"
                    />
                    <span class="text-[10px] font-semibold text-ink-soft">{{ domain.name }}</span>
                    <span class="font-mono text-[8.5px] text-slate-400">{{ domain.code }}</span>
                  </label>
                  <select
                    v-if="domainAssignments.some((item) => item.domain_id === domain.id)"
                    class="input sm:max-w-[150px]"
                    :disabled="!canPlatform('domain:manage')"
                    :value="domainAssignments.find((item) => item.domain_id === domain.id)?.role_id"
                    @change="setDomainRole(domain.id, Number(($event.target as HTMLSelectElement).value))"
                  >
                    <option v-for="role in domainRoles" :key="role.id" :value="role.id">{{ role.name }}</option>
                  </select>
                </div>
              </div>
            </div>

            <div class="border-t border-line-soft px-4 py-3">
              <p class="mb-1.5 text-[8.5px] font-semibold uppercase tracking-[0.1em] text-slate-400">直属项目归属</p>
              <div v-if="!selected.projects?.length" class="text-[9px] text-slate-400">无直属项目（可能通过业务域角色派生访问）</div>
              <div v-else class="flex flex-wrap gap-1">
                <span v-for="item in selected.projects" :key="item.project_id" class="rounded-md border border-line bg-slate-50 px-2 py-1 text-[8.5px] text-slate-600">
                  {{ item.project_name }} · {{ item.stage }} · {{ item.role_name }}
                </span>
              </div>
            </div>

            <div class="border-t border-line-soft px-4 py-3">
              <div class="mb-1.5 flex items-center justify-between">
                <p class="text-[8.5px] font-semibold uppercase tracking-[0.1em] text-slate-400">平台角色生效权限</p>
                <span class="text-[9px] font-semibold text-indigo-600">{{ effectiveCodes.length }} 项</span>
              </div>
              <div class="flex flex-wrap gap-1">
                <span v-for="chip in effectiveChips" :key="chip" class="rounded-md border border-line bg-slate-50 px-2 py-1 text-[8.5px] text-slate-600">{{ chip }}</span>
                <span v-if="effectiveCodes.length > 5" class="rounded-md border border-indigo-200 bg-indigo-50 px-2 py-1 text-[8.5px] font-semibold text-indigo-700">+{{ effectiveCodes.length - 5 }} 项</span>
                <span v-if="!effectiveCodes.length" class="text-[9px] text-slate-400">未分配角色</span>
              </div>
            </div>

            <div class="mx-4 mb-3 rounded-lg border border-amber-200 bg-amber-50 px-2.5 py-2 text-[9px] leading-relaxed text-amber-800">
调整平台角色、多业务域角色或禁用账号后，该用户现有登录会话立即失效；降权 / 移除会同步吊销失去资格项目的令牌。
            </div>
          </div>

          <div class="flex justify-end gap-1.5 border-t border-line-soft bg-[#fcfcfd] px-4 py-2.5">
            <button class="btn btn-xs btn-ghost" @click="closeDrawer">取消</button>
            <button v-if="createMode" class="btn btn-xs btn-primary" :disabled="saving" @click="saveCreate">创建用户</button>
            <button v-else-if="canPlatform('role:assign')" class="btn btn-xs btn-primary" :disabled="saving || !selected" @click="saveRoles">保存变更</button>
          </div>
        </aside>
      </div>
    </Transition>
  </Teleport>
</template>

<style scoped>
.drawer-enter-active,
.drawer-leave-active {
  transition: opacity 0.2s;
}
.drawer-enter-active aside,
.drawer-leave-active aside {
  transition: transform 0.2s;
}
.drawer-enter-from,
.drawer-leave-to {
  opacity: 0;
}
.drawer-enter-from aside,
.drawer-leave-to aside {
  transform: translateX(16px);
}
</style>

