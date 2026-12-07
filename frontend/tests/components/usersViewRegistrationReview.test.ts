import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

/**
 * AUDIT-005：注册审批「批准 / 拒绝」接口返回的是审批单（ApprovalItem，键为
 * id/kind/status/...，不含 display_name/username/roles）。UsersView 不得把该返回值
 * 直接赋给 selected（用户详情），否则抽屉模板 `selected.display_name.slice()` 抛 TypeError。
 */

const pendingUser = {
  id: 42,
  username: 'pending_user',
  display_name: '待审批用户',
  email: null,
  phone: null,
  status: 'PENDING',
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

const approvalItem = {
  id: 901,
  kind: 'USER_REGISTRATION',
  category: 'ACCESS',
  status: 'APPROVED',
  scope: 'PLATFORM',
  title: '注册审批 · pending_user',
  summary: 'pending_user 申请加入平台',
  resource_type: 'user',
  resource_id: 42,
  result_resource_id: 42,
  requested_by_id: 42,
  requested_by_name: 'pending_user',
  request_note: null,
  approved_by_id: 1,
  approved_by_name: 'admin',
  review_comment: null,
  reviewed_at: '2026-12-08T00:00:00',
  created_at: '2026-12-08T00:00:00',
  updated_at: '2026-12-08T00:00:00',
  actions: [],
  detail_json: {},
}

const mocks = vi.hoisted(() => ({
  approve: vi.fn(async () => ({ ...approvalItem, status: 'APPROVED' })),
  reject: vi.fn(async () => ({ ...approvalItem, status: 'REJECTED' })),
  usersGet: vi.fn(async (id: number) => ({ ...pendingUser, id })),
  usersList: vi.fn(async () => ({ items: [pendingUser], total: 1 })),
}))

vi.mock('../../src/api', () => ({
  api: {
    users: {
      list: mocks.usersList,
      get: mocks.usersGet,
      update: vi.fn(),
      unlock: vi.fn(),
      resetPassword: vi.fn(),
      create: vi.fn(),
      setRoles: vi.fn(),
    },
    roles: {
      list: vi.fn(async () => []),
      permissions: vi.fn(async () => []),
      get: vi.fn(async () => ({ ...pendingUser.roles[0], permission_codes: [], data_scope: 'SELF', is_system: true, status: 'ACTIVE', user_count: 0, permission_count: 0, description: null })),
    },
  },
}))

vi.mock('../../src/api/onboarding', () => ({
  onboardingApi: {
    users: {
      approve: mocks.approve,
      reject: mocks.reject,
      setDomainRoles: vi.fn(),
    },
    directory: vi.fn(async () => ({ domains: [] })),
  },
}))

import UsersView from '../../src/access/UsersView.vue'
import { useAuthStore } from '../../src/stores/auth'

const mounted: Array<{ unmount: () => void }> = []

async function openPendingUserDrawer(): Promise<void> {
  const pinia = createPinia()
  setActivePinia(pinia)
  const auth = useAuthStore()
  auth.user = {
    id: 1,
    username: 'admin',
    display_name: '管理员',
    roles: ['SYSTEM_ADMIN'],
    permissions: ['user:read', 'user:write', 'role:read', 'role:assign', 'domain:manage', 'user:reset_password'],
    must_change_password: false,
  } as never

  const wrapper = mount(UsersView, {
    global: {
      plugins: [pinia],
      // AccessTabs 依赖 vue-router 的 useRoute()，本测试只关心抽屉逻辑
      stubs: { AccessTabs: true },
    },
  })
  mounted.push(wrapper)
  await flushPromises()
  const row = wrapper.findAll('tbody tr').find((tr) => tr.text().includes('待审批用户'))
  expect(row).toBeTruthy()
  await row!.trigger('click')
  await flushPromises()
}

/**
 * 抽屉通过 <Teleport to="body"> 渲染，需在 document.body 上查询。
 */
function bodyButtons(): HTMLButtonElement[] {
  return Array.from(document.body.querySelectorAll('button'))
}

function findReviewButton(label: string): HTMLButtonElement | undefined {
  return bodyButtons().find((button) => button.textContent?.trim() === label)
}

function drawerText(): string {
  return document.body.querySelector('aside.pointer-events-auto')?.textContent ?? ''
}

async function clickElement(element: Element | undefined): Promise<void> {
  if (!element) throw new Error('element not found')
  element.dispatchEvent(new MouseEvent('click', { bubbles: true }))
  await flushPromises()
}

describe('UsersView 注册审批批准 / 拒绝后抽屉渲染', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    for (const wrapper of mounted.splice(0)) wrapper.unmount()
    document.body.innerHTML = ''
    mocks.usersGet.mockImplementation(async (id: number) => ({ ...pendingUser, id }))
  })

  it('批准：approve 返回 ApprovalItem 时抽屉仍正常渲染，且重新拉取用户详情', async () => {
    mocks.usersGet.mockImplementationOnce(async () => ({ ...pendingUser }))
    mocks.usersGet.mockImplementationOnce(async () => ({ ...pendingUser, status: 'ACTIVE' }))
    await openPendingUserDrawer()
    expect(drawerText()).toContain('待审批用户')
    expect(drawerText()).toContain('pending_user')

    await clickElement(findReviewButton('通过'))

    expect(mocks.approve).toHaveBeenCalledWith(42)
    // 不再把 ApprovalItem 赋给 selected：抽屉头部仍渲染用户名 / 显示名，无 TypeError
    expect(drawerText()).toContain('pending_user')
    expect(drawerText()).toContain('待审批用户')
    expect(drawerText()).toContain('启用')
    // 审批单的 kind / title 不得出现在抽屉里（即 ApprovalItem 从未被当作用户详情渲染）
    expect(drawerText()).not.toContain('USER_REGISTRATION')
    expect(mocks.usersGet).toHaveBeenCalledWith(42)
    expect(mocks.usersGet).toHaveBeenCalledTimes(2)
  })

  it('拒绝：reject 返回 ApprovalItem 时抽屉仍正常渲染，且状态刷新为已禁用', async () => {
    mocks.usersGet.mockImplementationOnce(async () => ({ ...pendingUser }))
    mocks.usersGet.mockImplementationOnce(async () => ({ ...pendingUser, status: 'DISABLED' }))
    await openPendingUserDrawer()

    await clickElement(findReviewButton('拒绝'))

    expect(mocks.reject).toHaveBeenCalledWith(42)
    expect(drawerText()).toContain('pending_user')
    expect(drawerText()).toContain('待审批用户')
    expect(drawerText()).toContain('已禁用')
    expect(mocks.usersGet).toHaveBeenCalledWith(42)
    expect(mocks.usersGet).toHaveBeenCalledTimes(2)
  })

  it('批准后若用户详情拉取失败，抽屉安全关闭而非渲染审批单', async () => {
    mocks.usersGet.mockImplementationOnce(async () => ({ ...pendingUser }))
    mocks.usersGet.mockImplementationOnce(async () => {
      throw new Error('boom')
    })
    await openPendingUserDrawer()

    await clickElement(findReviewButton('通过'))

    expect(mocks.approve).toHaveBeenCalledWith(42)
    expect(drawerText()).not.toContain('USER_REGISTRATION')
    expect(drawerText()).not.toContain('注册审批 · pending_user')
  })
})
