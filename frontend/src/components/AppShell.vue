<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { api } from '../api'
import { ApiError, notifyTokenRotated, setToken } from '../api/client'
import BaseModal from './BaseModal.vue'
import MyMcpTokensModal from './MyMcpTokensModal.vue'
import { useAuthStore } from '../stores/auth'
import { useBreadcrumbStore } from '../stores/breadcrumb'
import { useToastStore } from '../stores/toast'
import { useWorkspaceStore } from '../stores/workspace'
import type { BreadcrumbItem } from '../stores/breadcrumb'
import type { NotificationDeliveryItem } from '../types'
import { useNotificationStream } from '../composables/useNotificationStream'
import { APP_NAME, buildDocumentTitle } from '../utils/branding'
import { viewScopeKey as buildViewScopeKey } from '../utils/viewScope'
import { projectCrumbPath, projectNavPath } from '../utils/projectNav'
import { firstAdminAccessPath, firstProjectEntryPath } from '../utils/accessibleRoute'

const route = useRoute()
const router = useRouter()
const auth = useAuthStore()
const breadcrumbStore = useBreadcrumbStore()
const toast = useToastStore()
const workspace = useWorkspaceStore()

const projectMenuOpen = ref(false)
const currentAgentName = computed(() => {
  const project = workspace.currentProject
  if (!project) return APP_NAME
  const group = workspace.domains.find((item) => item.domain.id === project.domain_id)
  return group?.domain.name ?? project.name
})
const brandContext = computed(() =>
  workspace.currentProject
    ? `${currentAgentName.value} · ${workspace.currentProject.stage}`
    : '选择 Agent 与阶段',
)

const notifyOpen = ref(false)
const userMenuOpen = ref(false)
const notifications = ref<NotificationDeliveryItem[]>([])
// 审批目标已删除时在前端会话内记住已清理的通知，避免 SSE / 刷新后再次出现死链接
const DISMISSED_NOTIFICATIONS_KEY = 'agent_eval_dismissed_notifications'
function readDismissedNotificationIds(): Set<number> {
  try {
    const raw = window.sessionStorage.getItem(DISMISSED_NOTIFICATIONS_KEY)
    const parsed: unknown = raw ? JSON.parse(raw) : []
    if (!Array.isArray(parsed)) return new Set()
    return new Set(parsed.filter((id): id is number => Number.isInteger(id)))
  } catch {
    return new Set()
  }
}
const dismissedNotificationIds = readDismissedNotificationIds()
function dismissNotification(id: number): void {
  dismissedNotificationIds.add(id)
  try {
    window.sessionStorage.setItem(DISMISSED_NOTIFICATIONS_KEY, JSON.stringify([...dismissedNotificationIds]))
  } catch {
    // 隐私模式 / 存储满时忽略，仅本页内存生效。
  }
}
const unreadCount = ref(0)
const badgeCount = computed(() => (unreadCount.value > 9 ? '9+' : unreadCount.value))
const pendingApprovals = ref(0)

const pwdModalOpen = ref(false)
const pwdSaving = ref(false)
const pwdForm = reactive({
  oldPassword: '',
  newPassword: '',
  confirmPassword: '',
})

function openChangePassword(): void {
  pwdForm.oldPassword = ''
  pwdForm.newPassword = ''
  pwdForm.confirmPassword = ''
  pwdModalOpen.value = true
}

async function submitChangePassword(): Promise<void> {
  if (!pwdForm.oldPassword || !pwdForm.newPassword) {
    toast.error('请填写原密码与新密码')
    return
  }
  if (pwdForm.newPassword.length < 8) {
    toast.error('新密码长度至少为 8 位')
    return
  }
  if (pwdForm.newPassword === pwdForm.oldPassword) {
    toast.error('新密码不能与原密码相同')
    return
  }
  if (pwdForm.newPassword !== pwdForm.confirmPassword) {
    toast.error('两次输入的新密码不一致')
    return
  }
  pwdSaving.value = true
  try {
    const res = await api.changePassword(pwdForm.oldPassword, pwdForm.newPassword)
    setToken(res.access_token)
    auth.token = res.access_token
    auth.applyProfile(res.user)
    notifyTokenRotated()
    pwdModalOpen.value = false
    toast.success('密码修改成功')
  } catch (exc) {
    toast.error(exc instanceof ApiError ? exc.message : '修改密码失败，请稍后重试')
  } finally {
    pwdSaving.value = false
  }
}

function notifyTime(value: string): string {
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return value
  const minutes = Math.floor((Date.now() - date.getTime()) / 60000)
  if (minutes < 1) return '刚刚'
  if (minutes < 60) return `${minutes} 分钟前`
  if (minutes < 1440) return `${Math.floor(minutes / 60)} 小时前`
  return date.toLocaleDateString('zh-CN', { month: '2-digit', day: '2-digit' })
}

async function loadNotifications(): Promise<void> {
  // 全员可用：/notifications 不依赖项目上下文，统一返回本人收件箱与未读数。
  if (!auth.isAuthenticated) return
  try {
    const inbox = await api.notifications.inbox({ limit: 8 })
    notifications.value = inbox.items.filter((item) => !dismissedNotificationIds.has(item.id))
    unreadCount.value = inbox.unread_count
  } catch {
    notifications.value = []
  }
}

async function markNotificationRead(item: NotificationDeliveryItem): Promise<void> {
  try {
    const res = await api.notifications.markRead(item.id)
    unreadCount.value = res.unread_count
    item.read_at = item.read_at ?? new Date().toISOString()
  } catch {
    // 静默失败，保持列表可用
  }
}

