<script setup lang="ts">
import { onBeforeUnmount, onMounted } from 'vue'
import { useRouter } from 'vue-router'
import ConfirmDialog from './components/ConfirmDialog.vue'
import DebugBubbleHost from './components/DebugBubbleHost.vue'
import ToastHost from './components/ToastHost.vue'
import { useAuthStore } from './stores/auth'
import { useToastStore } from './stores/toast'

const router = useRouter()
const auth = useAuthStore()
const toast = useToastStore()

let lastExpiredAt = 0

/**
 * 登录失效（令牌过期 / 服务端 401 / WS 4401）：静默清理会话并回到登录页。
 * 不弹红色错误提示——过期重新登录属于正常流程，不是异常；同时清掉在途请求遗留的报错。
 */
function handleExpired(): void {
  const now = Date.now()
  if (now - lastExpiredAt < 1500) return
  lastExpiredAt = now
  auth.logout()
  toast.clear()
  const current = router.currentRoute.value
  if (current.name !== 'login') {
    const redirect = current.fullPath && current.fullPath !== '/' ? current.fullPath : undefined
    void router.push(redirect ? { name: 'login', query: { redirect } } : { name: 'login' })
  }
}

/** 其他标签页登出 / 登录失效时会清空共享的 localStorage 令牌：本标签页同步静默退出，避免后续请求产生 401。 */
function handleStorage(event: StorageEvent): void {
  if (event.storageArea !== localStorage || event.key !== 'agent_eval_token') return
  if (event.newValue === null && auth.token) handleExpired()
}

onMounted(() => {
  window.addEventListener('auth:expired', handleExpired)
  window.addEventListener('storage', handleStorage)
  if (auth.token && !auth.loaded) {
    void auth.fetchProfile().catch(() => undefined)
  }
})

onBeforeUnmount(() => {
  window.removeEventListener('auth:expired', handleExpired)
  window.removeEventListener('storage', handleStorage)
})
</script>

<template>
  <RouterView />
  <ToastHost />
  <DebugBubbleHost />
  <ConfirmDialog />
</template>
