import { createRouter, createWebHistory } from 'vue-router'
import type { RouteRecordRaw } from 'vue-router'
import { getToken } from './api/client'
import { useAuthStore } from './stores/auth'
import { useWorkspaceStore } from './stores/workspace'
import { APP_NAME, buildDocumentTitle } from './utils/branding'
import {
  firstAccessiblePath as resolveFirstAccessiblePath,
  firstProjectEntryPath,
} from './utils/accessibleRoute'
import { readLastWorkspace } from './utils/lastWorkspace'

const projectRoutes: RouteRecordRaw[] = [
  {
    path: '',
    redirect: { name: 'dashboard' },
  },
  {
    path: 'dashboard',
    name: 'dashboard',
    component: () => import('./views/DashboardView.vue'),
    meta: { title: '测试大盘', permission: 'dashboard:read' },
  },
  {
    path: 'tasks',
    name: 'tasks',
    component: () => import('./views/TasksView.vue'),
    meta: { title: '批量任务', permission: 'task:read' },
  },
  {
    path: 'tasks/:id',
    name: 'task-detail',
    component: () => import('./views/TaskDetailView.vue'),
    meta: {
      title: '任务详情',
      nav: 'tasks',
      permission: 'task:read',
      breadcrumb: [{ label: '批量任务', to: '/tasks' }],
    },
  },
  {
    path: 'cases',
    name: 'cases',
    component: () => import('./views/CasesView.vue'),
    meta: { title: '用例资产', permission: 'case:read' },
  },
  {
    path: 'cases/:id',
    name: 'case-detail',
    component: () => import('./views/CaseDetailView.vue'),
    meta: {
      title: '用例详情',
      nav: 'cases',
      permission: 'case:read',
      breadcrumb: [{ label: '用例资产', to: '/cases' }],
    },
  },
  {
    path: 'cases/:id/debug',
    name: 'case-debug',
    component: () => import('./views/CaseDebugWorkbench.vue'),
    meta: {
      title: '调试工作台',
      nav: 'cases',
      permission: 'case:read',
      breadcrumb: [
        { label: '用例资产', to: '/cases' },
        { label: '用例详情' },
      ],
    },
  },
  {
    path: 'approvals',
    name: 'approvals',
    redirect: (to) => ({ path: '/approvals', query: to.query }),
    meta: { title: '待办审批' },
  },
  {
    path: 'promotions',
    name: 'promotions',
    redirect: (to) => ({ path: '/approvals', query: { ...to.query, category: 'CASE' } }),
    meta: { title: '用例流转审批' },
  },
  {
    path: 'prompts',
    name: 'prompts',
    component: () => import('./views/PromptsView.vue'),
    meta: { title: 'Prompt 资产', permission: 'prompt:read' },
  },
  {
    path: 'traces/:id',
    name: 'trace',
    component: () => import('./views/TraceView.vue'),
    meta: { title: '单笔执行结果', permission: 'execution:read' },
  },
  {
    path: 'settings',
    name: 'settings',
    component: () => import('./views/SettingsView.vue'),
    meta: {
      title: '环境与模型',
      anyPermissions: [
        'environment:read',
        'model:read',
        'maintenance:read',
      ],
    },
  },
  {
    path: 'settings/project',
    name: 'project-settings',
    component: () => import('./views/ProjectSettingsView.vue'),
    meta: { title: '团队设置', nav: 'project-settings', permission: 'project:read' },
  },
  {
    path: 'ops',
    name: 'ops',
    component: () => import('./views/OpsView.vue'),
    meta: {
      title: '运营后台',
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
    },
  },
]

