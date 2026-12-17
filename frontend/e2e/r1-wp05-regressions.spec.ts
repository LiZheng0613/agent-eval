import { expect, test, type Page, type Route } from '@playwright/test'

/**
 * Round 1 WP-05 前端回归（真实服务 + 必要接口 mock 固定数据）：
 * - R1-A41：零项目用户 / 无权项目路径统一落到 onboarding-home 并渲染正文与标题
 * - R1-A42 / R1-D11：Onboarding 分离入组申请与新项目注册、无 #null、待审批计数准确且撤销同步刷新
 * - R1-A32：失败聚类跳转统一使用 triage_* 过滤键
 * - R1-A44：视图设置抽屉支持 Esc 关闭且不再拦截后续点击
 * - R1-A35：个人中心收件箱消费 payload.deep_link / approval.* 回退跳转 /approvals
 */

async function seedAuth(
  page: Page,
  credentials: { username: string; password: string },
  projectCode?: string,
): Promise<string> {
  const response = await page.request.post('/api/v1/auth/login', { data: credentials })
  expect(response.ok(), `login ${credentials.username}`).toBeTruthy()
  const { access_token: token } = (await response.json()) as { access_token: string }
  await page.addInitScript(
    (value: { token: string; username: string; projectCode?: string }) => {
      localStorage.setItem('agent_eval_token', value.token)
      localStorage.setItem('agent_eval_user', value.username)
      if (value.projectCode) {
        localStorage.setItem(`agent_eval_last_project:${value.username}`, value.projectCode)
      }
    },
    { token, username: credentials.username, projectCode },
  )
  return token
}

function approvalRow(overrides: Record<string, unknown>) {
  return {
    id: 1,
    kind: 'JOIN_PROJECT',
    category: 'ACCESS',
    status: 'PENDING',
    title: '申请加入',
    summary: '申请加入团队',
    target_scope: 'PROJECT',
    target_project_id: 101,
    target_domain_id: null,
    requested_by_id: 7,
    requested_by_name: 'e2e_demo',
    reviewer_id: null,
    review_comment: null,
    reviewed_at: null,
    submit_note: 'E2E 申请',
    detail_summary: { requested_role_id: 3, requested_role_code: 'PROJECT_RUNNER' },
    created_at: '2026-12-10T00:00:00',
    updated_at: '2026-12-10T00:00:00',
    ...overrides,
  }
}

test('R1-A41 零项目用户访问 / 与无权项目路径渲染 onboarding-home 正文并修正标题', async ({ page }) => {
  await seedAuth(page, { username: 'newcomer_demo', password: 'Newcomer#12345' })

  await page.goto('/')
  await expect(page).toHaveURL(/\/onboarding$/)
  await expect(page.getByText('欢迎加入，选择你的团队或项目')).toBeVisible()
  await expect(page).toHaveTitle(/团队与项目中心/)
  await expect(page).not.toHaveTitle(/Agent 评测 · Agent 评测/)

  await page.goto('/p/ask-bill-dev/cases')
  await expect(page).toHaveURL(/\/onboarding$/)
  await expect(page.getByText('欢迎加入，选择你的团队或项目')).toBeVisible()
  await expect(page.getByText('浏览目录并申请')).toBeVisible()
})