async function markAllNotificationsRead(): Promise<void> {
  try {
    const res = await api.notifications.markAllRead()
    unreadCount.value = res.unread_count
    for (const item of notifications.value) item.read_at = item.read_at ?? new Date().toISOString()
  } catch {
    // 静默失败
  }
}

function safeDeepLink(value: unknown): string | null {
  if (typeof value !== 'string') return null
  const link = value.trim()
  // SEC-06：只允许站内相对路径，拒绝 //evil.com、javascript: 等协议注入。
  if (!link.startsWith('/') || link.startsWith('//') || link.includes('\\')) return null
  return link
}

function notificationLink(item: NotificationDeliveryItem): string {
  // ARCH-009 §8.1：优先使用后端 payload.deep_link，直达全局 /approvals?id={id}。
  const deepLink = safeDeepLink(item.payload?.deep_link)
  if (deepLink) return deepLink
  const prefix = item.project_code ? `/p/${item.project_code}` : ''
  if (item.event_type.startsWith('task.')) return `${prefix}/tasks/${item.resource_id ?? ''}`
  if (item.event_type.startsWith('approval.')) {
    const id = Number(item.resource_id)
    return Number.isFinite(id) && id > 0 ? `/approvals?id=${id}` : '/approvals'
  }
  if (item.event_type.includes('case_promotion') || item.event_type.includes('case_transfer')) {
    return '/approvals?category=CASE'
  }
  if (item.event_type.startsWith('telemetry.')) {
    const execId = Number(item.resource_id)
    if (Number.isFinite(execId) && execId > 0) {
      return `${prefix}/traces/${execId}?execution=${execId}`
    }
    return `${prefix}/settings?tab=telemetry`
  }
  return '/me'
}

/**
 * 审批通知可能指向已处理 / 已删除 / 当前无权查看的审批单。
 * 先探测一次目标是否存在，避免把用户带到 /approvals?id=xxx 后弹红色错误。
 */
async function openNotification(item: NotificationDeliveryItem): Promise<void> {
  const approvalId = Number(item.payload?.approval_id ?? item.resource_id)
  if (item.event_type.startsWith('approval.') && Number.isFinite(approvalId) && approvalId > 0) {
    try {
      await api.approvals.detail(approvalId)
    } catch (exc) {
      if (exc instanceof ApiError && (exc.status === 404 || exc.status === 403)) {
        dismissNotification(item.id)
        notifications.value = notifications.value.filter((row) => row.id !== item.id)
        try {
          const res = await api.notifications.markRead(item.id)
          unreadCount.value = res.unread_count
        } catch {
          // 清理失败不阻塞跳转，下次加载仍由后端通知列表兜底。
        }
        toast.info('该审批已处理或不存在，已从通知列表隐藏')
        return
      }
      // 网络抖动等非目标缺失错误：继续按原链接跳转，由审批页展示具体错误。
    }
  }
  notifyOpen.value = false
  await router.push(notificationLink(item))
}

useNotificationStream(
  (frame) => {
    if (frame.type === 'notification.created') {
      void loadNotifications()
      const eventType = String(frame.data?.event_type ?? '')
      if (
        eventType.startsWith('approval.') ||
        eventType.includes('case_promotion') ||
        eventType.includes('case_transfer')
      ) {
        void loadPendingApprovals()
      }
    } else if (frame.type === 'notification.read' || frame.type === 'notification.read_all') {
      void loadNotifications()
    }
  },
  {
    onUnread: (count) => {
      unreadCount.value = count
    },
  },
)

async function loadPendingApprovals(): Promise<void> {
  try {
    const summary = await api.approvals.summary()
    pendingApprovals.value = summary.incoming_total
  } catch {
    pendingApprovals.value = 0
  }
}

onMounted(() => {
  void loadNotifications()
  void loadPendingApprovals()
})

watch(
  () => workspace.currentProject?.id,
  () => {
    void loadNotifications()
    void loadPendingApprovals()
  },
)

watch(
  [
    () => route.fullPath,
    () => route.meta.title,
    () => workspace.currentProject?.id,
    () => workspace.domains,
  ],
  () => {
    projectMenuOpen.value = false
    notifyOpen.value = false
    userMenuOpen.value = false
    const title =
      typeof route.meta.title === 'string' ? route.meta.title : APP_NAME
    document.title = buildDocumentTitle(
      title,
      workspace.domains,
      workspace.currentProject,
    )
  },
  { immediate: true, deep: true },
)

type NavGroupKey = 'workbench' | 'config' | 'platform'

interface NavItem {
  name: string
  label: string
  path: string
  icon: string
  group: NavGroupKey
  permission?: string
  anyPermissions?: string[]
  adminOnly?: boolean
  multiProject?: boolean
  /** platform：平台级页面（仅看平台权限）；project：项目内页面（看当前项目有效权限） */
  scope?: 'platform' | 'project'
}

const NAV_GROUPS: Array<{ key: NavGroupKey; label: string }> = [
  { key: 'workbench', label: '工作台' },
  { key: 'config', label: '项目配置与运营' },
  { key: 'platform', label: '平台管理' },
]

