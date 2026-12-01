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

function handleExpired(): void {
  const now = Date.now()
  if (now - lastExpiredAt < 1500) return
  lastExpiredAt = now
  auth.logout()
  toast.error('登录状态已失效，请重新登录')
  const current = router.currentRoute.value
  if (current.name !== 'login') {
    const redirect = current.fullPath && current.fullPath !== '/' ? current.fullPath : undefined
    void router.push(redirect ? { name: 'login', query: { redirect } } : { name: 'login' })
  }
}

onMounted(() => {
  window.addEventListener('auth:expired', handleExpired)
  if (auth.token && !auth.loaded) {
    void auth.fetchProfile().catch(() => undefined)
  }
})

onBeforeUnmount(() => {
  window.removeEventListener('auth:expired', handleExpired)
})
</script>

<template>
  <RouterView />
  <ToastHost />
  <DebugBubbleHost />
  <ConfirmDialog />
</template>
