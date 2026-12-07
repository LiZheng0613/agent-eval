import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

/**
 * AUDIT-035：用户管理「重置密码」与「批量禁用」为不可逆操作，必须先弹出 tone: 'danger'
 * 二次确认；用户取消时不触发后端请求，确认后才调用 API。
 */

const activeUser = {
  id: 43,
  username: 'normal_user',
  display_name: '普通用户',
  email: null,
  phone: null,
  status: 'ACTIVE',
  roles: [{ id: 2, code: 'PLATFORM_MEMBER', name: '普通成员', scope: 'PLATFORM' }],
  last_login_at: null,
  created_at: '2026-12-01T00:00:00',
  must_change_password: false,
  last_login_ip: null,
  created_by: null,
  updated_at: null,
  domains: [],
  projects: [],
  can_manage: true,
}

const mocks = vi.hoisted(() => ({
  resetPassword: vi.fn(async () => ({ temp_password: 'Tmp-12345678' })),
  usersUpdate: vi.fn(async () => ({ ...activeUser })),
  usersList: vi.fn(async () => ({ items: [activeUser], total: 1 })),
}))

vi.mock('../../src/api', () => ({
  api: {
    users: {
      list: mocks.usersList,
      get: vi.fn(async () => ({ ...activeUser })),
      update: mocks.usersUpdate,
      unlock: vi.fn(),
      resetPassword: mocks.resetPassword,
      create: vi.fn(),
      setRoles: vi.fn(),
    },
    roles: {
      list: vi.fn(async () => []),
      permissions: vi.fn(async () => []),
      get: vi.fn(async () => ({ ...activeUser.roles[0], permission_codes: [], data_scope: 'SELF', is_system: true, status: 'ACTIVE', user_count: 0, permission_count: 0, description: null })),
    },
  },
}))

vi.mock('../../src/api/onboarding', () => ({
  onboardingApi: {
    users: { approve: vi.fn(), reject: vi.fn(), setDomainRoles: vi.fn() },
    directory: vi.fn(async () => ({ domains: [] })),
  },
}))

import UsersView from '../../src/access/UsersView.vue'
import { confirmState, settleConfirm } from '../../src/composables/useConfirm'
import { useAuthStore } from '../../src/stores/auth'

const mounted: Array<{ unmount: () => void }> = []

function bodyButtons(): HTMLButtonElement[] {
  return Array.from(document.body.querySelectorAll('button'))
}

function findButton(label: string): HTMLButtonElement | undefined {
  return bodyButtons().find((button) => button.textContent?.trim() === label)
}

async function clickElement(element: Element | undefined): Promise<void> {
  if (!element) throw new Error('element not found')
  element.dispatchEvent(new MouseEvent('click', { bubbles: true }))
  await flushPromises()
}

async function mountUsersView(): Promise<ReturnType<typeof mount>> {
  const pinia = createPinia()
  setActivePinia(pinia)
  const auth = useAuthStore()
  auth.user = {
    id: 1,
    username: 'admin',
    display_name: '管理员',
    roles: ['SYSTEM_ADMIN'],
    permissions: ['user:read', 'user:write', 'role:read', 'role:assign', 'user:reset_password'],
    must_change_password: false,
  } as never
  const wrapper = mount(UsersView, {
    attachTo: document.body,
    global: { plugins: [pinia], stubs: { AccessTabs: true } },
  })
  mounted.push(wrapper)
  await flushPromises()
  return wrapper
}

async function openUserDrawer(wrapper: ReturnType<typeof mount>): Promise<void> {
  const row = wrapper.findAll('tbody tr').find((tr) => tr.text().includes('普通用户'))
  expect(row).toBeTruthy()
  await row!.trigger('click')
  await flushPromises()
}

describe('UsersView 危险操作二次确认（AUDIT-035）', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    for (const wrapper of mounted.splice(0)) wrapper.unmount()
    document.body.innerHTML = ''
    settleConfirm(false)
  })

  it('重置密码：先弹出 danger 确认框，取消时不调用 API', async () => {
    const wrapper = await mountUsersView()
    await openUserDrawer(wrapper)

    await clickElement(findButton('重置密码'))

    expect(confirmState().open).toBe(true)
    expect(confirmState().tone).toBe('danger')
    expect(confirmState().title).toBe('重置密码')
    expect(mocks.resetPassword).not.toHaveBeenCalled()

    settleConfirm(false)
    await flushPromises()
    expect(confirmState().open).toBe(false)
    expect(mocks.resetPassword).not.toHaveBeenCalled()
  })

  it('重置密码：确认后才调用 resetPassword API', async () => {
    const wrapper = await mountUsersView()
    await openUserDrawer(wrapper)

    await clickElement(findButton('重置密码'))
    expect(mocks.resetPassword).not.toHaveBeenCalled()
    settleConfirm(true)
    await flushPromises()

    expect(mocks.resetPassword).toHaveBeenCalledTimes(1)
    expect(mocks.resetPassword).toHaveBeenCalledWith(43)
  })

  it('批量禁用：先弹出 danger 确认框，取消时不调用 API；确认后才禁用', async () => {
    const wrapper = await mountUsersView()
    const checkbox = wrapper.find('tbody input[type="checkbox"]')
    expect(checkbox.exists()).toBe(true)
    await checkbox.setValue(true)
    await flushPromises()

    await clickElement(findButton('批量禁用'))
    expect(confirmState().open).toBe(true)
    expect(confirmState().tone).toBe('danger')
    expect(confirmState().title).toBe('批量禁用账号')
    expect(mocks.usersUpdate).not.toHaveBeenCalled()

    settleConfirm(false)
    await flushPromises()
    expect(mocks.usersUpdate).not.toHaveBeenCalled()

    await clickElement(findButton('批量禁用'))
    settleConfirm(true)
    await flushPromises()
    expect(mocks.usersUpdate).toHaveBeenCalledTimes(1)
    expect(mocks.usersUpdate).toHaveBeenCalledWith(43, { status: 'DISABLED' })
  })
})