const navItems: NavItem[] = [
  {
    name: 'dashboard',
    label: '测试大盘',
    path: '/',
    icon: 'M4 4h7v7H4zM13 4h7v7h-7zM4 13h7v7H4zM13 13h7v7h-7z',
    group: 'workbench',
    permission: 'dashboard:read',
    scope: 'project',
  },
  {
    name: 'tasks',
    label: '批量任务',
    path: '/tasks',
    icon: 'M4 6h8M4 12h8M4 18h8M15 9l6 3-6 3V9Z',
    group: 'workbench',
    permission: 'task:read',
    scope: 'project',
  },
  {
    name: 'cases',
    label: '用例资产',
    path: '/cases',
    icon: 'M9 5H7a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V7a2 2 0 0 0-2-2h-2M9 5a2 2 0 0 0 2 2h2a2 2 0 0 0 2-2M9 5a2 2 0 0 1 2-2h2a2 2 0 0 1 2 2m-6 9 2 2 4-4',
    group: 'workbench',
    permission: 'case:read',
    scope: 'project',
  },
  {
    name: 'prompts',
    label: 'Prompt 资产',
    path: '/prompts',
    icon: 'M4 4h16a1 1 0 0 1 1 1v14a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V5a1 1 0 0 1 1-1ZM7 9l3 3-3 3M12 15h5',
    group: 'workbench',
    permission: 'prompt:read',
    scope: 'project',
  },
  {
    name: 'settings',
    label: '环境与模型',
    path: '/settings',
    icon: 'M4 6h11a1 1 0 0 1 1 1v3a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1ZM4 13h11a1 1 0 0 1 1 1v3a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1v-3a1 1 0 0 1 1-1ZM7 8.5h.01M7 15.5h.01M10 8.5h4M10 15.5h4M20 2.8l.8 2.4 2.4.8-2.4.8-.8 2.4-.8-2.4-2.4-.8 2.4-.8.8-2.4Z',
    group: 'config',
    anyPermissions: [
      'environment:read',
      'model:read',
      'maintenance:read',
      'telemetry_provider:read',
    ],
    scope: 'project',
  },
  {
    name: 'project-settings',
    label: '项目设置',
    path: '/settings/project',
    icon: 'M4 8h16M15 5.5v5M4 16h16M9 13.5v5',
    group: 'config',
    permission: 'project:read',
    scope: 'project',
  },
  {
    name: 'ops',
    label: '运营后台',
    path: '/ops',
    icon: 'M4 19V9m5 10V5m5 14v-7m5 7V8M3 21h18',
    group: 'config',
    anyPermissions: [
      'stats:read',
      'case:read',
      'candidate:read',
      'grader:run',
      'caliber:read',
      'capability:read',
      'ops:workers:read',
      'ops:platform:read',
    ],
    scope: 'project',
  },
  {
    name: 'access',
    label: '用户与权限',
    path: '/admin/users',
    icon: 'M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2M9 7a4 4 0 1 0 0 8 4 4 0 0 0 0-8Zm13 14v-2a4 4 0 0 0-3-3.87M16 3.13a4 4 0 0 1 0 7.75',
    group: 'platform',
    anyPermissions: ['user:read', 'role:read', 'audit:read'],
    scope: 'platform',
  },
  {
    // ARCH-001 §6.3：多项目 / 主管在平台管理下可见「多项目总览」（SYSTEM_ADMIN 始终可见）
    name: 'domains',
    label: '多项目总览',
    path: '/domains',
    icon: 'M8 3h11a1 1 0 0 1 1 1v11M5 7h10a1 1 0 0 1 1 1v12a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V8a1 1 0 0 1 1-1Zm3 5h4m-4 4h6',
    group: 'platform',
    multiProject: true,
    scope: 'platform',
  },
]

const showMultiProjectOverview = computed(
  () => auth.isAdmin || workspace.multiProjectView,
)

/** 项目内导航显式拼接当前 Tab 的项目前缀，不再依赖 localStorage 记忆做裸路径重定向（防跨 Tab 串台）。 */
function navPath(item: NavItem): string {
  if (item.name === 'access') {
    return firstAdminAccessPath(auth) ?? item.path
  }
  return item.scope === 'project'
    ? projectNavPath(item.path, workspace.currentProject?.code)
    : item.path
}

const visibleNavItems = computed(() =>
  navItems.filter((item) => {
    if (item.adminOnly && !auth.isAdmin) return false
    if (item.multiProject && !auth.isAdmin && !workspace.multiProjectView) return false
    // 平台导航只看平台权限；项目导航只看当前项目的有效权限（系统管理员全量放行）
    const has = (code: string) =>
      item.scope === 'platform'
        ? auth.canPlatform(code)
        : auth.isAdmin || workspace.canInProject(code)
    if (item.anyPermissions) {
      const ok = item.anyPermissions.some(
        (code) =>
          has(code) ||
          ((code === 'ops:workers:read' || code === 'ops:platform:read') &&
            auth.canPlatform(code)) ||
          (code === 'maintenance:read' && auth.canPlatform(code)),
      )
      if (!ok) return false
    }
    if (item.permission && !has(item.permission)) return false
    return true
  }),
)

const visibleNavGroups = computed(() =>
  NAV_GROUPS.map((group) => ({
    ...group,
    items: visibleNavItems.value.filter((item) => item.group === group.key),
  })).filter((group) => group.items.length > 0),
)

const isGlobalPage = computed(() =>
  ['approvals-global', 'domains-home', 'personal-center', 'onboarding-home'].includes(
    String(route.name ?? ''),
  ),
)
const workbenchReturnPath = computed(() =>
  workspace.currentProject?.code
    ? firstProjectEntryPath(workspace.currentProject.code, auth, workspace)
    : '',
)