const routes: RouteRecordRaw[] = [
  {
    path: '/login',
    name: 'login',
    component: () => import('./views/LoginView.vue'),
    meta: { title: '登录', public: true },
  },
  {
    // ARCH-001 §10：登录 / 注册双 Tab 共用同一视图
    path: '/register',
    name: 'register',
    component: () => import('./views/LoginView.vue'),
    meta: { title: '自助注册', public: true, authTab: 'register' },
  },
  {
    path: '/',
    name: 'root',
    component: { template: '<div />' },
    meta: { title: APP_NAME },
  },
  {
    // ARCH-001 §6.2：零项目用户的项目与领域中心（独立轻量壳，不依赖项目上下文）
    path: '/onboarding',
    name: 'onboarding',
    component: () => import('./components/GovernanceShell.vue'),
    children: [
      {
        path: '',
        name: 'onboarding-home',
        component: () => import('./views/OnboardingView.vue'),
        meta: { title: '团队与项目中心' },
      },
    ],
  },
  {
    // ARCH-001 §6.3：项目与团队总览（兼容 /admin/domains）
    path: '/domains',
    name: 'domains-overview',
    component: () => import('./components/GovernanceShell.vue'),
    children: [
      {
        path: '',
        name: 'domains-home',
        component: () => import('./views/admin/DomainsView.vue'),
        meta: { title: '项目总览', nav: 'domains' },
      },
    ],
  },
  {
    // ARCH-009 §8.1：全局顶级审批中心，所有活跃登录用户（含零项目用户）可访问。
    path: '/approvals',
    name: 'global-approvals',
    component: () => import('./components/GovernanceShell.vue'),
    children: [
      {
        path: '',
        name: 'approvals-global',
        component: () => import('./views/ApprovalsView.vue'),
        meta: { title: '审批中心', nav: 'approvals' },
      },
    ],
  },
  {
    path: '/p/:projectCode',
    component: () => import('./components/AppShell.vue'),
    children: projectRoutes,
  },
  {
    path: '/admin',
    component: () => import('./components/AppShell.vue'),
    children: [
      {
        path: '',
        redirect: '/admin/domains',
      },
      {
        // ARCH-001 §10：/admin/domains 兼容跳转到多项目总览 /domains
        path: 'domains',
        name: 'admin-domains',
        redirect: '/domains',
        meta: { title: '多项目总览', nav: 'domains', requiresAdmin: false },
      },
      {
        path: 'users',
        name: 'access-users',
        component: () => import('./access/UsersView.vue'),
        meta: {
          title: '用户管理',
          nav: 'access',
          permission: 'user:read',
          accessTab: 'users',
          breadcrumb: [{ label: '用户与权限' }],
          breadcrumbFixed: true,
        },
      },
      {
        path: 'roles',
        name: 'access-roles',
        component: () => import('./access/RolesView.vue'),
        meta: {
          title: '角色权限',
          nav: 'access',
          permission: 'role:read',
          accessTab: 'roles',
          breadcrumb: [{ label: '用户与权限' }],
          breadcrumbFixed: true,
        },
      },
      {
        path: 'audit',
        name: 'access-audit',
        component: () => import('./access/AuditView.vue'),
        meta: {
          title: '审计日志',
          nav: 'access',
          permission: 'audit:read',
          accessTab: 'audit',
          breadcrumb: [{ label: '用户与权限' }],
          breadcrumbFixed: true,
        },
      },
      {
        path: 'ops',
        name: 'admin-ops',
        component: () => import('./views/OpsView.vue'),
        meta: {
          title: '平台运维',
          nav: 'admin-ops',
          anyPermissions: ['ops:workers:read', 'ops:platform:read', 'grader:run'],
        },
      },
    ],
  },
  {
    path: '/me',
    component: () => import('./components/GovernanceShell.vue'),
    children: [
      {
        path: '',
        name: 'personal-center',
        component: () => import('./views/PersonalCenterView.vue'),
        meta: { title: '个人中心' },
      },
    ],
  },
  {
    path: '/403',
    name: 'forbidden',
    component: () => import('./views/ForbiddenView.vue'),
    meta: { title: '无访问权限' },
  },
  {
    // D6-04：后端（MCP / Excel / 用例历史导出）生成的执行深链统一为 `/trace?execution=<id>`，
    // 此处做兼容重定向到项目内 Trace 路由，避免落到兜底后回到首页。
    path: '/trace',
    name: 'trace-compat',
    redirect: (to) => {
      const code = readLastWorkspace()?.code
      if (!code) return '/'
      const execution = typeof to.query.execution === 'string' ? to.query.execution : ''
      if (!/^\d+$/.test(execution)) return `/p/${code}/dashboard`
      return `/p/${code}/traces/${execution}`
    },
  },
  {
    path: '/:pathMatch(.*)*',
    redirect: (to) => {
      // 按当前登录账号读取「上次项目」，旧全局键由 lastWorkspace 兼容迁移。
      const code = readLastWorkspace()?.code
      if (!code) return '/'
      if (to.path.startsWith('/p/') || to.path.startsWith('/admin')) return '/'
      return `/p/${code}${to.path === '/' ? '/dashboard' : to.path}`
    },
  },
]

export const router = createRouter({
  history: createWebHistory(),
  routes,
  scrollBehavior: (to, from, savedPosition) => {
    if (savedPosition) return savedPosition
    if (to.path === from.path) return {}
    return { top: 0 }
  },
})

