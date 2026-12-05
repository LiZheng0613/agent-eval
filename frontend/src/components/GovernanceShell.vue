<script setup lang="ts">
/**
 * 轻量治理壳（ARCH-001 §10）：承载不依赖项目上下文的页面
 * （/onboarding 项目与领域中心、/domains 多项目总览），提供统一的品牌头部与返回工作台入口。
 */
import { computed } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { RouterLink } from 'vue-router'
import MyMcpTokensModal from './MyMcpTokensModal.vue'
import { api } from '../api'
import { useAuthStore } from '../stores/auth'
import { useWorkspaceStore } from '../stores/workspace'
import { APP_NAME } from '../utils/branding'

const route = useRoute()
const router = useRouter()
const auth = useAuthStore()
const workspace = useWorkspaceStore()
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
  workspace.currentProject?.code ? `/p/${workspace.currentProject.code}/dashboard` : '',
)

function logout(): void {
  // 通知后端写入登出审计并吊销当前令牌（失败不阻塞前端清理）
  void api.logout().catch(() => undefined)
  auth.logout()
  void router.push({ name: 'login' })
}
</script>

<template>
  <div class="flex min-h-screen flex-col bg-canvas">
    <header class="sticky top-0 z-20 border-b border-line bg-white/90 backdrop-blur">
      <div class="mx-auto flex h-14 w-full max-w-7xl items-center gap-4 px-4">
        <div class="flex items-center gap-2.5">
          <div
            class="flex h-9 w-9 items-center justify-center rounded-xl bg-gradient-to-br from-indigo-500 to-indigo-600 text-sm font-bold text-white"
          >
            A
          </div>
          <div class="leading-tight">
            <p class="text-[12.5px] font-semibold text-ink">{{ APP_NAME }}</p>
            <p class="text-[9.5px] uppercase tracking-[0.14em] text-slate-500">{{ pageTitle }}</p>
          </div>
        </div>
        <nav class="ml-4 flex items-center gap-1 text-[12px] font-medium">
          <RouterLink to="/onboarding" class="rounded-lg px-3 py-1.5 transition" :class="route.name === 'onboarding-home' ? 'bg-brand-soft text-brand' : 'text-slate-500 hover:bg-canvas hover:text-ink'">
            项目与领域中心
          </RouterLink>
          <RouterLink to="/domains" class="rounded-lg px-3 py-1.5 transition" :class="route.name === 'domains-home' ? 'bg-brand-soft text-brand' : 'text-slate-500 hover:bg-canvas hover:text-ink'">
            多项目总览
          </RouterLink>
        </nav>
        <div class="ml-auto flex items-center gap-2">
          <button type="button" class="btn" @click="tokensOpen = true">我的 MCP 令牌</button>
          <RouterLink v-if="workbenchPath" :to="workbenchPath" class="btn">返回工作台</RouterLink>
          <div class="flex items-center gap-1.5 rounded-full border border-line-soft bg-white py-0.5 pl-0.5 pr-2.5" :title="auth.displayName">
            <span class="flex h-8 w-8 items-center justify-center rounded-full bg-slate-100 text-[11px] font-semibold text-slate-600">
              {{ (auth.displayName || 'A').slice(0, 1).toUpperCase() }}
            </span>
            <span class="max-w-[140px] truncate text-[11.5px] font-medium text-ink-soft">{{ auth.displayName }}</span>
          </div>
          <!-- 零项目用户在 /onboarding 也必须能退出换号（ARCH-001 审计修复 P1-1） -->
          <button type="button" class="btn text-rose-600 hover:bg-rose-50" title="退出登录" aria-label="退出登录" @click="logout">
            退出登录
          </button>
        </div>
      </div>
    </header>
    <main class="mx-auto w-full max-w-7xl flex-1 px-4 py-6">
      <RouterView />
    </main>
    <MyMcpTokensModal :open="tokensOpen" @close="tokensOpen = false" />
  </div>
</template>
