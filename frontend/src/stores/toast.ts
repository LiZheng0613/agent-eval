import { ref } from 'vue'
import { defineStore } from 'pinia'
import { AUTH_EXPIRED_MESSAGE } from '../api/client'

export type ToastType = 'success' | 'error' | 'info'

export interface ToastItem {
  id: number
  type: ToastType
  message: string
}

let seed = 0

export const useToastStore = defineStore('toast', () => {
  const items = ref<ToastItem[]>([])

  function remove(id: number): void {
    items.value = items.value.filter((item) => item.id !== id)
  }

  function push(type: ToastType, message: string, timeout = 4200): number {
    // 登录过期由 App 统一静默跳转登录页，在途请求抛出的过期错误不再作为红色提示弹出
    if (type === 'error' && message === AUTH_EXPIRED_MESSAGE) return -1
    seed += 1
    const id = seed
    items.value = [...items.value, { id, type, message }]
    if (timeout > 0) {
      window.setTimeout(() => remove(id), timeout)
    }
    return id
  }

  /** 清空全部提示（登录失效跳转时清理在途请求遗留的报错）。 */
  function clear(): void {
    items.value = []
  }

  const success = (message: string) => push('success', message)
  const error = (message: string) => push('error', message, 6000)
  const info = (message: string) => push('info', message)

  return { items, push, remove, clear, success, error, info }
})