test('R1-A42 / R1-D01 / R1-D11 Onboarding 分离展示、无 #null、计数准确且撤销同步刷新', async ({ page }) => {
  await seedAuth(page, { username: 'admin', password: 'admin123' }, 'ask-bill-dev')
  let withdrawnRegistration = false
  const approvalHeaders: Array<string | undefined> = []

  await page.route('**/api/v1/workspaces/directory', (route) =>
    route.fulfill({ json: { projects: [], domains: [] } }),
  )
  await page.route('**/api/v1/workspaces/roles**', (route) => route.fulfill({ json: [] }))
  await page.route('**/api/v1/approvals**', async (route: Route) => {
    const request = route.request()
    const url = new URL(request.url())
    if (url.pathname.endsWith('/withdraw') && request.method() === 'POST') {
      if (url.pathname.includes('/10/withdraw')) withdrawnRegistration = true
      await route.fulfill({ json: {} })
      return
    }
    if (url.pathname.endsWith('/approvals') && request.method() === 'GET') {
      approvalHeaders.push(request.headers()['x-project-id'])
      if (url.searchParams.get('kind') === 'DOMAIN_REGISTRATION') {
        await route.fulfill({
          json: {
            items: [
              approvalRow({
                id: 10,
                kind: 'DOMAIN_REGISTRATION',
                target_scope: 'PLATFORM',
                target_project_id: null,
                status: withdrawnRegistration ? 'WITHDRAWN' : 'PENDING',
                detail_summary: { domain_code: 'ask-data', domain_name: '问数', stages: ['DEV', 'QA'] },
              }),
              approvalRow({
                id: 11,
                kind: 'DOMAIN_REGISTRATION',
                target_scope: 'PLATFORM',
                target_project_id: null,
                status: 'WITHDRAWN',
                detail_summary: { domain_code: 'ask-ops', domain_name: '问维', stages: ['QA'] },
              }),
            ],
          },
        })
        return
      }
      await route.fulfill({
        json: {
          items: [
            approvalRow({ id: 1, kind: 'JOIN_PROJECT', target_project_id: 101, status: 'PENDING' }),
            approvalRow({ id: 2, kind: 'JOIN_PROJECT', target_project_id: 102, status: 'WITHDRAWN' }),
            approvalRow({ id: 3, kind: 'DOMAIN_REGISTRATION', target_scope: 'PLATFORM', target_project_id: null, status: 'REJECTED' }),
            approvalRow({ id: 4, kind: 'JOIN_PROJECT', target_project_id: null, status: 'REJECTED' }),
          ],
        },
      })
      return
    }
    await route.fulfill({ json: { items: [], total: 0 } })
  })

  await page.goto('/onboarding')
  await expect(page.getByText('我的申请记录')).toBeVisible()
  await expect(page.getByText('2 待审批')).toBeVisible()
  await expect(page.getByText('新项目 ask-data')).toBeVisible()
  await expect(page.getByText('新项目 ask-ops')).toBeVisible()
  await expect(page.getByText('已撤销').first()).toBeVisible()
  await expect(page.locator('body')).not.toContainText('#null')
  await expect(page.locator('body')).not.toContainText('WITHDRAWN')

  // R1-D01：Onboarding / 全局审批请求不得携带陈旧 X-Project-Id。
  expect(approvalHeaders.length).toBeGreaterThan(0)
  expect(approvalHeaders.every((value) => value === undefined)).toBe(true)

  const cancelButtons = page.getByRole('button', { name: '撤销', exact: true })
  await expect(cancelButtons).toHaveCount(2)
  await cancelButtons.nth(1).click()
  await expect(page.getByText('1 待审批')).toBeVisible()
  await expect(page.getByText('新项目 ask-data')).toBeVisible()
})

test('R1-A32 失败聚类去任务视图携带 triage_* 过滤条件', async ({ page }) => {
  await seedAuth(page, { username: 'admin', password: 'admin123' }, 'ask-bill-dev')
  await page.route('**/api/v1/stats/batch-failures**', (route) =>
    route.fulfill({
      json: {
        generated_at: '2026-12-12T15:00:00',
        range: '30d',
        environment_id: null,
        issue_types: [],
        summary: {
          failures: 6,
          cases: 6,
          tasks: 1,
          failure_rate: 12,
          pending: 6,
          unassigned: 2,
          recurring: 0,
          mttr_hours: 1,
          deltas: { failures: 0, cases: 0, tasks: 0, failure_rate: 0, pending: 0, recurring: 0 },
        },
        new_vs_recurring: { new: 6, recurring: 0 },
        trend: [],
        composition: [{ issue_type: 'SYSTEM', count: 6, ratio: 1 }],
        clusters: [
          {
            id: 'SYSTEM|支付|HTTP504',
            issue_type: 'SYSTEM',
            tag: '支付',
            title: '系统问题 · 支付',
            signature: 'HTTP 504',
            error_code: 'HTTP 504',
            failures: 6,
            cases: 6,
            tasks: 1,
            open: 6,
            unassigned: 2,
            owners: ['王强'],
            trend: [],
            trend_pct: 0,
            first_seen: '2026-12-10T09:00:00',
            last_seen: '2026-12-12T14:00:00',
            samples: [
              {
                execution_id: 1,
                case_id: 11,
                case_code: 'CASE-11',
                case_name: '支付用例',
                task_id: 101,
                task_code: 'TASK-101',
                task_name: '支付回归',
                owner: '王强',
                failures: 2,
                last_failed_at: '2026-12-12T14:00:00',
                stage: 'UNASSIGNED',
              },
            ],
          },
        ],
        tasks: [],
        owners: [],
        environments: [],
      },
    }),
  )
  await page.route('**/api/v1/tasks/101**', (route) =>
    route.fulfill({
      json: {
        id: 101,
        code: 'TASK-101',
        name: '支付回归',
        status: 'COMPLETED',
        total_cases: 6,
        finished_cases: 6,
        pass_count: 0,
        fail_count: 6,
        error_count: 0,
        max_turns_count: 0,
      },
    }),
  )
  await page.goto('/p/ask-bill-dev/dashboard')
  await page.getByRole('button', { name: '失败聚合' }).click()
  await expect(page.getByText('系统问题 · 支付').first()).toBeVisible()
  await page.getByText('系统问题 · 支付').first().click()
  await expect(page.getByRole('button', { name: '去任务视图' })).toBeVisible()
  await page.getByRole('button', { name: '去任务视图' }).click()
  await page.waitForURL(/\/tasks\/101/)
  const url = new URL(page.url())
  expect(url.searchParams.get('tab')).toBe('processing')
  expect(url.searchParams.get('triage_issue_type')).toBe('SYSTEM')
  expect(url.searchParams.get('triage_error_code')).toBe('HTTP 504')
  expect(url.searchParams.get('triage_tag')).toBe('支付')
  expect(url.searchParams.has('issue_type')).toBe(false)
})

