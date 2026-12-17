<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { api } from '../api'
import { ApiError } from '../api/client'
import { useBackdropDismiss } from '../composables/useBackdropDismiss'
import { useConfirm } from '../composables/useConfirm'
import { useAuthStore } from '../stores/auth'
import { useToastStore } from '../stores/toast'
import AccessTabs from './AccessTabs.vue'
import PageHeader from '../components/PageHeader.vue'
import PaginationBar from '../components/PaginationBar.vue'
import { readPageSize, savePageSize } from '../utils/pagination'
import type {
  Permission,
  Role,
  SystemUser,
  SystemUserDetail,
} from '../types'
import { usePermissions } from '../composables/usePermissions'
import { onboardingApi } from '../api/onboarding'
import SelectButton from '../components/SelectButton.vue'

const auth = useAuthStore()

const { canPlatform } = usePermissions()
const toast = useToastStore()
const confirm = useConfirm()

const users = ref<SystemUser[]>([])
const roles = ref<Role[]>([])
const permissions = ref<Permission[]>([])
// ARCH-001 §6.3：多业务域角色批量编辑
const domainRoles = ref<Role[]>([])
const domainDirectory = ref<Array<{ id: number; code: string; name: string }>>([])
const domainAssignments = ref<Array<{ domain_id: number; role_id: number }>>([])
const PAGE_SIZE_OPTIONS = [20, 50, 100]
const total = ref(0)
const page = ref(1)
const pageSize = ref(readPageSize('access.users.pageSize', 20, PAGE_SIZE_OPTIONS))
const keyword = ref('')
const statusFilter = ref('all')
const roleFilter = ref<'all' | number>('all')
const loading = ref(false)

const selectedIds = ref<number[]>([])
const drawerOpen = ref(false)
const createMode = ref(false)
const drawerTab = ref<'platform' | 'workspaces'>('platform')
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
const createPasswordConfirm = ref('')
const showCreatePassword = ref(false)
const showCreatePasswordConfirm = ref(false)

const permissionMap = computed(
  () => new Map(permissions.value.map((item) => [item.code, item])),
)
const canManageSelected = computed(
  () => Boolean(selected.value && selected.value.can_manage !== false),
)

const effectiveChips = computed(() =>
  effectiveCodes.value
    .slice(0, 5)
    .map((code) => permissionMap.value.get(code)?.name ?? code),
)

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

function roleDisplayRank(code: string): number {
  if (code === 'SYSTEM_ADMIN') return 0
  if (code === 'PLATFORM_MEMBER') return 2
  return 1
}

function orderedRoles<T extends { id: number; code: string }>(items: T[]): T[] {
  return [...items].sort((a, b) => roleDisplayRank(a.code) - roleDisplayRank(b.code) || a.id - b.id)
}

const platformRoles = computed(() =>
  orderedRoles(roles.value.filter((role) => role.scope === 'PLATFORM')),
)

const savedPlatformRoleIds = computed(() =>
  (selected.value?.roles ?? [])
    .filter((role) => role.scope === 'PLATFORM')
    .map((role) => role.id)
    .sort((a, b) => a - b),
)

const platformRolesDirty = computed(() => {
  if (!selected.value) return false
  const current = [...selectedRoleIds.value].sort((a, b) => a - b)
  const saved = savedPlatformRoleIds.value
  return current.length !== saved.length || current.some((id, index) => id !== saved[index])
})

const savedDomainAssignments = computed(() =>
  (selected.value?.domains ?? [])
    .map((item) => ({ domain_id: item.domain_id, role_id: item.role_id }))
    .sort((a, b) => a.domain_id - b.domain_id),
)

const domainRolesDirty = computed(() => {
  if (!selected.value) return false
  const current = [...domainAssignments.value].sort((a, b) => a.domain_id - b.domain_id)
  const saved = savedDomainAssignments.value
  return (
    current.length !== saved.length ||
    current.some(
      (item, index) =>
        item.domain_id !== saved[index]?.domain_id || item.role_id !== saved[index]?.role_id,
    )
  )
})

