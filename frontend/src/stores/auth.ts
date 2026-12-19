import { computed, ref } from 'vue'
import { defineStore } from 'pinia'
import { api } from '../api'
import { onboardingApi } from '../api/onboarding'
import { ApiError, getToken, setToken } from '../api/client'
import type { UserProfile } from '../types'
import { clearAiDraftsForUser } from '../utils/aiDraftStorage'
import { CURRENT_USER_KEY } from '../utils/lastWorkspace'
import { isPlatformAdminProfile, isRestrictedTokenProfile } from '../utils/authIdentity'
import {
  disconnectNotificationStream,
  resetLastDelivery,
} from '../composables/useNotificationStream'
import { useDebugStore } from './debug'
import { useWorkspaceStore } from './workspace'

export const useAuthStore = defineStore('auth', () => {
  const token = ref<string | null>(getToken())
  const user = ref<UserProfile | null>(null)
  const username = ref<string>(localStorage.getItem(CURRENT_USER_KEY) ?? '')
  const loading = ref(false)
  const loaded = ref(false)
  const error = ref<string | null>(null)

  const isAuthenticated = computed(() => Boolean(token.value))
  const displayName = computed(() => user.value?.display_name || username.value || '未登录')
  const isRestrictedToken = computed(() => isRestrictedTokenProfile(user.value, token.value))
  const roles = computed(() => {
    const raw = user.value?.roles ?? []
    // 受限 PAT 即使后端误回显 SYSTEM_ADMIN，前端也不以角色集展示/判定管理员。
    return isRestrictedToken.value ? raw.filter((role) => role !== 'SYSTEM_ADMIN') : raw
  })
  const permissions = computed(() => new Set(user.value?.permissions ?? []))
  const isAdmin = computed(() => isPlatformAdminProfile(user.value, token.value))
  const mustChangePassword = computed(() => Boolean(user.value?.must_change_password))

  function hasRole(role: string): boolean {
    if (role === 'SYSTEM_ADMIN' && isRestrictedToken.value) return false
    return roles.value.includes(role)
  }

  function can(code: string): boolean {
    return permissions.value.has(code)
  }

  /**
   * 平台级权限（ARCH-001 §3.5）：仅看 /auth/me 返回的平台权限集（PLATFORM 作用域权限码），
   * 不与任何项目权限合并；平台导航 / 平台页面统一使用本判定。
   * 受限 PAT 永远不展示平台管理入口（R1-A04）。
   */
  function canPlatform(code: string): boolean {
    if (isRestrictedToken.value) return false
    return isAdmin.value || permissions.value.has(code)
  }

  function canAny(codes: string[]): boolean {
    return codes.some(can)
  }

  async function login(name: string, password: string): Promise<void> {
    loading.value = true
    error.value = null
    try {
      const result = await api.login(name, password)
      // E-07：未经 logout 直接切到 /login 换号登录时，先断开旧通知流并清零游标，
      // 避免新账号复用旧账号 lastDeliveryId 导致漏推低 id 通知。
      disconnectNotificationStream()
      resetLastDelivery()
      setToken(result.access_token)
      token.value = result.access_token
      user.value = { ...result.user }
      username.value = result.user.username
      loaded.value = true
      localStorage.setItem(CURRENT_USER_KEY, result.user.username)
    } catch (exc) {
      error.value = exc instanceof ApiError ? exc.message : '登录失败'
      throw exc
    } finally {
      loading.value = false
    }
  }

  /**
   * 自助注册（ARCH-001 §6.1）。返回后端状态：`ACTIVE` 已自动签发 JWT 并写入会话；
   * `PENDING` 仅创建待审批账号，不建立会话。
   */
  async function register(payload: {
    username: string
    display_name: string
    password: string
    email?: string | null
    phone?: string | null
    invite_code?: string | null
  }): Promise<'ACTIVE' | 'PENDING'> {
    loading.value = true
    error.value = null
    try {
      const result = await onboardingApi.register(payload)
      if (result.status === 'ACTIVE' && result.access_token && result.user) {
        disconnectNotificationStream()
        resetLastDelivery()
        setToken(result.access_token)
        token.value = result.access_token
        // AUDIT-036：后端注册响应已返回 PLATFORM_MEMBER 的真实权限画像（load_user_auth），
        // 先据此初始化会话，再以 /auth/me 对账一次；对账失败不阻断注册（画像已完整非空）。
        applyProfile({
          id: result.user.id,
          username: result.user.username,
          display_name: result.user.display_name,
          roles: result.user.roles,
          permissions: result.user.permissions,
          must_change_password: result.user.must_change_password,
        })
        try {
          await fetchProfile()
        } catch {
          // 保留注册响应中的完整权限画像，不把 loaded 误标为空权限
        }
      }
      return result.status === 'ACTIVE' ? 'ACTIVE' : 'PENDING'
    } catch (exc) {
      error.value = exc instanceof ApiError ? exc.message : '注册失败'
      throw exc
    } finally {
      loading.value = false
    }
  }

  // 并发去重与会话代次：防止 logout 后在途 /auth/me 响应把已登出状态回写覆盖
  let profileInFlight: Promise<void> | null = null
  let sessionGen = 0

  async function fetchProfile(): Promise<void> {
    if (!token.value) return
    if (profileInFlight) return profileInFlight
    const gen = sessionGen
    let task: Promise<void> | null = null
    task = (async () => {
      try {
        const profile = await api.me()
        if (gen !== sessionGen || !token.value) return
        user.value = {
          ...profile,
          id: profile.id,
          username: profile.username,
          display_name: profile.display_name,
          roles: profile.roles,
          permissions: profile.permissions,
          must_change_password: profile.must_change_password,
        }
        username.value = profile.username
        localStorage.setItem(CURRENT_USER_KEY, profile.username)
        loaded.value = true
      } catch (exc) {
        if (gen === sessionGen && exc instanceof ApiError && exc.status === 401) logout()
        throw exc
      } finally {
        if (profileInFlight === task) profileInFlight = null
      }
    })()
    profileInFlight = task
    return task
  }

  function applyProfile(profile: UserProfile): void {
    user.value = { ...profile }
    username.value = profile.username
    loaded.value = true
    localStorage.setItem(CURRENT_USER_KEY, profile.username)
  }

  function logout(): void {
    sessionGen += 1
    profileInFlight = null
    // AUDIT-034：登出时清理当前用户的 AI 用例草稿（跨项目）与旧版全局固定键，杜绝换号串台。
    clearAiDraftsForUser(user.value?.id)
    setToken(null)
    disconnectNotificationStream()
    resetLastDelivery()
    localStorage.removeItem(CURRENT_USER_KEY)
    token.value = null
    user.value = null
    username.value = ''
    loaded.value = false
    useDebugStore().clear()
    useWorkspaceStore().reset()
  }

  return {
    token,
    user,
    username,
    displayName,
    roles,
    permissions,
    isAdmin,
    isRestrictedToken,
    mustChangePassword,
    loading,
    loaded,
    error,
    isAuthenticated,
    hasRole,
    can,
    canPlatform,
    canAny,
    login,
    register,
    fetchProfile,
    applyProfile,
    logout,
  }
})
