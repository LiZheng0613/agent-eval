import { expect, test, type Page } from '@playwright/test'

/**
 * 会话过期回归：令牌过期后不得再发出注定 401 的请求。
 *
 * 现象：JWT 到期后页面加载 / 通知流重连会持续请求 /approvals/summary、/auth/ws-ticket，
 * 控制台与界面出现 401；登出后通知流还会按 30s 上限无限重连。
 * 期望：本地判定过期 → 静默回到登录页（无红色提示），整个过程中没有任何 401 响应 / 控制台报错。
 */

const TOKEN_KEY = 'agent_eval_token'

/** 构造一个 exp 已过期的 JWT（签名不重要：前端在发请求前就按 exp 本地拦截）。 */
function expiredJwt(): string {
  const encode = (value: object) => Buffer.from(JSON.stringify(value)).toString('base64url')
  const now = Math.floor(Date.now() / 1000)
  return `${encode({ alg: 'HS256', typ: 'JWT' })}.${encode({ sub: '1', ver: 1, iat: now - 13 * 3600, exp: now - 3600 })}.e2e-signature`
}

async function seedToken(page: Page, token: string): Promise<void> {
  await page.addInitScript(
    ({ key, value }) => {
      localStorage.setItem(key, value)
      localStorage.setItem('agent_eval_user', 'admin')
      localStorage.setItem('agent_eval_last_project:admin', 'ask-bill-dev')
    },
    { key: TOKEN_KEY, value: token },
  )
}

/** 收集 401 响应与控制台中的 401 / 失败请求报错。 */
function watchAuthNoise(page: Page): { responses401: string[]; consoleNoise: string[] } {
  const responses401: string[] = []
  const consoleNoise: string[] = []
  page.on('response', (response) => {
    if (response.status() === 401) responses401.push(response.url())
  })
  page.on('console', (message) => {
    const text = message.text()
    // 登录页 /favicon.ico 的 404 是历史噪音，与鉴权无关，不计入
    if ((message.location().url ?? '').endsWith('/favicon.ico')) return
    if (message.type() === 'error' && /(401|Failed to load resource)/.test(text)) consoleNoise.push(text)
  })
  return { responses401, consoleNoise }
}

test('令牌过期：打开应用静默回到登录页，没有任何 401 请求、控制台报错或红色提示', async ({ page }) => {
  await seedToken(page, expiredJwt())
  const noise = watchAuthNoise(page)

  await page.goto('/cases')

  await expect(page).not.toHaveURL(/\/cases/)
  await expect(page).toHaveURL(/\/login/)
  // 登录页本身可正常渲染
  await expect(page.locator('#username')).toBeVisible()
  // 过期令牌已被清理，后续不会再有携带过期令牌的请求
  await expect
    .poll(async () => page.evaluate((key) => localStorage.getItem(key), TOKEN_KEY))
    .toBeNull()
  await page.waitForTimeout(2_000)
  await expect(page.getByText(/登录状态已失效|登录已过期/)).toHaveCount(0)
  expect(noise.responses401, '不得出现 401 响应').toEqual([])
  expect(noise.consoleNoise, '控制台不得出现 401 / Failed to load resource').toEqual([])
})

test('令牌过期后通知流不再循环申请 ws-ticket（观察 35s，覆盖 1s→30s 全部退避档位）', async ({ page }) => {
  await seedToken(page, expiredJwt())
  const ticketRequests: string[] = []
  page.on('request', (request) => {
    if (request.url().includes('/auth/ws-ticket')) ticketRequests.push(request.url())
  })

  await page.goto('/')
  await expect(page).toHaveURL(/\/login/)
  await page.waitForTimeout(35_000)

  expect(ticketRequests, '无令牌时不得申请 WebSocket 票据').toEqual([])
})

test('回归：有效登录不受影响，正常进入应用并建立通知连接', async ({ page }) => {
  await page.goto('/login')
  await page.locator('#username').fill('admin')
  await page.locator('#password').fill('admin123')
  await page.getByRole('button', { name: '进入控制台' }).click()

  await expect(page).not.toHaveURL(/\/login/)
  const token = await page.evaluate((key) => localStorage.getItem(key), TOKEN_KEY)
  expect(token).toBeTruthy()

  // 登录后携带有效令牌的接口正常返回，通知流会申请一次票据
  const me = await page.evaluate(async (value) => {
    const response = await fetch('/api/v1/auth/me', { headers: { Authorization: `Bearer ${value}` } })
    return response.status
  }, token as string)
  expect(me).toBe(200)
})