const canSavePlatformRoles = computed(
  () => canPlatform('role:assign') && canManageSelected.value && platformRolesDirty.value,
)
const canSaveDomainRoles = computed(
  () => canPlatform('domain:manage') && canManageSelected.value && domainRolesDirty.value,
)
const hasUnsavedChanges = computed(
  () => !createMode.value && (canSavePlatformRoles.value || canSaveDomainRoles.value),
)
const unsavedSections = computed<string[]>(() => {
  const parts: string[] = []
  if (canSavePlatformRoles.value) parts.push('平台角色')
  if (canSaveDomainRoles.value) parts.push('项目角色')
  return parts
})
const hasPendingRoleError = computed(
  () => canSavePlatformRoles.value && selectedRoleIds.value.length === 0,
)
const isSelectedSystemAdmin = computed(() => {
  const adminRole = platformRoles.value.find((role) => role.code === 'SYSTEM_ADMIN')
  if (adminRole && selectedRoleIds.value.includes(adminRole.id)) return true
  return Boolean(selected.value?.roles.some((role) => role.code === 'SYSTEM_ADMIN'))
})
const workspaceMembershipCount = computed(
  () => domainAssignments.value.length + (selected.value?.projects?.length ?? 0),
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
      page_size: pageSize.value,
    })
    if (page.value > 1 && result.items.length === 0 && result.total > 0) {
      page.value = Math.max(1, Math.ceil(result.total / pageSize.value))
      return
    }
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
  if (drawerOpen.value && !createMode.value && selected.value?.id !== user.id && hasUnsavedChanges.value) {
    const confirmed = await confirm({
      title: '放弃未保存变更',
      message: `当前用户的「${unsavedSections.value.join('、')}」尚未保存，确定切换用户吗？`,
      confirmText: '放弃并切换',
      tone: 'warning',
    })
    if (!confirmed) return
  }
  createMode.value = false
  drawerTab.value = 'platform'
  drawerOpen.value = true
  selected.value = null
  selectedRoleIds.value = user.roles
    .filter((role) => role.scope === 'PLATFORM')
    .map((role) => role.id)
  domainAssignments.value = []
  tempPassword.value = null
  try {
    const [detail, directory] = await Promise.all([
      api.users.get(user.id),
      canPlatform('domain:manage')
        ? onboardingApi.directory().catch(() => null)
        : Promise.resolve(null),
    ])
    if (directory) {
      domainDirectory.value = directory.domains.map((item) => ({
        id: item.id,
        code: item.code,
        name: item.name,
      }))
    }
    selected.value = detail
    selectedRoleIds.value = detail.roles
      .filter((role) => role.scope === 'PLATFORM')
      .map((role) => role.id)
    domainAssignments.value = (detail.domains ?? []).map((item) => ({
      domain_id: item.domain_id,
      role_id: item.role_id,
    }))
    await loadEffectivePermissions()
  } catch (exc) {
    toast.error(errorMessage(exc))
  }
}

function openCreate(): void {
  createMode.value = true
  drawerTab.value = 'platform'
  drawerOpen.value = true
  selected.value = null
  selectedRoleIds.value = []
  domainAssignments.value = []
  effectiveCodes.value = []
  tempPassword.value = null
  createForm.username = ''
  createForm.display_name = ''
  createForm.email = ''
  createForm.phone = ''
  createForm.password = ''
  createPasswordConfirm.value = ''
  showCreatePassword.value = false
  showCreatePasswordConfirm.value = false
  const defaultRole = canPlatform('role:assign')
    ? roles.value.find((role) => role.code === 'PLATFORM_MEMBER' && role.status === 'ACTIVE')
    : undefined
  createForm.role_ids = defaultRole ? [defaultRole.id] : []
}

async function closeDrawer(force = false): Promise<void> {
  if (force !== true && hasUnsavedChanges.value) {
    const confirmed = await confirm({
      title: '放弃未保存变更',
      message: `当前用户的「${unsavedSections.value.join('、')}」尚未保存，关闭后修改将丢失。`,
      confirmText: '放弃并关闭',
      tone: 'warning',
    })
    if (!confirmed) return
  }
  drawerOpen.value = false
  createMode.value = false
  tempPassword.value = null
}

const { onBackdropPointerDown, onBackdropClick } = useBackdropDismiss(() => {
  void closeDrawer()
})

function onKeydown(event: KeyboardEvent): void {
  if (event.key === 'Escape' && drawerOpen.value) void closeDrawer()
}

function toggleSelect(userId: number): void {
  selectedIds.value = selectedIds.value.includes(userId)
    ? selectedIds.value.filter((id) => id !== userId)
    : [...selectedIds.value, userId]
}

function toggleAll(): void {
  selectedIds.value = allChecked.value
    ? []
    : users.value.filter((user) => user.can_manage !== false).map((user) => user.id)
}