// R2 FINAL-37：跨项目访问同一路由时以「项目上下文 + 路由名」作为组件 key 强制重新挂载
const viewScopeKey = computed(() =>
  buildViewScopeKey({
    projectId: workspace.currentProject?.id,
    routeProjectCode: typeof route.params.projectCode === 'string' ? route.params.projectCode : '',
    routeName: route.name,
    routePath: route.path,
  }),
)

const roleLabel = computed(() => {
  if (auth.isAdmin) return '系统管理员'
  // ARCH-001 §10：动态展示后端返回的 role_name（含自定义项目角色与域派生来源）
  const projectName = workspace.currentRoleName
  if (projectName) return workspace.currentRoleSource === 'DOMAIN' ? `${projectName}（域继承）` : projectName
  const domainName = workspace.currentDomainRoleName
  if (domainName) return domainName
  const labels: Record<string, string> = {
    PLATFORM_AUDITOR: '平台审计员',
    PLATFORM_MEMBER: '平台成员',
  }
  const primary = auth.roles[0] ?? ''
  return labels[primary] ?? (primary || '成员')
})

// ARCH-001 §7：左下角「我的 MCP 令牌」弹窗
const tokensOpen = ref(false)

const activeName = computed(
  () => (route.meta.nav as string | undefined) ?? (route.name as string) ?? 'dashboard',
)
const pageTitle = computed(() =>
  typeof route.meta.title === 'string' ? route.meta.title : APP_NAME,
)
// 调试工作台是满屏工作区：不展示全局页脚，避免占用浮窗操作栏的空间。
const isWorkbench = computed(() => route.name === 'case-debug')

// 面包屑：优先使用页面按数据注册的完整路径，否则用路由 meta 的父级 + 当前页标题。
const breadcrumbs = computed<BreadcrumbItem[]>(() => {
  const parents = Array.isArray(route.meta.breadcrumb)
    ? (route.meta.breadcrumb as BreadcrumbItem[])
    : []
  const trail = breadcrumbStore.trail.length > 0 ? breadcrumbStore.trail : [...parents, { label: pageTitle.value }]
  // 所有项目内面包屑链接显式携带当前 Tab 的 /p/:projectCode 前缀（禁止裸路径经 localStorage 重定向跨 Tab 串项目）
  return trail.map((crumb) =>
    crumb.to ? { ...crumb, to: projectCrumbPath(crumb.to, workspace.currentProject?.code) } : crumb,
  )
})

function logout(): void {
  // 通知后端写入登出审计并吊销当前令牌（失败不阻塞前端清理）
  void api.logout().catch(() => undefined)
  auth.logout()
  void router.push({ name: 'login' })
}

const DETAIL_PARENT_PATH: Record<string, string> = {
  'task-detail': '/tasks',
  'case-detail': '/cases',
  'case-debug': '/cases',
  trace: '/dashboard',
}

function switchProject(code: string): void {
  projectMenuOpen.value = false
  const project = workspace.projects.find((item) => item.code === code)
  if (!project || project.code === workspace.currentProject?.code) return
  workspace.selectProjectByCode(code)
  const fallbackPath = firstProjectEntryPath(code, auth, workspace)
  if (!route.path.startsWith('/p/')) {
    window.location.assign(fallbackPath)
    return
  }
  const parent = DETAIL_PARENT_PATH[String(route.name ?? '')]
  const currentSuffix = parent ?? route.path.replace(/^\/p\/[^/]+/, '')
  const target =
    currentSuffix && currentSuffix !== '/' && currentSuffix !== '/dashboard'
      ? `/p/${code}${currentSuffix}`
      : fallbackPath
  window.location.assign(target)
}
</script>