test('R1-A44 用例视图设置抽屉按 Esc 关闭且不拦截后续点击', async ({ page }) => {
  await seedAuth(page, { username: 'admin', password: 'admin123' }, 'ask-bill-dev')
  await page.goto('/p/ask-bill-dev/cases')
  await expect(page.getByRole('heading', { name: '用例资产' })).toBeVisible()
  await page.getByRole('button', { name: '视图设置', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: '视图设置' })
  await expect(dialog).toBeVisible()
  await expect(dialog).toHaveAttribute('aria-modal', 'true')
  await page.keyboard.press('Escape')
  await expect(dialog).toBeHidden()
  await expect(page.locator('.case-drawer-backdrop')).toHaveCount(0)
  // 抽屉关闭后页面按钮恢复可点击（不再被遮罩层拦截）。
  await page.getByRole('button', { name: '回收站', exact: true }).click()
  await expect(page.getByText('用例回收站')).toBeVisible()
})

test('R1-A35 个人中心收件箱消费 deep_link 与 approval.* 回退跳转 /approvals', async ({ page }) => {
  await seedAuth(page, { username: 'admin', password: 'admin123' }, 'ask-bill-dev')
  const inboxItem = {
    id: 501,
    event_id: 1,
    delivery_kind: 'INBOX',
    status: 'SENT',
    channel_id: null,
    title: '待办审批：资产发布',
    message: '有一条审批等待处理',
    level: 'info',
    category: 'APPROVAL',
    event_type: 'approval.pending',
    project_id: 1,
    project_code: 'ask-bill-dev',
    domain_id: 1,
    resource_type: 'approval',
    resource_id: '10888',
    actor_username: 'alice',
    agent_hint: null,
    payload: { deep_link: '/approvals?id=10888', approval_id: 10888 },
    sent_at: '2026-12-12T10:00:00',
    http_status: null,
    error_message: null,
    attempts: 0,
    created_at: '2026-12-12T10:00:00',
  }
  await page.route(/\/api\/v1\/notifications(\?.*)?$/, async (route) => {
    if (route.request().method() === 'GET') {
      await route.fulfill({
        json: {
          items: [inboxItem],
          unread_count: 1,
          since_id: null,
          total: 1,
          page: 1,
          page_size: 20,
        },
      })
      return
    }
    await route.fulfill({ json: {} })
  })
  await page.route('**/api/v1/notifications/*/read', (route) =>
    route.fulfill({ json: { ok: true, unread_count: 0 } }),
  )
  await page.route('**/api/v1/approvals/10888', (route) =>
    route.fulfill({
      json: {
        id: 10888,
        kind: 'ASSET_PUBLISH',
        category: 'ASSET',
        status: 'PENDING',
        title: '资产发布',
        summary: '资产发布审批',
        allowed_actions: [],
        payload: {},
        timeline: [],
        evidence_trace: null,
      },
    }),
  )
  await page.route(/\/api\/v1\/approvals(\?.*)?$/, (route) =>
    route.fulfill({ json: { items: [], total: 0, page: 1, page_size: 20 } }),
  )
  await page.route('**/api/v1/approvals/summary', (route) =>
    route.fulfill({
      json: {
        incoming_total: 1,
        outgoing_pending: 0,
        by_category: {},
        by_kind: {},
      },
    }),
  )

  await page.goto('/me')
  await expect(page.getByText('待办审批：资产发布')).toBeVisible()
  await page.getByText('待办审批：资产发布').click()
  await expect(page).toHaveURL(/\/approvals\?id=10888/)
})