// ---- PENDING 自助注册审批 ----
// AUDIT-005：approve / reject 返回的是审批单（ApprovalItem），不能直接赋给 selected（用户详情），
// 否则抽屉模板读取 display_name / username 时会抛 TypeError。审批后重新拉取用户详情。
async function refreshSelectedAfterRegistrationReview(
  targetId: number,
  options: { preserveUnsaved?: boolean } = {},
): Promise<boolean> {
  const keepPlatformRoles = Boolean(options.preserveUnsaved && platformRolesDirty.value)
  const keepDomainRoles = Boolean(options.preserveUnsaved && domainRolesDirty.value)
  const prevRoleIds = [...selectedRoleIds.value]
  const prevDomains = domainAssignments.value.map((item) => ({ ...item }))
  try {
    const detail = await api.users.get(targetId)
    selected.value = detail
    selectedRoleIds.value = keepPlatformRoles
      ? prevRoleIds
      : detail.roles
          .filter((role) => role.scope === 'PLATFORM')
          .map((role) => role.id)
    domainAssignments.value = keepDomainRoles
      ? prevDomains
      : (detail.domains ?? []).map((item) => ({
          domain_id: item.domain_id,
          role_id: item.role_id,
        }))
    await loadEffectivePermissions()
    return keepPlatformRoles || keepDomainRoles
  } catch (exc) {
    selected.value = null
    toast.error(errorMessage(exc))
    return false
  }
}

async function approveRegistration(): Promise<void> {
  if (!selected.value) return
  const targetId = selected.value.id
  saving.value = true
  try {
    const approval = await onboardingApi.users.approve(targetId)
    if (approval.status !== 'APPROVED') {
      throw new ApiError(409, 'APPROVAL_NOT_APPROVED', `审批单未通过（当前状态：${approval.status}）`)
    }
    const keptUnsaved = await refreshSelectedAfterRegistrationReview(targetId, {
      preserveUnsaved: true,
    })
    toast.success(
      keptUnsaved
        ? '账号已批准激活；您已勾选的角色尚未保存，请点击底部「保存更改」'
        : '账号已批准激活',
    )
    await loadUsers()
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    saving.value = false
  }
}

