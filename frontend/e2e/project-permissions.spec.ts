import { expect, test, type Page } from '@playwright/test'

/**
 * P1-07 回归：仅拥有项目角色（PROJECT_RUNNER，平台权限为空）的成员，
 * 必须能看到并用项目内资源操作按钮（用例新建 / 任务新建 / 设置页环境 Tab）。
 *
 * 依赖演示账号 qa_owner / CaseOwner#12345（seed_demo：PLATFORM_MEMBER + PROJECT_RUNNER）。
 */

const RUNNER = { username: 'qa_owner', password: 'CaseOwner#12345' }

async function loginAs(page: Page, credentials: { username: string; password: string }) {
  await page.goto('/login')
  await page.locator('#username').fill(credentials.username)
  await page.locator('#password').fill(credentials.password)
  await page.getByRole('button', { name: '进入控制台' }).click()
  await expect(page).not.toHaveURL(/\/login/)
}

test('项目执行者（平台权限为空）可见用例 / 任务 / 设置页的项目级操作', async ({ page }) => {
  await loginAs(page, RUNNER)

  // 用例页：新建用例按钮可见
  await page.goto('/cases')
  await expect(page.getByRole('button', { name: /新建用例/ })).toBeVisible()

  // 任务页：新建任务按钮可见
  await page.goto('/tasks')
  await expect(page.getByRole('button', { name: /新建/ }).first()).toBeVisible()

  // 设置页：环境 Tab 可见（项目权限 environment:read / environment:write）
  await page.goto('/settings')
  await expect(page.getByRole('button', { name: /环境/ }).first()).toBeVisible()

  // 平台级管理入口（用户 / 角色）对项目执行者不可见：
  // 账号只保留通知类自助权限，任何平台管理权限都不应出现。
  const me = await page.evaluate(async () => {
    const token = localStorage.getItem('agent_eval_token')
    const response = await fetch('/api/v1/auth/me', {
      headers: { Authorization: `Bearer ${token ?? ''}` },
    })
    return response.json()
  })
  const managementPermissions = (me.permissions ?? []).filter(
    (code: string) => !code.startsWith('notification:'),
  )
  expect(managementPermissions).toEqual([])
})
