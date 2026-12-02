import { createRouter, createWebHistory } from 'vue-router'
import type { RouteRecordRaw } from 'vue-router'
import { getToken } from './api/client'
import { useAuthStore } from './stores/auth'

const routes: RouteRecordRaw[] = [
  {
    path: '/login',
    name: 'login',
    component: () => import('./views/LoginView.vue'),
    meta: { title: '登录', public: true },
  },
  {
    path: '/',
    component: () => import('./components/AppShell.vue'),
    children: [
      {
        path: '',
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
        path: 'prompts',
        name: 'prompts',
        component: () => import('./views/PromptsView.vue'),
        meta: { title: 'Prompt 资产', permission: 'prompt:read' },
      },
      {
        path: 'trace',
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
          anyPermissions: ['environment:read', 'model:read', 'maintenance:read'],
        },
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
          ],
        },
      },
      {
        path: 'access',
        name: 'access-index',
        // 重定向延迟到 beforeEach 中等待 auth.fetchProfile() 完成后执行，避免冷刷新误跳 /403
        component: () => import('./access/UsersView.vue'),
      },
      {
        path: 'access/users',
        name: 'access-users',
        component: () => import('./access/UsersView.vue'),
        meta: {
          title: '用户管理',
          nav: 'access',
          permission: 'user:read',
          accessTab: 'users',
          breadcrumb: [{ label: '用户与权限', to: '/access' }],
        },
      },
      {
        path: 'access/roles',
        name: 'access-roles',
        component: () => import('./access/RolesView.vue'),
        meta: {
          title: '角色权限',
          nav: 'access',
          permission: 'role:read',
          accessTab: 'roles',
          breadcrumb: [{ label: '用户与权限', to: '/access' }],
        },
      },
      {
        path: 'access/audit',
        name: 'access-audit',
        component: () => import('./access/AuditView.vue'),
        meta: {
          title: '审计日志',
          nav: 'access',
          permission: 'audit:read',
          accessTab: 'audit',
          breadcrumb: [{ label: '用户与权限', to: '/access' }],
        },
      },
    ],
  },
  {
    path: '/403',
    name: 'forbidden',
    component: () => import('./views/ForbiddenView.vue'),
    meta: { title: '无访问权限' },
  },
  { path: '/:pathMatch(.*)*', redirect: '/' },
]

export const router = createRouter({
  history: createWebHistory(),
  routes,
  scrollBehavior: (to, from, savedPosition) => {
    if (savedPosition) return savedPosition
    // 同一页面只同步查询参数（页签 / 抽屉 / 筛选）时保持当前位置，
    // 否则会把「定位到对话」等就地滚动拉回页面顶部。
    if (to.path === from.path) return {}
    return { top: 0 }
  },
})

export function firstAccessiblePath(auth: ReturnType<typeof useAuthStore>): string {
  if (auth.can('dashboard:read')) return '/'
  if (auth.can('task:read')) return '/tasks'
  if (auth.can('case:read')) return '/cases'
  if (auth.can('prompt:read')) return '/prompts'
  if (
    auth.canAny([
      'stats:read',
      'candidate:read',
      'grader:run',
      'caliber:read',
      'capability:read',
    ])
  ) {
    return '/ops'
  }
  if (auth.can('user:read')) return '/access/users'
  if (auth.can('role:read')) return '/access/roles'
  if (auth.can('audit:read')) return '/access/audit'
  if (auth.canAny(['environment:read', 'model:read', 'maintenance:read'])) return '/settings'
  return '/403'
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

  if (to.name === 'access-index') {
    if (auth.can('user:read')) return '/access/users'
    if (auth.can('role:read')) return '/access/roles'
    if (auth.can('audit:read')) return '/access/audit'
    return { name: 'forbidden' }
  }

  if (to.meta.requiresAdmin && !auth.isAdmin) {
    return { name: 'forbidden' }
  }

  const requiredPermission = to.meta.permission
  if (typeof requiredPermission === 'string' && !auth.can(requiredPermission)) {
    if (to.path === '/') {
      const fallback = firstAccessiblePath(auth)
      if (fallback !== '/') return fallback
    }
    return { name: 'forbidden' }
  }

  const anyPermissions = to.meta.anyPermissions
  if (Array.isArray(anyPermissions) && !auth.canAny(anyPermissions as string[])) {
    return { name: 'forbidden' }
  }
  return true
})

router.afterEach((to) => {
  const title = typeof to.meta.title === 'string' ? to.meta.title : '测试平台'
  document.title = `${title} · 问账批量测试平台`
})
