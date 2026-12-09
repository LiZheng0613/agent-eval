import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

/**
 * 回归验证：用户详情抽屉重设计（消除「平台角色」与「项目角色」双保存按钮误点陷阱）。
 */

const platformRoles = [
  {
    id: 1,
    code: 'SYSTEM_ADMIN',
    name: '系统管理员',
    description: '全平台管理权限',
    scope: 'PLATFORM',
    data_scope: 'ALL',
    is_system: true,
    status: 'ACTIVE',
    user_count: 1,
    permission_count: 55,
    grantable: true,
  },
  {
    id: 2,
    code: 'PLATFORM_AUDITOR',
    name: '平台审计员',
    description: '只读查看全平台审计',
    scope: 'PLATFORM',
    data_scope: 'ALL',
    is_system: true,
    status: 'ACTIVE',
    user_count: 0,
    permission_count: 7,
    grantable: true,
  },
  {
    id: 3,
    code: 'PLATFORM_MEMBER',
    name: '普通平台成员',
    description: '默认空权限底座',
    scope: 'PLATFORM',
    data_scope: 'ALL',
    is_system: true,
    status: 'ACTIVE',
    user_count: 2,
    permission_count: 2,
    grantable: true,
  },
  {
    id: 10,
    code: 'DOMAIN_OWNER',
    name: '项目负责人',
    description: '项目全局管理',
    scope: 'DOMAIN',
    data_scope: 'ALL',
    is_system: true,
    status: 'ACTIVE',
    user_count: 1,
    permission_count: 10,
    grantable: true,
  },
]

const memberUser = {
  id: 50,
  username: 'new_user',
  display_name: '新注册用户',
  email: null,
  phone: null,
  status: 'ACTIVE',
  roles: [{ id: 3, code: 'PLATFORM_MEMBER', name: '普通平台成员', scope: 'PLATFORM' }],
  last_login_at: null,
  created_at: '2026-12-09T00:00:00',
  must_change_password: false,
  last_login_ip: null,
  created_by: null,
  updated_at: null,
  domains: [] as Array<{ domain_id: number; domain_code: string; domain_name: string; role_id: number; role_code: string; role_name: string }>,
  projects: [],
  can_manage: true,
}

const mocks = vi.hoisted(() => ({
  usersList: vi.fn(async () => ({ items: [memberUser], total: 1 })),
  usersGet: vi.fn(async () => ({ ...memberUser })),
  setRoles: vi.fn(async (_id: number, roleIds: number[]) => ({
    ...memberUser,
    roles: platformRoles
      .filter((r) => roleIds.includes(r.id))
      .map((r) => ({ id: r.id, code: r.code, name: r.name, scope: r.scope })),
  })),
  setDomainRoles: vi.fn(async (_id: number, assignments: Array<{ domain_id: number; role_id: number }>) => ({
    ...memberUser,
    domains: assignments.map((item) => ({
      domain_id: item.domain_id,
      domain_code: 'ask-risk',
      domain_name: '问险',
      role_id: item.role_id,
      role_code: 'DOMAIN_OWNER',
      role_name: '项目负责人',
    })),
  })),
  directory: vi.fn(async () => ({ domains: [] as Array<{ id: number; code: string; name: string }> })),
  approve: vi.fn(async () => ({ id: 88, status: 'APPROVED' })),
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
      setRoles: mocks.setRoles,
    },
    roles: {
      list: vi.fn(async () => platformRoles),
      permissions: vi.fn(async () => []),
      get: vi.fn(async (id: number) => ({
        ...(platformRoles.find((r) => r.id === id) ?? platformRoles[2]),
        permission_codes: id === 1 ? ['user:read', 'user:write'] : [],
      })),
    },
  },
}))

vi.mock('../../src/api/onboarding', () => ({
  onboardingApi: {
    users: {
      approve: mocks.approve,
      reject: vi.fn(),
      setDomainRoles: mocks.setDomainRoles,
    },
    directory: mocks.directory,
  },
}))

import UsersView from '../../src/access/UsersView.vue'
import { confirmState, settleConfirm } from '../../src/composables/useConfirm'
import { useAuthStore } from '../../src/stores/auth'

const mounted: Array<{ unmount: () => void }> = []

async function mountAndOpenDrawer(): Promise<ReturnType<typeof mount>> {
  const pinia = createPinia()
  setActivePinia(pinia)
  const auth = useAuthStore()
  auth.user = {
    id: 1,
    username: 'admin',
    display_name: '管理员',
    roles: ['SYSTEM_ADMIN'],
    permissions: [
      'user:read',
      'user:write',
      'role:read',
      'role:assign',
      'domain:manage',
      'user:reset_password',
    ],
    must_change_password: false,
  } as never

  const wrapper = mount(UsersView, {
    attachTo: document.body,
    global: { plugins: [pinia], stubs: { AccessTabs: true } },
  })
  mounted.push(wrapper)
  await flushPromises()
  const row = wrapper.findAll('tbody tr').find((tr) => tr.text().includes('新注册用户'))
  expect(row).toBeTruthy()
  await row!.trigger('click')
  await flushPromises()
  return wrapper
}

function drawerRoot(): HTMLElement {
  const aside = document.body.querySelector('aside.pointer-events-auto') as HTMLElement | null
  if (!aside) throw new Error('drawer not open')
  return aside
}

function drawerButtons(): HTMLButtonElement[] {
  return Array.from(drawerRoot().querySelectorAll('button'))
}

