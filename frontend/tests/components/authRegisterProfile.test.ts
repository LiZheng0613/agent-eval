import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { getToken, setToken } from '../../src/api/client'

/**
 * AUDIT-036：自助注册成功后 auth.permissions 必须是 PLATFORM_MEMBER 的完整真实权限，
 * 不得把空权限集标记为 loaded=true。
 * AUDIT-034：logout() 清理当前用户的 AI 用例草稿键与旧版全局固定键。
 */

const profile = {
  id: 77,
  username: 'new_user',
  display_name: '新用户',
  roles: ['PLATFORM_MEMBER'],
  permissions: ['notification:read', 'notification:subscribe_self'],
  must_change_password: false,
}

const mocks = vi.hoisted(() => ({
  me: vi.fn(async () => ({ ...profile })),
  register: vi.fn(async () => ({
    status: 'ACTIVE',
    access_token: 'jwt-1',
    user: { ...profile },
  })),
}))

vi.mock('../../src/api', () => ({
  api: { me: mocks.me, login: vi.fn() },
}))
vi.mock('../../src/api/onboarding', () => ({
  onboardingApi: { register: mocks.register },
}))

import { LEGACY_AI_DRAFT_STORAGE_KEY, aiDraftStorageKey } from '../../src/utils/aiDraftStorage'
import { useAuthStore } from '../../src/stores/auth'

const payload = { username: 'new_user', display_name: '新用户', password: 'Passw0rd!2345' }

describe('auth store 注册画像与登出清理（AUDIT-034 / 036）', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    localStorage.clear()
    setToken(null)
    setActivePinia(createPinia())
  })

  it('AUDIT-036：注册成功后 permissions 为完整真实权限集，且与 /auth/me 对账', async () => {
    mocks.register.mockImplementationOnce(async () => ({
      status: 'ACTIVE',
      access_token: 'jwt-1',
      // 即便后端响应画像退化为空集，也必须通过 fetchProfile 补齐，而不是标记 loaded=true 后放任
      user: { ...profile, permissions: [] },
    }))
    const auth = useAuthStore()
    const status = await auth.register(payload)
    expect(status).toBe('ACTIVE')
    expect(mocks.me).toHaveBeenCalledTimes(1)
    expect(auth.loaded).toBe(true)
    expect([...auth.permissions].sort()).toEqual(['notification:read', 'notification:subscribe_self'])
    expect(auth.can('notification:read')).toBe(true)
  })

  it('AUDIT-036：后端注册响应已含真实权限时直接据此初始化会话', async () => {
    const auth = useAuthStore()
    await auth.register(payload)
    expect([...auth.permissions].sort()).toEqual(['notification:read', 'notification:subscribe_self'])
    expect(auth.user?.roles).toEqual(['PLATFORM_MEMBER'])
  })

  it('AUDIT-034：logout 清除当前用户的 AI 草稿键与旧固定键，不影响其他用户草稿', async () => {
    localStorage.setItem(aiDraftStorageKey(77, 5), '{}')
    localStorage.setItem(aiDraftStorageKey(77, 9), '{}')
    localStorage.setItem(LEGACY_AI_DRAFT_STORAGE_KEY, '{}')
    localStorage.setItem(aiDraftStorageKey(88, 5), '{}')
    const auth = useAuthStore()
    await auth.register(payload)
    expect(getToken()).toBe('jwt-1')

    auth.logout()

    expect(localStorage.getItem(aiDraftStorageKey(77, 5))).toBeNull()
    expect(localStorage.getItem(aiDraftStorageKey(77, 9))).toBeNull()
    expect(localStorage.getItem(LEGACY_AI_DRAFT_STORAGE_KEY)).toBeNull()
    expect(localStorage.getItem(aiDraftStorageKey(88, 5))).toBe('{}')
    expect(auth.loaded).toBe(false)
    expect(auth.user).toBeNull()
  })
})
