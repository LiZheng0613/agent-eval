<script setup lang="ts">
/**
 * 轻量治理壳（ARCH-001 §10）：承载不依赖项目上下文的页面
 * （/onboarding 项目与领域中心、/domains 多项目总览），提供统一的品牌头部与返回工作台入口。
 */
import { computed } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { RouterLink } from 'vue-router'
import AppShell from './AppShell.vue'
import MyMcpTokensModal from './MyMcpTokensModal.vue'
import { api } from '../api'
import { useAuthStore } from '../stores/auth'
import { useWorkspaceStore } from '../stores/workspace'
import { APP_NAME } from '../utils/branding'
import { firstProjectEntryPath } from '../utils/accessibleRoute'

const route = useRoute()
const router = useRouter()
const auth = useAuthStore()
const workspace = useWorkspaceStore()
const useWorkbenchShell = computed(
  () => workspace.projects.length > 0 || auth.isAdmin,
)
const showMultiProjectOverview = computed(
  () => auth.isAdmin || workspace.multiProjectView,
)
const showPlatformAudit = computed(
  () => auth.can('audit:read') || auth.can('user:read') || auth.can('role:read'),
)
const showPlatformOps = computed(
  () => auth.can('ops:workers:read') || auth.can('ops:platform:read') || auth.can('grader:run'),
)
const platformAuditPath = computed(() => {
  if (auth.can('user:read')) return '/admin/users'
  if (auth.can('role:read')) return '/admin/roles'
  return '/admin/audit'
})
const tokensOpen = computed({
  get: () => route.query.tokens === '1',
  set: (value: boolean) => {
    const query = { ...route.query }
    if (value) query.tokens = '1'
    else delete query.tokens
    void router.replace({ query })
  },
})

const pageTitle = computed(() => (typeof route.meta.title === 'string' ? route.meta.title : APP_NAME))
const workbenchPath = computed(() =>
  workspace.currentProject?.code
    ? firstProjectEntryPath(workspace.currentProject.code, auth, workspace)
    : '',
)

function logout(): void {
  // 通知后端写入登出审计并吊销当前令牌（失败不阻塞前端清理）
  void api.logout().catch(() => undefined)
  auth.logout()
  void router.push({ name: 'login' })
}
</script>

<template>
  <!-- 已有项目或管理员全程留在统一 AppShell 外框，避免切换顶栏布局产生割裂感；仅零项目引导期使用轻量顶栏 -->
  <AppShell v-if="useWorkbenchShell" />
  <div v-else class="flex min-h-screen flex-col bg-canvas">
    <header class="sticky top-0 z-20 border-b border-line bg-white/90 backdrop-blur">
      <div class="mx-auto flex h-14 w-full max-w-[1460px] items-center gap-4 px-6 max-md:px-4">
        <div class="flex items-center gap-2.5">
          <div
            class="flex h-8 w-8 items-center justify-center rounded-[9px] bg-gradient-to-br from-indigo-500 to-indigo-600 text-[13px] font-bold text-white shadow-[0_6px_14px_-8px_rgba(79,70,229,0.9)]"
          >
            A
          </div>
          <div class="leading-tight">
            <p class="text-[13px] font-semibold text-ink">{{ APP_NAME }}</p>
            <p class="text-[11px] text-slate-500">{{ pageTitle }}</p>
          </div>
        </div>
        <nav class="ml-4 flex items-center gap-1 text-xs font-medium">
          <RouterLink to="/onboarding" class="rounded-lg px-3 py-1.5 transition" :class="route.name === 'onboarding-home' ? 'bg-brand-soft text-brand' : 'text-slate-600 hover:bg-canvas hover:text-ink'">
            团队与项目中心
          </RouterLink>
          <RouterLink v-if="showMultiProjectOverview" to="/domains" class="rounded-lg px-3 py-1.5 transition" :class="route.name === 'domains-home' ? 'bg-brand-soft text-brand' : 'text-slate-600 hover:bg-canvas hover:text-ink'">
            项目总览
          </RouterLink>
          <RouterLink to="/approvals" class="rounded-lg px-3 py-1.5 transition" :class="route.name === 'approvals-global' ? 'bg-brand-soft text-brand' : 'text-slate-600 hover:bg-canvas hover:text-ink'">
            审批中心
          </RouterLink>
          <RouterLink to="/me" class="rounded-lg px-3 py-1.5 transition" :class="route.name === 'personal-center' ? 'bg-brand-soft text-brand' : 'text-slate-600 hover:bg-canvas hover:text-ink'">
            个人中心
          </RouterLink>
          <RouterLink v-if="showPlatformOps" to="/admin/ops" class="rounded-lg px-3 py-1.5 transition" :class="route.name === 'admin-ops' ? 'bg-brand-soft text-brand' : 'text-slate-600 hover:bg-canvas hover:text-ink'">
            平台运维
          </RouterLink>
          <RouterLink v-if="showPlatformAudit" :to="platformAuditPath" class="rounded-lg px-3 py-1.5 transition" :class="String(route.name ?? '').startsWith('access-') ? 'bg-brand-soft text-brand' : 'text-slate-600 hover:bg-canvas hover:text-ink'">
            平台审计与账号
          </RouterLink>
        </nav>
        <div class="ml-auto flex items-center gap-2">
          <button type="button" class="btn btn-xs" @click="tokensOpen = true">MCP 令牌</button>
          <RouterLink v-if="workbenchPath" :to="workbenchPath" class="btn-primary btn-xs">返回工作台</RouterLink>
          <RouterLink
            to="/me"
            class="flex items-center gap-1.5 rounded-full border border-line-soft bg-white py-0.5 pl-0.5 pr-2.5 transition hover:border-slate-300"
            :title="auth.displayName"
          >
            <span class="flex h-7 w-7 items-center justify-center rounded-full bg-slate-100 text-[11px] font-semibold text-slate-600">
              {{ (auth.displayName || 'A').slice(0, 1).toUpperCase() }}
            </span>
            <span class="max-w-[140px] truncate text-xs font-medium text-ink-soft">{{ auth.displayName }}</span>
          </RouterLink>
          <!-- 零项目用户在 /onboarding 也必须能退出换号（ARCH-001 审计修复 P1-1） -->
          <button type="button" class="btn btn-xs text-rose-600 hover:bg-rose-50" title="退出登录" aria-label="退出登录" @click="logout">
            退出
          </button>
        </div>
      </div>
    </header>
    <div
      v-if="auth.mustChangePassword"
      class="mx-auto mt-3 flex w-full max-w-[1460px] flex-wrap items-center justify-between gap-2 px-6 max-md:px-4"
    >
      <div class="flex w-full flex-wrap items-center justify-between gap-2 rounded-xl border border-amber-200 bg-amber-50 px-4 py-2 text-xs text-amber-900">
        <span>当前账号正在使用初始或重置临时密码，请尽快修改密码以保障账号安全。</span>
        <RouterLink to="/me?tab=security" class="btn-primary btn-xs">立即修改密码</RouterLink>
      </div>
    </div>
    <main class="mx-auto w-full max-w-[1460px] flex-1 px-6 py-6 max-md:px-4">
      <RouterView />
    </main>
    <MyMcpTokensModal :open="tokensOpen" @close="tokensOpen = false" />
  </div>
</template>