function findRoleCheckbox(labelText: string): HTMLInputElement {
  const labels = Array.from(drawerRoot().querySelectorAll('label'))
  const matched = labels.find((el) => el.textContent?.includes(labelText))
  const input = matched?.querySelector('input[type="checkbox"]') as HTMLInputElement | null
  if (!input) throw new Error(`checkbox not found for ${labelText}`)
  return input
}

describe('UsersView 用户抽屉重设计：统一保存与分页隔离', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    for (const wrapper of mounted.splice(0)) wrapper.unmount()
    document.body.innerHTML = ''
    settleConfirm(false)
    mocks.directory.mockResolvedValue({ domains: [] })
    mocks.usersGet.mockResolvedValue({ ...memberUser })
  })

  it('抽屉内不再存在独立「保存项目角色」按钮；勾选系统管理员自动取消平台成员并经统一按钮保存', async () => {
    await mountAndOpenDrawer()

    // 不得出现容易误点的「保存项目角色」按钮
    expect(drawerButtons().some((btn) => btn.textContent?.includes('保存项目角色'))).toBe(false)

    // 初始未修改时底部统一保存按钮禁用
    const initialSave = drawerButtons().find((btn) => btn.textContent?.includes('保存更改'))
    expect(initialSave).toBeTruthy()
    expect(initialSave!.disabled).toBe(true)

    // 勾选系统管理员 → 自动取消冗余的普通平台成员
    const adminCb = findRoleCheckbox('系统管理员')
    const memberCb = findRoleCheckbox('普通平台成员')
    expect(memberCb.checked).toBe(true)
    adminCb.dispatchEvent(new Event('change', { bubbles: true }))
    await flushPromises()

    expect(findRoleCheckbox('系统管理员').checked).toBe(true)
    expect(findRoleCheckbox('普通平台成员').checked).toBe(false)

    // 统一保存按钮高亮启用，明确标示待保存项
    const saveBtn = drawerButtons().find((btn) => btn.textContent?.includes('保存更改（平台角色）'))
    expect(saveBtn).toBeTruthy()
    expect(saveBtn!.disabled).toBe(false)

    saveBtn!.click()
    await flushPromises()

    expect(mocks.setRoles).toHaveBeenCalledTimes(1)
    expect(mocks.setRoles).toHaveBeenCalledWith(50, [1])
    expect(mocks.setDomainRoles).not.toHaveBeenCalled()
  })

  it('切换分页同时修改平台角色与项目角色后，点击统一保存按钮一次提交两项变更', async () => {
    mocks.directory.mockResolvedValue({
      domains: [{ id: 7, code: 'ask-risk', name: '问险' }],
    })
    await mountAndOpenDrawer()

    // 在「基础与平台角色」页勾选平台审计员
    findRoleCheckbox('平台审计员').dispatchEvent(new Event('change', { bubbles: true }))
    await flushPromises()

    // 切换到「项目与团队归属」页并勾选项目
    const workspaceTab = drawerButtons().find((btn) => btn.textContent?.includes('项目与团队归属'))
    expect(workspaceTab).toBeTruthy()
    workspaceTab!.click()
    await flushPromises()

    findRoleCheckbox('问险').dispatchEvent(new Event('change', { bubbles: true }))
    await flushPromises()

    const saveBtn = drawerButtons().find((btn) =>
      btn.textContent?.includes('保存更改（平台角色、项目角色）'),
    )
    expect(saveBtn).toBeTruthy()
    saveBtn!.click()
    await flushPromises()

    expect(mocks.setRoles).toHaveBeenCalledWith(50, [3, 2])
    expect(mocks.setDomainRoles).toHaveBeenCalledWith(50, [{ domain_id: 7, role_id: 10 }])
  })

  it('存在未保存的角色修改时，点击取消关闭抽屉会弹出确认框避免误丢更改', async () => {
    await mountAndOpenDrawer()

    findRoleCheckbox('系统管理员').dispatchEvent(new Event('change', { bubbles: true }))
    await flushPromises()

    const cancelBtn = drawerButtons().find((btn) => btn.textContent?.trim() === '取消')
    expect(cancelBtn).toBeTruthy()
    cancelBtn!.click()
    await flushPromises()

    expect(confirmState().open).toBe(true)
    expect(confirmState().title).toBe('放弃未保存变更')
    // 取消放弃 → 抽屉保持打开
    settleConfirm(false)
    await flushPromises()
    expect(document.body.querySelector('aside.pointer-events-auto')).toBeTruthy()
  })

  it('待审批账号先勾选系统管理员再点击「通过」时，保留未保存勾选不静默回退为平台成员', async () => {
    mocks.usersGet
      .mockResolvedValueOnce({ ...memberUser, status: 'PENDING' })
      .mockResolvedValueOnce({ ...memberUser, status: 'ACTIVE' })
    await mountAndOpenDrawer()

    findRoleCheckbox('系统管理员').dispatchEvent(new Event('change', { bubbles: true }))
    await flushPromises()
    expect(findRoleCheckbox('系统管理员').checked).toBe(true)

    const approveBtn = drawerButtons().find((btn) => btn.textContent?.trim() === '通过')
    expect(approveBtn).toBeTruthy()
    approveBtn!.click()
    await flushPromises()

    expect(mocks.approve).toHaveBeenCalledWith(50)
    // 审批后保留已勾选的系统管理员，未被刷回 PLATFORM_MEMBER
    expect(findRoleCheckbox('系统管理员').checked).toBe(true)
    expect(findRoleCheckbox('普通平台成员').checked).toBe(false)
  })
})