<template>
  <div class="min-h-screen bg-canvas">
    <div class="flex" :class="isWorkbench ? 'h-screen overflow-hidden' : 'min-h-screen'">
      <div
        v-if="projectMenuOpen || notifyOpen || userMenuOpen"
        class="fixed inset-0 z-30"
        aria-hidden="true"
        @click="projectMenuOpen = false; notifyOpen = false; userMenuOpen = false"
      />
      <aside
        class="sticky top-0 z-40 h-screen w-[252px] shrink-0 py-4 pl-4 max-xl:w-[96px] max-xl:py-3 max-xl:pl-3 max-md:w-[80px] max-md:pl-2"
      >
        <div
          class="flex h-full flex-col gap-3 rounded-tile border border-line bg-white px-3 pb-3 pt-4 shadow-rail max-xl:items-center max-xl:px-2"
        >
          <div class="relative">
            <button
              type="button"
              class="flex w-full items-center gap-2.5 rounded-xl px-1.5 py-1 text-left transition hover:bg-canvas max-xl:justify-center max-xl:px-0"
              title="切换 Agent / 阶段"
              aria-haspopup="menu"
              :aria-expanded="projectMenuOpen"
              @click.stop="projectMenuOpen = !projectMenuOpen"
            >
              <div
                class="relative flex h-8 w-8 shrink-0 items-center justify-center rounded-[9px] bg-gradient-to-br from-indigo-500 to-indigo-600 text-[13px] font-bold text-white shadow-[0_6px_14px_-8px_rgba(79,70,229,0.9)]"
              >
                A
                <span
                  v-if="workspace.currentProject"
                  class="absolute -bottom-1 -right-1 rounded-full border border-white bg-white px-1 text-[7px] font-bold leading-[11px] text-slate-600 shadow-xs"
                >
                  {{ workspace.currentProject.stage === 'QA' ? 'Q' : 'D' }}
                </span>
              </div>
              <div class="min-w-0 flex-1 max-xl:hidden">
                <p class="truncate text-[13px] font-semibold leading-tight tracking-[-0.02em] text-ink">
                  {{ APP_NAME }}
                </p>
                <p class="truncate text-[9px] font-medium uppercase tracking-[0.12em] text-slate-600">
                  {{ brandContext }}
                </p>
              </div>
              <svg
                class="h-3.5 w-3.5 shrink-0 text-slate-400 transition max-xl:hidden"
                :class="projectMenuOpen ? 'rotate-180' : ''"
                viewBox="0 0 24 24"
                fill="none"
                stroke="currentColor"
                stroke-width="2"
                aria-hidden="true"
              >
                <path stroke-linecap="round" stroke-linejoin="round" d="m6 9 6 6 6-6" />
              </svg>
            </button>

            <div
              v-if="projectMenuOpen"
              class="absolute left-0 top-full z-50 mt-2 w-[280px] overflow-hidden rounded-2xl border border-line bg-white p-1.5 shadow-2xl max-xl:left-0"
              role="menu"
              @click.stop
            >
              <div class="flex items-center justify-between border-b border-line-soft px-2.5 py-2">
                <div>
                  <p class="text-[11.5px] font-semibold text-ink">切换 Agent / 阶段</p>
                  <p class="mt-0.5 text-[9px] text-slate-500">{{ brandContext }}</p>
                </div>
                <button
                  type="button"
                  class="rounded-md px-1.5 py-0.5 text-[11px] text-slate-400 transition hover:bg-canvas hover:text-ink"
                  aria-label="关闭切换菜单"
                  @click="projectMenuOpen = false"
                >
                  ×
                </button>
              </div>
              <div class="max-h-[380px] overflow-y-auto py-1">
                <div
                  v-for="group in workspace.domains"
                  :key="group.domain.id"
                  class="mb-1 last:mb-0"
                >
                  <div class="flex items-center gap-1.5 px-2.5 pb-1 pt-2">
                    <span class="text-[10px] font-semibold text-slate-700">
                      {{ group.domain.name }}
                    </span>
                    <span class="font-mono text-[9px] text-slate-400">{{ group.domain.code }}</span>
                  </div>
                  <button
                    v-for="project in group.projects"
                    :key="project.id"
                    type="button"
                    class="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left transition"
                    :class="
                      project.id === workspace.currentProject?.id
                        ? 'bg-brand-soft text-brand'
                        : 'text-slate-600 hover:bg-canvas hover:text-ink'
                    "
                    @click="switchProject(project.code)"
                  >
                    <span
                      class="w-8 shrink-0 rounded-full px-1.5 py-0.5 text-center text-[9px] font-semibold"
                      :class="
                        project.stage === 'QA'
                          ? 'bg-violet-50 text-violet-700'
                          : 'bg-sky-50 text-sky-700'
                      "
                    >
                      {{ project.stage }}
                    </span>
                    <span class="min-w-0 flex-1 truncate text-[11.5px]">{{ project.name }}</span>
                    <svg
                      v-if="project.id === workspace.currentProject?.id"
                      class="h-3.5 w-3.5 shrink-0"
                      viewBox="0 0 24 24"
                      fill="none"
                      stroke="currentColor"
                      stroke-width="2.4"
                      aria-hidden="true"
                    >
                      <path stroke-linecap="round" stroke-linejoin="round" d="m5 12 4 4L19 6" />
                    </svg>
                  </button>
                </div>
                <!-- ARCH-001 §6.2 / §6.3：项目切换器底部多项目总览与入驻入口 -->
                <div class="mt-1 space-y-1 border-t border-line-soft pt-1.5">
                  <RouterLink
                    v-if="showMultiProjectOverview"
                    to="/domains"
                    class="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-[11px] font-medium text-brand transition hover:bg-brand-soft"
                    @click="projectMenuOpen = false"
                  >
                    <svg class="h-3.5 w-3.5 shrink-0" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true">
                      <path stroke-linecap="round" stroke-linejoin="round" d="M8 3h11a1 1 0 0 1 1 1v11M5 7h10a1 1 0 0 1 1 1v12a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V8a1 1 0 0 1 1-1ZM8 12h4M8 16h6" />
                    </svg>
                    <span class="flex-1 truncate">多项目总览</span>
                  </RouterLink>
                  <RouterLink
                    to="/onboarding"
                    class="flex w-full items-center gap-2 rounded-lg border border-dashed border-line px-2.5 py-1.5 text-[11px] font-medium text-slate-500 transition hover:border-brand-edge hover:text-brand"
                    @click="projectMenuOpen = false"
                  >
                    <span class="text-[13px] leading-none">+</span>
                    <span class="flex-1 truncate">加入 / 晋升 / 注册新项目</span>
                  </RouterLink>
                </div>
              </div>
            </div>
          </div>

          <nav class="flex w-full flex-1 flex-col gap-3 overflow-y-auto max-xl:items-center">
            <div
              v-for="(group, groupIdx) in visibleNavGroups"
              :key="group.key"
              class="flex w-full flex-col gap-1 max-xl:items-center"
              :class="groupIdx > 0 ? 'border-t border-line-soft pt-2.5' : ''"
            >
              <p class="px-2.5 pb-0.5 pt-1 text-[10px] font-semibold tracking-[0.06em] text-slate-400 max-xl:hidden">
                {{ group.label }}
              </p>
              <RouterLink
                v-for="item in group.items"
                :key="item.name"
                :to="navPath(item)"
                class="flex h-9 w-full items-center gap-2.5 rounded-[11px] px-2.5 text-[12px] font-medium transition duration-150 max-xl:h-11 max-xl:w-11 max-xl:justify-center max-xl:px-0"
                :class="
                  activeName === item.name
                    ? 'bg-brand-soft text-brand'
                    : 'text-slate-500 hover:bg-canvas hover:text-ink'
                "
                :title="item.label"
                :aria-label="item.label"
                :aria-current="activeName === item.name ? 'page' : undefined"
              >
                <svg
                  class="h-4 w-4 shrink-0"
                  viewBox="0 0 24 24"
                  fill="none"
                  stroke="currentColor"
                  stroke-width="1.8"
                  aria-hidden="true"
                >
                  <path stroke-linecap="round" stroke-linejoin="round" :d="item.icon" />
                </svg>
                <span class="truncate max-xl:hidden">{{ item.label }}</span>
              </RouterLink>
            </div>
          </nav>

          <div
            class="relative flex w-full items-center gap-1.5 border-t border-line-soft pt-3 max-xl:flex-col max-xl:gap-2"
          >
            <button
              type="button"
              class="flex min-w-0 flex-1 items-center gap-2 rounded-xl px-1.5 py-1 text-left transition hover:bg-canvas max-xl:flex-none max-xl:justify-center max-xl:px-1"
              :title="`${auth.displayName} · 账号菜单`"
              aria-haspopup="menu"
              :aria-expanded="userMenuOpen"
              @click.stop="userMenuOpen = !userMenuOpen; notifyOpen = false; projectMenuOpen = false"
            >
              <div
                class="flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-slate-100 text-xs font-semibold text-slate-700"
              >
                {{ (auth.displayName || 'A').slice(0, 1).toUpperCase() }}
              </div>
              <div class="min-w-0 flex-1 max-xl:hidden">
                <p class="truncate text-xs font-medium leading-tight text-ink">
                  {{ auth.displayName }}
                </p>
                <p class="truncate text-[11px] leading-tight text-slate-500">{{ roleLabel }}</p>
              </div>
            </button>

            <div class="flex shrink-0 items-center gap-0.5 max-xl:flex-col max-xl:gap-1.5">
              <div class="relative">
                <button
                  type="button"
                  class="relative flex h-8 w-8 shrink-0 items-center justify-center rounded-lg text-slate-500 transition hover:bg-canvas hover:text-ink"
                  title="通知中心"
                  aria-label="通知"
                  :aria-expanded="notifyOpen"
                  @click.stop="notifyOpen = !notifyOpen; userMenuOpen = false; projectMenuOpen = false"
                >
                  <svg class="h-4 w-4" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8">
                    <path stroke-linecap="round" stroke-linejoin="round" d="M18 8a6 6 0 1 0-12 0c0 7-3 7-3 9h18c0-2-3-2-3-9M10 21h4" />
                  </svg>
                  <span
                    v-if="badgeCount"
                    class="pointer-events-none absolute -right-0.5 -top-0.5 grid h-4 min-w-4 place-items-center rounded-full border-2 border-white bg-rose-500 px-1 text-[9.5px] font-bold leading-none text-white"
                  >
                    {{ badgeCount }}
                  </span>
                </button>

                <div
                  v-if="notifyOpen"
                  class="absolute bottom-0 left-full z-50 ml-3 w-80 rounded-2xl border border-line bg-white p-3.5 shadow-2xl max-md:fixed max-md:bottom-16 max-md:left-4 max-md:ml-0 max-md:w-[min(320px,calc(100vw-2rem))]"
                  @click.stop
                >
                  <div class="flex items-center justify-between gap-2 border-b border-line-soft pb-2.5">
                    <div>
                      <p class="text-xs font-semibold text-ink">站内通知</p>
                      <p class="mt-0.5 text-[11px] text-slate-500">任务、评审与平台动态</p>
                    </div>
                    <span class="rounded-full border border-brand-edge bg-brand-soft px-2 py-0.5 text-[11px] font-semibold text-brand">
                      {{ unreadCount }} 未读
                    </span>
                  </div>
                  <div v-if="notifications.length" class="mt-1 max-h-80 overflow-y-auto">
                    <div
                      v-for="item in notifications.slice(0, 5)"
                      :key="item.id"
                      class="flex gap-2.5 border-t border-line-soft px-1 py-2.5 first:border-t-0"
                    >
                      <span
                        class="grid h-6 w-6 shrink-0 place-items-center rounded-lg"
                        :class="{
                          'bg-emerald-50 text-emerald-600': item.level === 'success',
                          'bg-amber-50 text-amber-600': item.level === 'warning',
                          'bg-rose-50 text-rose-600': item.level === 'error',
                          'bg-indigo-50 text-indigo-600': item.level === 'info',
                        }"
                      >
                        <svg v-if="item.level === 'success'" class="h-3.5 w-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2">
                          <path stroke-linecap="round" d="m5 12 4 4L19 6" />
                        </svg>
                        <svg v-else-if="item.level === 'info'" class="h-3.5 w-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2">
                          <circle cx="12" cy="12" r="9" />
                          <path stroke-linecap="round" d="M12 11v5M12 8h.01" />
                        </svg>
                        <svg v-else class="h-3.5 w-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2">
                          <path stroke-linecap="round" d="M12 9v4m0 4h.01" />
                          <circle cx="12" cy="12" r="9" />
                        </svg>
                      </span>
                      <div class="min-w-0 flex-1">
                        <div class="flex items-center gap-1.5">
                          <span v-if="!item.read_at" class="h-1.5 w-1.5 shrink-0 rounded-full bg-rose-500"></span>
                          <p class="truncate text-xs font-semibold text-ink-soft">{{ item.title }}</p>
                          <span v-if="item.project_code" class="shrink-0 rounded bg-slate-100 px-1.5 py-0.5 text-[10.5px] text-slate-500">{{ item.project_code }}</span>
                        </div>
                        <p class="mt-0.5 line-clamp-2 text-[11px] leading-relaxed text-slate-600">{{ item.message }}</p>
                        <div class="mt-1 flex items-center justify-between gap-2 text-[11px]">
                          <p class="text-slate-400">{{ notifyTime(item.created_at) }}</p>
                          <div class="flex items-center gap-2">
                            <button v-if="!item.read_at" type="button" class="text-brand hover:underline" @click.stop="markNotificationRead(item)">标为已读</button>
                            <button type="button" class="text-slate-600 hover:text-ink" @click.stop="openNotification(item)">查看</button>
                          </div>
                        </div>
                      </div>
                    </div>
                  </div>
                  <p v-else class="py-6 text-center text-xs text-slate-400">暂无通知</p>
                  <div class="mt-1 flex items-center justify-between gap-2 border-t border-line-soft pt-2.5 text-xs">
                    <button type="button" class="font-medium text-slate-500 hover:text-ink" @click="markAllNotificationsRead">全部已读</button>
                    <RouterLink to="/me" class="font-medium text-brand hover:underline" @click="notifyOpen = false">
                      前往个人中心
                    </RouterLink>
                  </div>
                </div>
              </div>
            </div>

            <!-- 账号操作弹出菜单：收纳个人中心与设置 / MCP 令牌 / 修改密码 / 退出登录 -->
            <div
              v-if="userMenuOpen"
              role="menu"
              class="absolute bottom-full left-0 z-50 mb-2 w-56 rounded-2xl border border-line bg-white p-1.5 shadow-2xl max-xl:bottom-0 max-xl:left-full max-xl:mb-0 max-xl:ml-3"
              @click.stop
            >
              <div class="border-b border-line-soft px-2.5 py-2">
                <p class="truncate text-xs font-semibold text-ink">{{ auth.displayName }}</p>
                <p class="truncate text-[11px] text-slate-500">@{{ auth.username }} · {{ roleLabel }}</p>
              </div>
              <div class="py-1">
                <RouterLink
                  to="/me"
                  role="menuitem"
                  class="flex items-center gap-2 rounded-xl px-2.5 py-2 text-xs font-medium text-ink-soft transition hover:bg-canvas hover:text-ink"
                  @click="userMenuOpen = false"
                >
                  <svg class="h-4 w-4 text-slate-400" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8">
                    <circle cx="12" cy="8" r="3.2" />
                    <path stroke-linecap="round" d="M5 20c0-3.2 3.1-5.2 7-5.2s7 2 7 5.2" />
                  </svg>
                  个人中心与设置
                </RouterLink>
                <button
                  type="button"
                  role="menuitem"
                  class="flex w-full items-center gap-2 rounded-xl px-2.5 py-2 text-left text-xs font-medium text-ink-soft transition hover:bg-canvas hover:text-ink"
                  @click="userMenuOpen = false; tokensOpen = true"
                >
                  <svg class="h-4 w-4 text-slate-400" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8">
                    <path stroke-linecap="round" stroke-linejoin="round" d="M15 7a2 2 0 0 1 2 2m4 0a6 6 0 0 1-7.7 5.7L9 19H7v2H4v-3l4.3-4.3A6 6 0 1 1 21 9Z" />
                  </svg>
                  我的 MCP 令牌
                </button>
                <button
                  type="button"
                  role="menuitem"
                  class="flex w-full items-center gap-2 rounded-xl px-2.5 py-2 text-left text-xs font-medium text-ink-soft transition hover:bg-canvas hover:text-ink"
                  @click="userMenuOpen = false; openChangePassword()"
                >
                  <svg class="h-4 w-4 text-slate-400" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8">
                    <rect x="5" y="11" width="14" height="10" rx="2" />
                    <path stroke-linecap="round" d="M8 11V7a4 4 0 1 1 8 0v4" />
                  </svg>
                  修改密码
                </button>
              </div>
              <div class="border-t border-line-soft pt-1">
                <button
                  type="button"
                  role="menuitem"
                  class="flex w-full items-center gap-2 rounded-xl px-2.5 py-2 text-left text-xs font-medium text-rose-600 transition hover:bg-rose-50"
                  @click="userMenuOpen = false; logout()"
                >
                  <svg class="h-4 w-4" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8">
                    <path stroke-linecap="round" stroke-linejoin="round" d="M15 12H4m0 0 3-3m-3 3 3 3M10 4h7a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2h-7" />
                  </svg>
                  退出登录
                </button>
              </div>
            </div>
          </div>
        </div>
      </aside>

      <div class="flex min-w-0 flex-1 flex-col" :class="isWorkbench ? 'min-h-0' : ''">
        <header
          class="sticky top-0 z-30 flex h-16 items-center justify-between gap-4 bg-canvas/85 px-6 backdrop-blur max-md:px-4"
        >
          <div class="flex min-w-0 items-center gap-2 text-[11px] text-slate-600">
            <RouterLink
              v-if="isGlobalPage && workbenchReturnPath"
              :to="workbenchReturnPath"
              class="inline-flex shrink-0 items-center gap-1 rounded-full border border-line-soft bg-white px-2.5 py-1 text-[10.5px] font-medium text-ink-soft shadow-[0_1px_2px_rgba(15,23,42,0.03)] transition hover:border-brand-edge hover:text-brand"
              title="返回当前项目工作台"
            >
              ← 返回 {{ currentAgentName }} · {{ workspace.currentProject?.stage }}
            </RouterLink>
            <template v-else>
              <span
                v-if="workspace.currentProject"
                class="hidden shrink-0 items-center gap-1.5 rounded-full border border-line-soft bg-white px-2.5 py-1 text-[10.5px] font-medium text-ink-soft shadow-[0_1px_2px_rgba(15,23,42,0.03)] sm:inline-flex"
                title="当前 Agent 与阶段"
              >
                <span class="h-1.5 w-1.5 rounded-full bg-indigo-500" aria-hidden="true" />
                {{ currentAgentName }}
              </span>
              <span
                v-if="workspace.currentProject"
                class="rounded-full border px-2 py-0.5 text-[10px] font-semibold"
                :class="
                  workspace.currentProject.stage === 'QA'
                    ? 'border-violet-200 bg-violet-50 text-violet-700'
                    : 'border-sky-200 bg-sky-50 text-sky-700'
                "
              >
                {{ workspace.currentProject.stage }}
              </span>
            </template>
            <template v-for="(crumb, index) in breadcrumbs" :key="`${index}-${crumb.label}`">
              <span class="hidden shrink-0 text-slate-300 sm:inline" aria-hidden="true">/</span>
              <RouterLink
                v-if="crumb.to && index < breadcrumbs.length - 1"
                :to="crumb.to"
                class="truncate transition hover:text-ink"
              >
                {{ crumb.label }}
              </RouterLink>
              <span
                v-else
                class="truncate font-medium text-ink-soft"
                :aria-current="index === breadcrumbs.length - 1 ? 'page' : undefined"
              >
                {{ crumb.label }}
              </span>
            </template>
          </div>
          <div class="flex shrink-0 items-center gap-2">
            <RouterLink
              to="/approvals"
              class="inline-flex items-center gap-1.5 rounded-full border px-3 py-1 text-xs font-medium transition"
              :class="
                route.name === 'approvals-global'
                  ? 'border-brand-edge bg-brand-soft text-brand'
                  : 'border-line bg-white text-ink-soft shadow-[0_1px_2px_rgba(15,23,42,0.03)] hover:border-brand-edge hover:text-brand'
              "
              title="查看并处理待我审批的事项"
            >
              <svg class="h-3.5 w-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
                <path stroke-linecap="round" stroke-linejoin="round" d="M9 12l2 2 4-4m5 2a8 8 0 1 1-16 0 8 8 0 0 1 16 0Z" />
              </svg>
              <span>待办审批</span>
              <span
                v-if="pendingApprovals"
                class="rounded-full bg-rose-500 px-1.5 py-0.5 text-[10px] font-bold leading-none text-white"
              >
                {{ pendingApprovals > 99 ? '99+' : pendingApprovals }}
              </span>
            </RouterLink>
            <button class="btn-ghost btn-xs lg:hidden" @click="logout">退出</button>
          </div>
        </header>

        <div
          v-if="auth.mustChangePassword"
          class="mx-6 mb-3 flex flex-wrap items-center justify-between gap-2 rounded-xl border border-amber-200 bg-amber-50 px-4 py-2 text-xs text-amber-900 max-md:mx-4"
        >
          <span>当前账号正在使用初始或重置临时密码，请尽快完成首次修改密码以保障账号安全。</span>
          <button class="btn-primary btn-xs" @click="openChangePassword">立即修改密码</button>
        </div>

        <main
          class="mx-auto w-full max-w-[1460px] flex-1 px-6 max-md:px-4"
          :class="isWorkbench ? 'min-h-0 overflow-hidden pb-0' : 'pb-8'"
        >
          <!-- 调试工作台缓存：从执行详情返回时保留草稿、试运行结果与展开状态。 -->
          <RouterView v-slot="{ Component }">
            <KeepAlive include="CaseDebugWorkbench">
              <component :is="Component" :key="viewScopeKey" />
            </KeepAlive>
          </RouterView>
        </main>

        <footer
          v-if="!isWorkbench"
          class="px-6 pb-6 text-center text-[11px] text-slate-500 max-md:px-4"
        >
          {{ APP_NAME }}
        </footer>
      </div>
    </div>

    <BaseModal v-model="pwdModalOpen" title="修改密码" width="sm">
      <form class="space-y-3" @submit.prevent="submitChangePassword">
        <div>
          <label class="label">原密码</label>
          <input
            v-model="pwdForm.oldPassword"
            type="password"
            class="input"
            autocomplete="current-password"
            placeholder="请输入当前密码"
          />
        </div>
        <div>
          <label class="label">新密码</label>
          <input
            v-model="pwdForm.newPassword"
            type="password"
            class="input"
            autocomplete="new-password"
            placeholder="至少 8 位，且不能与原密码相同"
          />
        </div>
        <div>
          <label class="label">确认新密码</label>
          <input
            v-model="pwdForm.confirmPassword"
            type="password"
            class="input"
            autocomplete="new-password"
            placeholder="再次输入新密码"
          />
        </div>
        <div class="flex justify-end gap-2 pt-2">
          <button type="button" class="btn-ghost" @click="pwdModalOpen = false">取消</button>
          <button type="submit" class="btn-primary" :disabled="pwdSaving">
            {{ pwdSaving ? '提交中…' : '保存新密码' }}
          </button>
        </div>
      </form>
    </BaseModal>
  </div>
<MyMcpTokensModal :open="tokensOpen" @close="tokensOpen = false" />
  </template>