async function rejectRegistration(): Promise<void> {
  if (!selected.value) return
  const targetId = selected.value.id
  saving.value = true
  try {
    const approval = await onboardingApi.users.reject(targetId)
    if (approval.status !== 'REJECTED') {
      throw new ApiError(409, 'APPROVAL_NOT_REJECTED', `审批单未拒绝（当前状态：${approval.status}）`)
    }
    toast.success('注册申请已拒绝')
    await refreshSelectedAfterRegistrationReview(targetId)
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

async function toggleRole(roleId: number): Promise<void> {
  const clicked = platformRoles.value.find((role) => role.id === roleId)
  const memberRole = platformRoles.value.find((role) => role.code === 'PLATFORM_MEMBER')
  const adminRole = platformRoles.value.find((role) => role.code === 'SYSTEM_ADMIN')
  const isChecking = !selectedRoleIds.value.includes(roleId)
  let next = isChecking
    ? [...selectedRoleIds.value, roleId]
    : selectedRoleIds.value.filter((id) => id !== roleId)
  if (isChecking && clicked?.code === 'SYSTEM_ADMIN' && memberRole) {
    // 授予系统管理员时自动去掉冗余的默认空底座 PLATFORM_MEMBER，避免多角色角标错位
    next = next.filter((id) => id !== memberRole.id)
  } else if (isChecking && clicked?.code === 'PLATFORM_MEMBER' && adminRole) {
    // 切换回普通平台成员时同步取消系统管理员，避免权限未真正收回或产生歧义
    next = next.filter((id) => id !== adminRole.id)
  }
  selectedRoleIds.value = next
  await loadEffectivePermissions()
}

async function saveChanges(): Promise<void> {
  if (!selected.value || !hasUnsavedChanges.value) return
  if (canSavePlatformRoles.value && selectedRoleIds.value.length === 0) {
    toast.error('请至少保留一个平台角色')
    return
  }
  const targetId = selected.value.id
  const savePlatform = canSavePlatformRoles.value
  const saveDomain = canSaveDomainRoles.value
  saving.value = true
  let platformSaved = false
  let domainSaved = false
  try {
    if (savePlatform) {
      const updated = await api.users.setRoles(targetId, selectedRoleIds.value)
      selected.value = { ...selected.value, ...updated }
      platformSaved = true
    }
    if (saveDomain) {
      const updated = await onboardingApi.users.setDomainRoles(
        targetId,
        domainAssignments.value,
      )
      selected.value = { ...selected.value, ...updated }
      domainSaved = true
    }
    selectedRoleIds.value = (selected.value.roles ?? [])
      .filter((role) => role.scope === 'PLATFORM')
      .map((role) => role.id)
    domainAssignments.value = (selected.value.domains ?? []).map((item) => ({
      domain_id: item.domain_id,
      role_id: item.role_id,
    }))
    await loadEffectivePermissions()
    if (platformSaved && domainSaved) {
      toast.success('平台角色与项目角色已保存，关联用户会话已失效')
    } else if (platformSaved) {
      toast.success('平台角色已保存，关联用户会话已失效')
    } else if (domainSaved) {
      toast.success('项目角色已保存：升权即时生效，降权 / 移除会话与相关令牌立即失效')
    }
    await loadUsers()
  } catch (exc) {
    if (platformSaved && !domainSaved) {
      // 平台角色已落库、项目角色失败：先同步已成功的平台角色，避免用户误以为都没保存
      await loadUsers()
      toast.error(`平台角色已保存，但项目角色保存失败：${errorMessage(exc)}`)
    } else {
      toast.error(errorMessage(exc))
    }
  } finally {
    saving.value = false
  }
}

async function saveCreate(): Promise<void> {
  if (!createForm.username.trim() || !createForm.display_name.trim() || !createForm.password) {
    toast.error('请填写账号、展示名和初始密码')
    return
  }
  if (createForm.password !== createPasswordConfirm.value) {
    toast.error('两次输入的密码不一致')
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
    await closeDrawer(true)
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
  // AUDIT-035：重置他人密码不可逆（覆盖密码哈希 + 踢掉其全部会话），必须二次确认。
  const target = selected.value.display_name || selected.value.username
  const confirmed = await confirm({
    title: '重置密码',
    message: `确定重置「${target}」的密码吗？`,
    detail: '原密码将立即失效，该用户的全部登录会话会被踢掉，且无法恢复。',
    confirmText: '重置密码',
    tone: 'danger',
    icon: 'warning',
  })
  if (!confirmed) return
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
  // AUDIT-035：批量禁用会一次性封停多个账号，必须二次确认。
  const confirmed = await confirm({
    title: '批量禁用账号',
    message: `确定禁用已选的 ${ids.length} 个账号吗？`,
    detail: '被禁用的账号将立即无法登录；可在账号列表中逐一重新启用。',
    confirmText: '批量禁用',
    tone: 'danger',
    icon: 'warning',
  })
  if (!confirmed) return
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

function goPage(next: number): void {
  page.value = next
}

function changePageSize(size: number): void {
  pageSize.value = size
  savePageSize('access.users.pageSize', size)
  reloadFromFirstPage()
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
  <PageHeader
    eyebrow="ACCESS CONTROL · 用户管理"
    title="用户管理"
    description="管理平台账号、角色归属与状态，点击用户行打开详情抽屉。"
    class="mb-4"
  >
    <template v-if="canPlatform('user:write')" #actions>
      <button class="btn-primary" @click="openCreate">
        <svg class="h-3.5 w-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
          <path stroke-linecap="round" d="M12 5v14M5 12h14" />
        </svg>
        新建用户
      </button>
    </template>
  </PageHeader>

  <AccessTabs class="mb-4" />

  <div class="card overflow-hidden">
    <div class="flex flex-wrap items-center gap-2 border-b border-line-soft px-4 py-3">
      <label class="flex h-8 items-center gap-1.5 rounded-lg border border-line bg-white px-2.5 text-slate-400 focus-within:border-indigo-200">
        <svg class="h-3.5 w-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
          <circle cx="11" cy="11" r="7" />
          <path stroke-linecap="round" d="m20 20-3.5-3.5" />
        </svg>
        <input
          v-model="keyword"
          class="w-48 border-0 bg-transparent text-xs text-ink outline-hidden"
          placeholder="搜索姓名或用户名（分号分隔）"
        />
      </label>
      <select v-model="roleFilter" class="input !h-8 !w-36 !py-1 text-xs">
        <SelectButton />
        <option value="all">全部角色</option>
        <option v-for="role in platformRoles" :key="role.id" :value="role.id">{{ role.name }}</option>
      </select>
      <select v-model="statusFilter" class="input !h-8 !w-32 !py-1 text-xs">
        <SelectButton />
        <option value="all">全部状态</option>
        <option value="PENDING">待审批</option>
        <option value="ACTIVE">启用</option>
        <option value="DISABLED">已禁用</option>
        <option value="LOCKED">已锁定</option>
      </select>
      <span class="ml-auto text-xs text-slate-500">已选 {{ selectedIds.length }} 项</span>
      <button v-if="canPlatform('user:write')" class="btn btn-xs" :disabled="!selectedIds.length || saving" @click="bulkDisable">批量禁用</button>
    </div>

    <div class="overflow-x-auto">
      <table class="table-shell min-w-[680px]">
        <thead>
          <tr>
            <th class="th w-[4%]">
              <input
                type="checkbox"
                class="h-3.5 w-3.5 rounded-sm border-slate-300 accent-indigo-600"
                :checked="allChecked"
                @change="toggleAll"
              />
            </th>
            <th class="th w-[24%]">用户</th>
            <th class="th w-[15%]">角色</th>
            <th class="th w-[12%] max-xl:hidden">项目 / 团队</th>
            <th class="th w-[11%]">状态</th>
            <th class="th w-[17%] max-lg:hidden">最近登录</th>
            <th class="th w-[17%] max-xl:hidden">创建时间</th>
          </tr>
        </thead>
        <tbody>
          <tr
            v-for="user in users"
            :key="user.id"
            class="cursor-pointer"
            :class="selected?.id === user.id ? 'bg-[#f7f7ff] shadow-[inset_2px_0_0_#4f46e5]' : ''"
            @click="openUser(user)"
          >
            <td class="td" @click.stop>
              <input
                type="checkbox"
                class="h-3.5 w-3.5 rounded-sm border-slate-300 accent-indigo-600"
                :checked="selectedIds.includes(user.id)"
                @change="toggleSelect(user.id)"
              />
            </td>
            <td class="td">
              <div class="flex items-center gap-2.5">
                <span class="grid h-7 w-7 shrink-0 place-items-center rounded-lg bg-indigo-50 text-xs font-bold text-indigo-700">
                  {{ user.display_name.slice(0, 1) }}
                </span>
                <span class="min-w-0">
                  <span class="block truncate text-xs font-semibold text-ink">{{ user.display_name }}</span>
                  <span class="block truncate text-[11px] text-slate-400">{{ user.username }}</span>
                </span>
              </div>
            </td>
            <td class="td">
              <span
                v-for="role in orderedRoles(user.roles).slice(0, 1)"
                :key="role.id"
                class="inline-flex items-center rounded-full border px-2 py-0.5 text-[11px] font-medium"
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
              <span v-if="user.roles.length > 1" class="ml-1 text-[11px] text-slate-400">+{{ user.roles.length - 1 }}</span>
            </td>
            <td class="td text-xs text-slate-500 max-xl:hidden">{{ user.domain_count ?? 0 }} 域 · {{ user.project_count ?? 0 }} 项目</td>
            <td class="td">
              <span class="inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[11px] font-medium" :class="statusTone(user.status)">
                <span class="h-1.5 w-1.5 rounded-full bg-current" />
                {{ statusLabel(user.status) }}
              </span>
            </td>
            <td class="td text-xs text-slate-500 max-lg:hidden">{{ dateLabel(user.last_login_at) }}</td>
            <td class="td text-xs text-slate-500 max-xl:hidden">{{ dayLabel(user.created_at) }}</td>
          </tr>
          <tr v-if="!users.length">
            <td colspan="7" class="px-3 py-12 text-center text-xs text-slate-400">
              {{ loading ? '加载中…' : '暂无用户' }}
            </td>
          </tr>
        </tbody>
      </table>
    </div>

    <PaginationBar
      :total="total"
      :page="page"
      :page-size="pageSize"
      :page-size-options="PAGE_SIZE_OPTIONS"
      :loading="loading"
      unit="个账号"
      @update:page="goPage"
      @update:page-size="changePageSize"
    >
      <template v-if="selectedIds.length" #extra>
        <span
          class="inline-flex items-center rounded-full border border-brand-edge bg-brand-soft px-2 py-0.5 text-[10px] font-medium text-brand-deep"
        >
          已选 {{ selectedIds.length }} 个
        </span>
      </template>
    </PaginationBar>
  </div>

  <Teleport to="body">
    <Transition name="drawer">
      <div v-if="drawerOpen" class="fixed inset-0 z-50 pointer-events-none">
        <div
          class="absolute inset-0 bg-slate-950/25 backdrop-blur-[2px] pointer-events-auto"
          @pointerdown="onBackdropPointerDown"
          @click="onBackdropClick"
        />
        <aside class="pointer-events-auto absolute right-4 top-20 bottom-4 flex w-[380px] max-w-[calc(100vw-2rem)] flex-col overflow-hidden rounded-2xl border border-line bg-white shadow-2xl max-md:right-2 max-md:top-16">
          <div class="flex items-center justify-between border-b border-line-soft px-4 py-3">
            <div>
              <p class="text-sm font-semibold text-ink">{{ createMode ? '新建用户' : '用户详情' }}</p>
              <p class="mt-1 text-xs text-slate-500">{{ createMode ? '账号创建后默认要求首次登录改密' : '账号、角色与权限' }}</p>
            </div>
            <button class="grid h-7 w-7 place-items-center rounded-lg text-slate-400 hover:bg-canvas hover:text-ink" title="关闭" aria-label="关闭" @click="closeDrawer()">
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
                <span class="label">账号</span>
                <input v-model="createForm.username" class="input" placeholder="如 zhangsan" />
              </label>
              <label class="block">
                <span class="label">展示名</span>
                <input v-model="createForm.display_name" class="input" placeholder="如 张三" />
              </label>
              <label class="block">
                <span class="label">初始密码</span>
                <div class="relative">
                  <input
                    v-model="createForm.password"
                    :type="showCreatePassword ? 'text' : 'password'"
                    class="input pr-10"
                    placeholder="请输入初始密码"
                  />
                  <button
                    type="button"
                    class="absolute inset-y-0 right-0 grid w-10 place-items-center text-slate-400 transition hover:text-ink"
                    :aria-label="showCreatePassword ? '隐藏密码' : '显示密码'"
                    :title="showCreatePassword ? '隐藏密码' : '显示密码'"
                    @click="showCreatePassword = !showCreatePassword"
                  >
                    <svg v-if="showCreatePassword" class="h-4 w-4" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8">
                      <path stroke-linecap="round" stroke-linejoin="round" d="M3 3l18 18M10.6 10.6a2 2 0 0 0 2.8 2.8M9.4 5.3A9.9 9.9 0 0 1 12 5c5 0 9 4.5 9 7 0 .9-.7 2.1-1.9 3.2M6.3 6.3C4 7.8 3 9.6 3 12c0 2.5 4 7 9 7 1.2 0 2.3-.2 3.3-.6" />
                    </svg>
                    <svg v-else class="h-4 w-4" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8">
                      <path stroke-linecap="round" stroke-linejoin="round" d="M3 12s3.5-7 9-7 9 7 9 7-3.5 7-9 7-9-7-9-7Z" />
                      <circle cx="12" cy="12" r="2.6" />
                    </svg>
                  </button>
                </div>
              </label>
              <label class="block">
                <span class="label">确认密码</span>
                <div class="relative">
                  <input
                    v-model="createPasswordConfirm"
                    :type="showCreatePasswordConfirm ? 'text' : 'password'"
                    class="input pr-10"
                    placeholder="请再次输入初始密码"
                  />
                  <button
                    type="button"
                    class="absolute inset-y-0 right-0 grid w-10 place-items-center text-slate-400 transition hover:text-ink"
                    :aria-label="showCreatePasswordConfirm ? '隐藏密码' : '显示密码'"
                    :title="showCreatePasswordConfirm ? '隐藏密码' : '显示密码'"
                    @click="showCreatePasswordConfirm = !showCreatePasswordConfirm"
                  >
                    <svg v-if="showCreatePasswordConfirm" class="h-4 w-4" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8">
                      <path stroke-linecap="round" stroke-linejoin="round" d="M3 3l18 18M10.6 10.6a2 2 0 0 0 2.8 2.8M9.4 5.3A9.9 9.9 0 0 1 12 5c5 0 9 4.5 9 7 0 .9-.7 2.1-1.9 3.2M6.3 6.3C4 7.8 3 9.6 3 12c0 2.5 4 7 9 7 1.2 0 2.3-.2 3.3-.6" />
                    </svg>
                    <svg v-else class="h-4 w-4" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8">
                      <path stroke-linecap="round" stroke-linejoin="round" d="M3 12s3.5-7 9-7 9 7 9 7-3.5 7-9 7-9-7-9-7Z" />
                      <circle cx="12" cy="12" r="2.6" />
                    </svg>
                  </button>
                </div>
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
                  <label v-for="role in platformRoles" :key="role.id" class="flex cursor-pointer items-start gap-2 rounded-lg border border-transparent px-2 py-1.5 hover:border-indigo-100 hover:bg-indigo-50/40" :class="role.grantable === false ? 'opacity-50' : ''">
                    <input v-model="createForm.role_ids" type="checkbox" :value="role.id" :disabled="!canPlatform('role:assign') || role.grantable === false" class="mt-0.5 h-3.5 w-3.5 rounded-sm border-slate-300 accent-indigo-600" />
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
                  <span v-if="orderedRoles(selected.roles)[0]" class="rounded-full border border-indigo-200 bg-indigo-50 px-2 py-0.5 text-[8.5px] font-semibold text-indigo-700">{{ orderedRoles(selected.roles)[0].name }}</span>
                </div>
                <p class="mt-0.5 text-[9.5px] text-slate-400">{{ selected.username }}</p>
                <span class="mt-1 inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[8.5px] font-semibold" :class="statusTone(selected.status)">
                  <span class="h-1.5 w-1.5 rounded-full bg-current" />{{ statusLabel(selected.status) }}
                </span>
              </div>
            </div>

            <div v-if="canManageSelected" class="flex flex-wrap gap-1.5 px-4 pt-3">
              <template v-if="selected.status === 'PENDING' && canPlatform('user:write')">
                <button class="btn btn-xs btn-primary" :disabled="saving" @click="approveRegistration">通过</button>
                <button class="btn btn-xs text-rose-600 border-rose-200" :disabled="saving" @click="rejectRegistration">拒绝</button>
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
                {{ selected.status === 'ACTIVE' ? '禁用' : '启用' }}
              </button>
            </div>
            <div v-else class="px-4 pt-3 text-[10px] text-amber-700">
              该账号平台权限不低于当前账号，仅支持只读查看。
            </div>

            <!-- 抽屉分页：将「平台身份」与「项目/团队归属」清晰隔离，避免双保存按钮误点 -->
            <div class="mt-3 flex border-b border-line-soft px-4" role="tablist" aria-label="用户权限配置分类">
              <button
                type="button"
                role="tab"
                :aria-selected="drawerTab === 'platform'"
                class="relative -mb-px flex items-center gap-1.5 border-b-2 px-3 py-2 text-[11px] font-semibold transition"
                :class="
                  drawerTab === 'platform'
                    ? 'border-indigo-600 text-indigo-700'
                    : 'border-transparent text-slate-500 hover:text-ink'
                "
                @click="drawerTab = 'platform'"
              >
                <span>基础与平台角色</span>
                <span
                  v-if="canSavePlatformRoles"
                  class="h-1.5 w-1.5 rounded-full bg-amber-500"
                  title="平台角色有未保存更改"
                />
              </button>
              <button
                type="button"
                role="tab"
                :aria-selected="drawerTab === 'workspaces'"
                class="relative -mb-px flex items-center gap-1.5 border-b-2 px-3 py-2 text-[11px] font-semibold transition"
                :class="
                  drawerTab === 'workspaces'
                    ? 'border-indigo-600 text-indigo-700'
                    : 'border-transparent text-slate-500 hover:text-ink'
                "
                @click="drawerTab = 'workspaces'"
              >
                <span>项目与团队归属</span>
                <span class="rounded-full bg-slate-100 px-1.5 py-0.5 text-[9px] font-medium text-slate-600">
                  {{ workspaceMembershipCount }}
                </span>
                <span
                  v-if="canSaveDomainRoles"
                  class="h-1.5 w-1.5 rounded-full bg-amber-500"
                  title="项目角色有未保存更改"
                />
              </button>
            </div>

            <template v-if="drawerTab === 'platform'">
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
                <div class="mb-1 flex items-center justify-between">
                  <p class="text-[8.5px] font-semibold uppercase tracking-[0.1em] text-slate-400">平台角色（全局身份）</p>
                  <span class="text-[8.5px]" :class="canSavePlatformRoles ? 'font-semibold text-amber-600' : 'text-slate-400'">
                    {{ canSavePlatformRoles ? `待保存 · 已选 ${selectedRoleIds.length} 个` : `已选 ${selectedRoleIds.length} 个` }}
                  </span>
                </div>
                <p class="mb-2 text-[9px] leading-relaxed text-slate-400">
                  控制该账号的平台级管理能力；修改后点击抽屉底部「保存更改」生效。
                </p>
                <div class="space-y-0.5">
                  <label
                    v-for="role in platformRoles"
                    :key="role.id"
                    class="flex cursor-pointer items-start gap-2 rounded-lg border px-2 py-1.5 transition"
                    :class="[
                      selectedRoleIds.includes(role.id)
                        ? 'border-indigo-200 bg-indigo-50/40'
                        : 'border-transparent hover:border-indigo-100 hover:bg-indigo-50/30',
                      !canManageSelected || role.grantable === false ? 'opacity-60' : '',
                    ]"
                  >
                    <input
                      type="checkbox"
                      class="mt-0.5 h-3.5 w-3.5 rounded-sm border-slate-300 accent-indigo-600"
                      :checked="selectedRoleIds.includes(role.id)"
                      :disabled="!canPlatform('role:assign') || !canManageSelected || role.grantable === false"
                      @change="toggleRole(role.id)"
                    />
                    <span class="flex-1"><span class="block text-[10px] font-semibold text-ink-soft">{{ role.name }}</span><span class="block text-[8.5px] text-slate-400">{{ role.description || role.code }}</span></span>
                    <span class="text-[8.5px] text-slate-400">{{ role.user_count }} 人</span>
                  </label>
                </div>
                <p v-if="hasPendingRoleError" class="mt-2 text-[9.5px] font-medium text-rose-600">
                  请至少保留一个平台角色后再保存。
                </p>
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
            </template>

            <template v-else>
              <div v-if="isSelectedSystemAdmin" class="mx-4 mt-3 rounded-lg border border-indigo-200 bg-indigo-50 px-3 py-2 text-[9.5px] leading-relaxed text-indigo-800">
                该账号具备「系统管理员」平台身份，默认拥有全平台所有项目的完全管理权，无需额外逐个分配项目角色。
              </div>

              <div class="px-4 py-3">
                <div class="mb-1.5 flex items-center justify-between">
                  <p class="text-[8.5px] font-semibold uppercase tracking-[0.1em] text-slate-400">负责的项目</p>
                  <span class="text-[8.5px]" :class="canSaveDomainRoles ? 'font-semibold text-amber-600' : 'text-slate-400'">
                    {{ canSaveDomainRoles ? `待保存 · 已选 ${domainAssignments.length} 个` : `已分配 ${domainAssignments.length} 个` }}
                  </span>
                </div>
                <div v-if="!canPlatform('domain:manage')" class="mb-1.5 text-[9px] text-slate-400">仅具备「全局项目管理」权限的管理员可批量编辑。</div>
                <div v-if="!domainDirectory.length" class="rounded-lg border border-dashed border-line px-3 py-4 text-center text-[10px] text-slate-400">
                  当前平台尚未创建任何项目，创建项目后可在此批量分配项目角色。
                </div>
                <div v-else class="space-y-0.5">
                  <div v-for="domain in domainDirectory" :key="domain.id" class="flex items-center gap-2 rounded-lg px-2 py-1.5 hover:bg-canvas">
                    <label class="flex flex-1 cursor-pointer items-center gap-2">
                      <input
                        v-if="canPlatform('domain:manage')"
                        type="checkbox"
                        class="h-3.5 w-3.5 rounded-sm border-slate-300 accent-indigo-600"
                        :disabled="!canManageSelected"
                        :checked="domainAssignments.some((item) => item.domain_id === domain.id)"
                        @change="toggleDomain(domain.id)"
                      />
                      <span class="text-[10px] font-semibold text-ink-soft">{{ domain.name }}</span>
                      <span class="font-mono text-[8.5px] text-slate-400">{{ domain.code }}</span>
                    </label>
                    <select
                      v-if="domainAssignments.some((item) => item.domain_id === domain.id)"
                      class="input sm:max-w-[150px]"
                      :disabled="!canPlatform('domain:manage') || !canManageSelected"
                      :value="domainAssignments.find((item) => item.domain_id === domain.id)?.role_id"
                      @change="setDomainRole(domain.id, Number(($event.target as HTMLSelectElement).value))"
                    >
                      <SelectButton />
                      <option v-for="role in domainRoles" :key="role.id" :value="role.id" :disabled="role.grantable === false">{{ role.name }}</option>
                    </select>
                  </div>
                </div>
              </div>

              <div class="border-t border-line-soft px-4 py-3">
                <p class="mb-1.5 text-[8.5px] font-semibold uppercase tracking-[0.1em] text-slate-400">直属团队归属</p>
                <div v-if="!selected.projects?.length" class="text-[9px] text-slate-400">无直属团队（可能通过项目角色自动继承访问）</div>
                <div v-else class="flex flex-wrap gap-1">
                  <span v-for="item in selected.projects" :key="item.project_id" class="rounded-md border border-line bg-slate-50 px-2 py-1 text-[8.5px] text-slate-600">
                    {{ item.project_name }} · {{ item.stage }} · {{ item.role_name }}
                  </span>
                </div>
              </div>
            </template>

            <div class="mx-4 mb-3 rounded-lg border border-amber-200 bg-amber-50 px-2.5 py-2 text-[9px] leading-relaxed text-amber-800">
              调整平台角色、项目角色或禁用账号后，该用户现有登录会话立即失效；降权 / 移除会同步吊销失去资格团队的令牌。
            </div>
          </div>

          <div class="flex items-center justify-between gap-2 border-t border-line-soft bg-[#fcfcfd] px-4 py-2.5">
            <span v-if="!createMode && hasUnsavedChanges" class="truncate text-[10px] font-medium text-amber-700">
              待保存：{{ unsavedSections.join('、') }}
            </span>
            <span v-else class="text-[10px] text-slate-400">
              {{ createMode ? '填写基础信息并选择初始平台角色' : '所有变更由下方统一保存' }}
            </span>
            <div class="flex shrink-0 items-center gap-1.5">
              <button class="btn btn-xs btn-ghost" @click="closeDrawer()">取消</button>
              <button v-if="createMode" class="btn btn-xs btn-primary" :disabled="saving" @click="saveCreate">创建用户</button>
              <button
                v-else-if="(canPlatform('role:assign') || canPlatform('domain:manage')) && canManageSelected"
                class="btn btn-xs btn-primary"
                :disabled="saving || !selected || !hasUnsavedChanges || hasPendingRoleError"
                @click="saveChanges"
              >
                {{ hasUnsavedChanges ? `保存更改（${unsavedSections.join('、')}）` : '保存更改' }}
              </button>
            </div>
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