export function firstAccessiblePath(
  auth: ReturnType<typeof useAuthStore>,
  workspace?: Pick<ReturnType<typeof useWorkspaceStore>, 'can' | 'projects'> | null,
): string {
  // R2 FINAL-05：纯函数实现见 utils/accessibleRoute.ts（同时参考平台级与项目级权限）
  // AUDIT-032：workspace.projects 决定平台运维权者落到项目内 /ops 还是平台级 /admin/ops
  return resolveFirstAccessiblePath(auth, workspace)
}

router.beforeEach(async (to) => {
  if (to.meta.public) return true
  if (!getToken()) {
    return { name: 'login', query: { redirect: to.fullPath } }
  }

  const auth = useAuthStore()
  if (!auth.loaded) {
    try {
      await auth.fetchProfile()
    } catch {
      return { name: 'login', query: { redirect: to.fullPath } }
    }
  }

  const workspace = useWorkspaceStore()
  if (!workspace.loaded) {
    try {
      await workspace.loadWorkspaces()
    } catch {
      // 加载失败不再无条件重定向 /403（会与 onboarding 互相跳转形成死循环）：
      // 标记错误态并允许停留在 /403 或 /onboarding，其余页面统一落到 /403。
      if (to.name === 'forbidden' || to.name === 'onboarding-home' || to.name === 'onboarding') return true
      return { name: 'forbidden' }
    }
  }

  const projectCode = typeof to.params.projectCode === 'string' ? to.params.projectCode : ''
  if (projectCode) {
    if (!workspace.selectProjectByCode(projectCode)) {
      return { name: 'forbidden' }
    }
  } else if (to.matched.some((record) => record.path.startsWith('/p/'))) {
    const code = workspace.currentProject?.code
    if (!code) return { name: 'forbidden' }
    return { path: `/p/${code}${to.path}`, query: to.query, hash: to.hash, replace: true }
  }

  if (to.name === 'root') {
    const code = workspace.currentProject?.code
    // ARCH-001 §6.2：零项目用户自动引导至 /onboarding，不再落入 /403 死循环
    // R1-A41：指向真实子路由 onboarding-home，避免命名父路由渲染空白壳
    return code
      ? { path: firstProjectEntryPath(code, auth, workspace), replace: true }
      : { name: 'onboarding-home', replace: true }
  }

  if (to.name === 'forbidden' && workspace.projects.length === 0 && !auth.isAdmin) {
    // 无任何可进入项目的用户：直接引导至入驻中心
    return { name: 'onboarding-home', replace: true }
  }

  if (to.meta.requiresAdmin && !auth.isAdmin) {
    return { name: 'forbidden' }
  }

  const PLATFORM_HYBRID_PERMS = new Set([
    'maintenance:read',
    'ops:workers:read',
    'ops:platform:read',
    // 与 accessibleRoute.ts 的 PLATFORM_OPS_PERMISSIONS 对齐：仅持 grader:run 的平台用户
    // 带项目成员身份落地 /p/:code/ops 时不应被项目路由守卫 403。
    'grader:run',
  ])
  // 平台级页面仅校验平台权限（受限 PAT 不展示平台管理入口，见 auth.canPlatform）
  const isPlatformRoute =
    to.path.startsWith('/admin') ||
    to.path === '/domains' ||
    to.path.startsWith('/domains/')
  if (isPlatformRoute && auth.isRestrictedToken) {
    return { name: 'forbidden' }
  }
  const hasPermission = isPlatformRoute
    ? (code: string) => auth.canPlatform(code)
    : (code: string) =>
        auth.isAdmin ||
        workspace.can(code) ||
        (PLATFORM_HYBRID_PERMS.has(code) && auth.canPlatform(code))
  const requiredPermission = to.meta.permission
  if (typeof requiredPermission === 'string' && !hasPermission(requiredPermission)) {
    return { name: 'forbidden' }
  }
  const anyPermissions = to.meta.anyPermissions
  if (
    Array.isArray(anyPermissions) &&
    !anyPermissions.some((code) => hasPermission(code as string))
  ) {
    return { name: 'forbidden' }
  }
  return true
})

router.afterEach((to) => {
  const title = typeof to.meta.title === 'string' ? to.meta.title : APP_NAME
  const workspace = useWorkspaceStore()
  document.title = buildDocumentTitle(
    title,
    workspace.domains,
    workspace.currentProject,
  )
})
