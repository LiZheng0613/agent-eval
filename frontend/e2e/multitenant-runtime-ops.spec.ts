import { expect, test, type APIRequestContext } from '@playwright/test'
import { defaultWorkbenchConfig } from '../src/utils/caseWorkbench'
import {
  DEMO,
  MultiTenantFixture,
  NetworkRecorder,
  createFixture,
  type TempDomain,
  type TempEnvironment,
  type TempProject,
  type TempUser,
} from './helpers/multitenant'

/**
 * E2E-08 / E2E-09 / E2E-10 / E2E-12: notifications/WS/PAT/channel masking,
 * real Worker task execution/abort/retry/trace isolation, workbench facets /
 * nested drawer keyboard / cluster-trace roundtrip, environment credential
 * masks, body_template business fields and outbound URL guard.
 */

let fx: MultiTenantFixture
let legacyEnv: TempEnvironment

// E2E-08
let notifDomain: TempDomain
let notifDev: TempProject
let notifQa: TempProject
let notifUser: TempUser
let notifProjectC: TempProject
let notifCUser: TempUser

// E2E-09 / E2E-10
let runDomain: TempDomain
let runDev: TempProject
let runUser: TempUser
let runEnv: TempEnvironment
let casePassId: number
let caseFailId: number
let failingTaskId: number
let failingExecId: number
let workbenchFieldKey: string

// E2E-12
let envDomain: TempDomain
let envDev: TempProject
let envQa: TempProject
let envRunner: TempUser
let envSharedId: number
let envBusinessId: number
let envPersonalId: number
const APP_SECRET = 'E2E-APP-SECRET-9f3a1c'

function envSpec(fx: MultiTenantFixture, suffix: string, extra: Record<string, unknown> = {}) {
  return {
    code: `E2E-MT-${fx.runId}-${suffix}`.toUpperCase(),
    name: `${fx.prefix}env_${suffix}`,
    base_url: 'http://127.0.0.1:8002',
    health_path: '/health',
    api_method: 'POST',
    api_path: '/api/v1/chat',
    headers_template: {},
    body_template: { query: '{{query}}', session_id: '{{session_id}}' },
    is_stream: false,
    extractors: {
      final_answer: '$.data.answer',
      session_id: '$.data.session_id',
    },
    timeout_seconds: 30,
    verify_ssl: false,
    ...extra,
  }
}

async function waitTaskTerminal(
  api: MultiTenantFixture,
  token: string,
  projectId: number,
  taskId: number,
  timeoutMs = 45_000,
): Promise<any> {
  const deadline = Date.now() + timeoutMs
  let last: any = null
  while (Date.now() < deadline) {
    const res = await api.request('GET', `/tasks/${taskId}`, { token, projectId })
    if (res.ok) {
      last = res.data
      if (['COMPLETED', 'FAILED', 'ABORTED'].includes(String(res.data.status))) return res.data
    }
    await new Promise((resolve) => setTimeout(resolve, 500))
  }
  throw new Error(`Task ${taskId} did not reach terminal state in ${timeoutMs}ms: ${JSON.stringify(last)}`)
}

async function listTaskExecutions(
  api: MultiTenantFixture,
  token: string,
  projectId: number,
  taskId: number,
): Promise<any[]> {
  const res = api.expectOk(
    await api.request('GET', `/tasks/${taskId}/executions?page_size=100`, { token, projectId }),
    'list task executions',
  )
  return Array.isArray(res.data) ? res.data : res.data.items ?? []
}

test.describe.serial('多租户运行时：通知/任务执行/工作台交互/环境凭证隔离', () => {
  test.beforeAll(async () => {
    fx = await createFixture()
    const admin = await fx.adminToken()

    // ---------------- E2E-08 data ----------------
    notifDomain = await fx.createDomain('notif')
    notifDev = notifDomain.devProject
    notifQa = notifDomain.qaProject
    const notifDomainC = await fx.createDomain('notifc')
    notifProjectC = notifDomainC.devProject
    notifUser = await fx.createUser('notifier', { displayName: `${fx.prefix}notifier` })
    notifCUser = await fx.createUser('notifc', { displayName: `${fx.prefix}notifc` })
    for (const project of [notifDev, notifQa, notifProjectC]) {
      await fx.addProjectMember(project.id, notifUser.id, 'PROJECT_OWNER')
    }
    // Applicants generate approval.pending notifications for notifier in projects A/B/C.
    const applicants = [
      ['applA', notifDev],
      ['applB', notifQa],
      ['applC', notifProjectC],
    ] as const
    const viewerRoleId = await fx.roleId('PROJECT_VIEWER')
    for (const [suffix, project] of applicants) {
      const applicant = await fx.createUser(suffix)
      const applicantToken = await fx.login(applicant.username, applicant.password, true)
      fx.expectOk(
        await fx.request('POST', '/approvals', {
          token: applicantToken,
          data: {
            kind: 'JOIN_PROJECT',
            project_id: project.id,
            requested_role_id: viewerRoleId,
            note: `${fx.prefix} notification probe ${suffix}`,
          },
        }),
        `submit probe join ${suffix}`,
      )
    }
    // Wait until inbox actually contains events for A/B/C.
    const notifToken = await fx.login(notifUser.username, notifUser.password, true)
    const deadline = Date.now() + 20_000
    let lastProjects: number[] = []
    while (Date.now() < deadline) {
      const inbox = await fx.request('GET', '/notifications?page_size=50', { token: notifToken })
      if (inbox.ok) {
        lastProjects = (inbox.data.items as any[])
          .map((item) => Number(item.project_id))
          .filter((id) => Number.isFinite(id))
        if (
          lastProjects.includes(notifDev.id) &&
          lastProjects.includes(notifQa.id) &&
          lastProjects.includes(notifProjectC.id)
        ) {
          break
        }
      }
      await new Promise((resolve) => setTimeout(resolve, 300))
    }
    expect(
      lastProjects,
      'approval.pending notifications should exist for A/B/C projects',
    ).toEqual(expect.arrayContaining([notifDev.id, notifQa.id, notifProjectC.id]))

    // ---------------- E2E-09 / E2E-10 data ----------------
    runDomain = await fx.createDomain('run')
    runDev = runDomain.devProject
    runUser = await fx.createUser('runowner', { displayName: `${fx.prefix}runowner` })
    await fx.addProjectMember(runDev.id, runUser.id, 'PROJECT_OWNER')
    const runToken = await fx.login(runUser.username, runUser.password, true)
    runEnv = await fx.createEnvironment(runToken, runDev.id, envSpec(fx, 'RUNENV'))
    const passCase = fx.expectOk(
      await fx.request('POST', '/cases', {
        token: runToken,
        projectId: runDev.id,
        data: {
          code: `E2E-MT-${fx.runId.toUpperCase()}-PASS`,
          name: `${fx.prefix}pass case`,
          description: 'real task pass case',
          case_type: 'SINGLE',
          status: 'ACTIVE',
          priority: 'P1',
          tags: ['e2e_tag'],
          environment_id: runEnv.id,
          query: '帮我查一下 13800138000 本月账单总额',
          expected_answer: '268.50',
          grading_mode: 'LEGACY',
          expected_rules: { must_contain: ['268.5'] },
        },
      }),
      'create pass case',
    )
    casePassId = Number(passCase.data.id)
    const failCase = fx.expectOk(
      await fx.request('POST', '/cases', {
        token: runToken,
        projectId: runDev.id,
        data: {
          code: `E2E-MT-${fx.runId.toUpperCase()}-FAIL`,
          name: `${fx.prefix}fail case`,
          description: 'real task failing case for triage/trace',
          case_type: 'SINGLE',
          status: 'ACTIVE',
          priority: 'P1',
          tags: ['e2e_tag'],
          environment_id: runEnv.id,
          query: '帮我查一下 13800138000 本月账单总额',
          expected_answer: '完全不可能匹配的答案XYZ-999999',
          grading_mode: 'LEGACY',
          expected_rules: { must_contain: ['完全不可能匹配的答案XYZ-999999'] },
        },
      }),
      'create fail case',
    )
    caseFailId = Number(failCase.data.id)
    workbenchFieldKey = `e2e_cf_${fx.runId.slice(0, 10)}`
    fx.expectOk(
      await fx.request('POST', '/cases/fields', {
        token: runToken,
        projectId: runDev.id,
        data: {
          key: workbenchFieldKey,
          label: `${fx.prefix}自定义字段`,
          field_type: 'TEXT',
          applies_to: 'ALL',
          show_in_list: true,
        },
      }),
      'create workbench custom field',
    )
    // Real Worker task used by cluster/Trace roundtrip (failing execution).
    const failTask = fx.expectOk(
      await fx.request('POST', '/tasks', {
        token: runToken,
        projectId: runDev.id,
        data: {
          name: `${fx.prefix}failing cluster task`,
          environment_id: runEnv.id,
          case_scope: 'SELECTED',
          case_ids: [caseFailId],
          concurrency: 1,
          qps_limit: 20,
          auto_start: true,
        },
      }),
      'create failing task',
    )
    failingTaskId = Number(failTask.data.id)
    await waitTaskTerminal(fx, runToken, runDev.id, failingTaskId, 60_000)
    const failExecs = await listTaskExecutions(fx, runToken, runDev.id, failingTaskId)
    expect(failExecs.length, 'failing task should have execution').toBeGreaterThan(0)
    failingExecId = Number(failExecs[0].id ?? failExecs[0].execution_id)

    // ---------------- E2E-12 data ----------------
    envDomain = await fx.createDomain('envcred')
    envDev = envDomain.devProject
    envQa = envDomain.qaProject
    envRunner = await fx.createUser('envrunner', { displayName: `${fx.prefix}envrunner` })
    await fx.addProjectMember(envDev.id, envRunner.id, 'PROJECT_RUNNER')
    await fx.addProjectMember(envQa.id, envRunner.id, 'PROJECT_RUNNER')
    const secretBody = {
      query: '{{query}}',
      app_secret: APP_SECRET,
      key: 'order_status',
      sig: 'biz-sig-123',
      email: 'ops@example.com',
      phone: '13800000000',
    }
    const sharedEnv = fx.expectOk(
      await fx.request('POST', '/environments', {
        token: admin,
        projectId: envDev.id,
        data: envSpec(fx, 'SHAREDCRED', {
          visibility: 'SHARED',
          body_template: secretBody,
        }),
      }),
      'create shared DEV env with secret body_template',
    )
    envSharedId = Number(sharedEnv.data.id)
    const businessEnv = fx.expectOk(
      await fx.request('POST', '/environments', {
        token: admin,
        projectId: envDev.id,
        data: envSpec(fx, 'BUSINESS', {
          visibility: 'SHARED',
          body_template: {
            query: '{{query}}',
            key: 'order_status',
            sig: 'biz-sig-123',
            email: 'ops@example.com',
            phone: '13800000000',
          },
        }),
      }),
      'create business-only shared DEV env',
    )
    envBusinessId = Number(businessEnv.data.id)
    const personalEnv = fx.expectOk(
      await fx.request('POST', '/environments', {
        token: admin,
        projectId: envQa.id,
        data: envSpec(fx, 'PERSONAL', {
          visibility: 'PERSONAL',
          body_template: secretBody,
        }),
      }),
      'create personal QA env',
    )
    envPersonalId = Number(personalEnv.data.id)
  }, 180_000)

  test.afterAll(async () => {
    await fx?.cleanupAll()
  })

  test('E2E-08 通知/PAT 白名单、WS 登录态与通知通道 URL 脱敏', async ({ browser }) => {
    const notifToken = await fx.login(notifUser.username, notifUser.password, true)
    const userPat = await fx.createUserToken(notifToken, {
      name: `${fx.prefix}user-pat`,
      scopes: [
        'project:read',
        'case:read',
        'notification:read',
        'notification:subscribe_self',
      ],
      scope_type: 'USER',
      allowed_project_ids: [notifDev.id, notifQa.id],
    })
    const projectPat = await fx.createProjectToken(notifToken, notifDev.id, {
      name: `${fx.prefix}project-pat`,
      scopes: ['project:read', 'case:read', 'notification:read'],
    })

    // USER PAT whitelist [A,B] bound to header A still sees A and B notifications, not C (A1-03).
    const inbox = fx.expectOk(
      await fx.request('GET', '/notifications?page_size=50', {
        token: userPat.token,
        projectId: notifDev.id,
      }),
      'USER PAT inbox bound to A',
    )
    const projects = new Set(
      (inbox.data.items as any[]).map((item) => Number(item.project_id)),
    )
    expect(projects.has(notifDev.id), 'bound project A visible').toBe(true)
    expect(projects.has(notifQa.id), 'whitelisted project B must remain visible').toBe(true)
    expect(projects.has(notifProjectC.id), 'non-whitelisted project C must stay hidden').toBe(false)
    const unreadTotal = Number(inbox.data.unread_count)
    expect(unreadTotal).toBeGreaterThan(0)

    // Deliveries for USER PAT include A/B but never C.
    const deliveries = fx.expectOk(
      await fx.request('GET', '/notifications/deliveries?delivery_kind=INBOX&page_size=50', {
        token: userPat.token,
        projectId: notifDev.id,
      }),
      'USER PAT deliveries',
    )
    const deliveryProjects = new Set(
      (deliveries.data.items as any[]).map((item) => Number(item.project_id)),
    )
    expect(deliveryProjects.has(notifDev.id)).toBe(true)
    expect(deliveryProjects.has(notifQa.id)).toBe(true)
    expect(deliveryProjects.has(notifProjectC.id)).toBe(false)

    // Mark a B delivery read while bound to A -> must succeed (A1-03 regression).
    const bDelivery = (inbox.data.items as any[]).find(
      (item) => Number(item.project_id) === notifQa.id,
    )
    expect(bDelivery, 'project B delivery should exist').toBeTruthy()
    const readB = await fx.request('POST', `/notifications/${bDelivery.id}/read`, {
      token: userPat.token,
      projectId: notifDev.id,
    })
    fx.expectOk(readB, 'mark B notification read with USER PAT bound to A')

    // read-all clears allowed A/B unread but leaves C unread for the JWT user.
    const readAll = fx.expectOk(
      await fx.request('POST', '/notifications/read-all', {
        token: userPat.token,
        projectId: notifDev.id,
      }),
      'USER PAT read-all',
    )
    expect(Number(readAll.data.unread_count)).toBe(0)
    const fullInbox = fx.expectOk(
      await fx.request('GET', '/notifications?page_size=50', { token: notifToken }),
    )
    const cUnread = (fullInbox.data.items as any[]).filter(
      (item) => Number(item.project_id) === notifProjectC.id && !item.read_at,
    )
    expect(cUnread.length, 'C unread must not be cleared by USER PAT read-all').toBeGreaterThan(0)

    // Non-whitelisted C as explicit project context is denied.
    const forbiddenC = await fx.request('GET', '/notifications?page_size=50', {
      token: userPat.token,
      projectId: notifProjectC.id,
    })
    fx.expectDenied(forbiddenC, [403, 404])
    // /workspaces/my sees A+B (not C) with USER PAT bound to A.
    const my = fx.expectOk(
      await fx.request('GET', '/workspaces/my', {
        token: userPat.token,
        projectId: notifDev.id,
      }),
    )
    const myCodes = (my.data.domains as any[]).flatMap((d) =>
      (d.projects as any[]).map((p) => p.code),
    )
    expect(myCodes).toEqual(expect.arrayContaining([notifDev.code, notifQa.code]))
    expect(myCodes).not.toContain(notifProjectC.code)

    // PROJECT PAT locked to A cannot access notifications cross-project B (403).
    const projInbox = fx.expectOk(
      await fx.request('GET', '/notifications?page_size=50', {
        token: projectPat.token,
        projectId: notifDev.id,
      }),
    )
    const projProjects = new Set(
      (projInbox.data.items as any[]).map((item) => Number(item.project_id)),
    )
    expect(projProjects.has(notifDev.id)).toBe(true)
    expect(projProjects.has(notifQa.id)).toBe(false)
    const projCross = await fx.request('GET', '/cases?page_size=1', {
      token: projectPat.token,
      projectId: notifQa.id,
    })
    fx.expectDenied(projCross, [403, 404])

    // Browser notification WS establishes; logout returns to login and stops stream.
    const wsCtx = await fx.newContext(browser, notifUser, { projectCode: notifDev.code })
    const wsPage = wsCtx.page
    const wsPromise = wsPage.waitForEvent('websocket', {
      predicate: (ws) => ws.url().includes('/ws/'),
      timeout: 20_000,
    })
    await wsPage.goto(`/p/${notifDev.code}/dashboard`)
    const socket = await wsPromise
    expect(socket.url()).toMatch(/\/ws\//)
    const ticketReqs: string[] = []
    wsPage.on('request', (req) => {
      if (req.url().includes('/auth/ws-ticket')) ticketReqs.push(req.url())
    })
    await wsPage.getByRole('button', { name: /notifier/ }).last().click()
    await wsPage.getByRole('menuitem', { name: '退出登录' }).click()
    await expect(wsPage).toHaveURL(/\/login/)
    await wsPage.waitForTimeout(1500)
    expect(ticketReqs, 'after logout no ws-ticket reconnect loop').toEqual([])

    // Notification channel URL masking matrix + PATCH masked URL keeps ciphertext.
    const channelToken = await fx.login(notifUser.username, notifUser.password, true)
    const channels = [
      { name: `${fx.prefix}ch_matrix`, url: 'https://93.184.216.34/hooks;token=SECRET123;foo=bar', secret: 'SECRET123' },
      { name: `${fx.prefix}ch_encoded`, url: 'https://93.184.216.34/cb%3Btoken%3DSECRET456', secret: 'SECRET456' },
    ]
    for (const item of channels) {
      const created = fx.expectOk(
        await fx.request('POST', '/notifications/channels', {
          token: channelToken,
data: {
            name: item.name,
            channel_type: 'GENERIC_WEBHOOK',
            config: { url: item.url },
          },
        }),
        `create channel ${item.name}`,
      )
      const channelId = Number(created.data.id)
      const maskedUrl = String(created.data.config.url)
      expect(maskedUrl).toContain('***')
      expect(maskedUrl).not.toContain(item.secret)
      expect(JSON.stringify(created.data)).not.toContain(item.secret)
      if (item.name.endsWith('matrix')) expect(maskedUrl).toContain('foo=bar')

      const listed = fx.expectOk(
        await fx.request('GET', '/notifications/channels', { token: channelToken }),
      )
      const row = (listed.data as any[]).find((c) => Number(c.id) === channelId)
      expect(row.config.url).toBe(maskedUrl)
      expect(JSON.stringify(listed.data)).not.toContain(item.secret)

      // PATCH back the masked URL must not erase ciphertext or leak plaintext.
      const patched = fx.expectOk(
        await fx.request('PATCH', `/notifications/channels/${channelId}`, {
          token: channelToken,
          data: { name: `${item.name}_patched`, config: { url: maskedUrl } },
        }),
        `patch channel ${item.name}`,
      )
      expect(patched.data.config.url).toBe(maskedUrl)
      expect(JSON.stringify(patched.data)).not.toContain(item.secret)
      const listedAgain = fx.expectOk(
        await fx.request('GET', '/notifications/channels', { token: channelToken }),
      )
      const rowAgain = (listedAgain.data as any[]).find((c) => Number(c.id) === channelId)
      expect(rowAgain.config.url).toBe(maskedUrl)
    }
    // Userinfo password URL is rejected by the outbound URL guard (clear error, no echo).
    const userinfoAttempt = await fx.request('POST', '/notifications/channels', {
      token: channelToken,
      data: {
        name: `${fx.prefix}ch_userinfo`,
        channel_type: 'GENERIC_WEBHOOK',
        config: { url: 'https://user:pw-USERINFO-SECRET@93.184.216.34/cb' },
      },
    })
    expect(userinfoAttempt.status).toBe(422)
    expect(userinfoAttempt.text).not.toContain('pw-USERINFO-SECRET')
  })

  test('E2E-09 真实 Worker 任务执行/失败重跑/终止收敛与跨项目 Trace 隔离', async ({
    browser,
  }) => {
    const runToken = await fx.login(runUser.username, runUser.password, true)
    const taskName = `${fx.prefix}ui task`

    // Create & start batch task through the real UI.
    const ctx = await fx.newContext(browser, runUser, { projectCode: runDev.code })
    const page = ctx.page
    await page.goto(`/p/${runDev.code}/tasks`)
    await expect(page.getByRole('heading', { name: '批量任务管理' })).toBeVisible()
    await page.getByRole('button', { name: '新建批量任务' }).click()
    const modal = page.locator('[role="dialog"]').filter({ hasText: '新建批量任务' })
    await expect(modal).toBeVisible()
    await modal.getByPlaceholder('例如：账单回归 2026-11').fill(taskName)
    await modal.locator('select').first().selectOption(String(runEnv.id))
    await modal.getByText(/全部启用用例/).first().click()
    const createButton = modal.getByRole('button', { name: /创建并执行（\d+ 条）/ })
    await expect(createButton).toBeVisible()
    await createButton.click()
    await expect(page.getByText(/已创建，共 \d+ 条用例/)).toBeVisible()

    const tasksRes = fx.expectOk(
      await fx.request('GET', `/tasks?keyword=${encodeURIComponent(taskName)}&page_size=100`, {
        token: runToken,
        projectId: runDev.id,
      }),
    )
    const createdTask = (tasksRes.data.items as any[]).find((t) => t.name === taskName)
    expect(createdTask, 'UI-created task should exist').toBeTruthy()
    const taskId = Number(createdTask.id)
    const terminal = await waitTaskTerminal(fx, runToken, runDev.id, taskId, 60_000)
    expect(['COMPLETED', 'FAILED']).toContain(terminal.status)
    const executions = await listTaskExecutions(fx, runToken, runDev.id, taskId)
    expect(executions.length).toBeGreaterThanOrEqual(2)
    const statuses = executions.map((e) => String(e.status))
    expect(statuses).toContain('FAIL')
    const passExec = executions.find((e) => Number(e.case_id) === casePassId) ?? executions[0]
    const passExecId = Number(passExec.id)

    // Open task detail UI and click execution row to enter real Trace view.
    await page.goto(`/p/${runDev.code}/tasks/${taskId}`)
    await expect(page.getByRole('heading', { name: taskName })).toBeVisible()
    const execRow = page.locator(`tr[data-execution-id="${passExecId}"]`)
    await expect(execRow).toBeVisible({ timeout: 20_000 })
    await execRow.click()
    await expect(page).toHaveURL(new RegExp(`/p/${runDev.code}/traces/${passExecId}`))
    await expect(page.getByText(`执行 #${passExecId}`).first()).toBeVisible()
    await expect(page.getByText(/E2E-MT-.*-PASS/).first()).toBeVisible()

    // Retry failed cases -> converges without stuck state.
    const retryRes = await fx.request('POST', `/tasks/${taskId}/retry-failed`, {
      token: runToken,
      projectId: runDev.id,
    })
    expect([200, 201, 202]).toContain(retryRes.status)
    const afterRetry = await waitTaskTerminal(fx, runToken, runDev.id, taskId, 60_000)
    expect(['COMPLETED', 'FAILED', 'ABORTED']).toContain(afterRetry.status)
    expect(['RUNNING', 'ABORTING']).not.toContain(String(afterRetry.control_state ?? ''))

    // Slow real execution aborted through API -> converges, no hang.
    const slowCase = fx.expectOk(
      await fx.request('POST', '/cases', {
        token: runToken,
        projectId: runDev.id,
        data: {
          code: `E2E-MT-${fx.runId.toUpperCase()}-SLOW`,
          name: `${fx.prefix}slow case`,
          case_type: 'SINGLE',
          status: 'ACTIVE',
          priority: 'P2',
          environment_id: runEnv.id,
          query: '模拟慢响应 帮我查一下 13800138000 本月账单总额',
          expected_answer: '268.50',
        },
      }),
      'create slow case',
    )
    const slowTask = fx.expectOk(
      await fx.request('POST', '/tasks', {
        token: runToken,
        projectId: runDev.id,
        data: {
          name: `${fx.prefix}slow abort task`,
          environment_id: runEnv.id,
          case_scope: 'SELECTED',
          case_ids: [Number(slowCase.data.id)],
          concurrency: 1,
          qps_limit: 10,
          auto_start: true,
        },
      }),
      'create slow task',
    )
    const slowTaskId = Number(slowTask.data.id)
    // Wait until task is running/started (or already terminal).
    const startDeadline = Date.now() + 15_000
    while (Date.now() < startDeadline) {
      const detail = await fx.request('GET', `/tasks/${slowTaskId}`, {
        token: runToken,
        projectId: runDev.id,
      })
      if (
        detail.ok &&
        (['RUNNING', 'PENDING'].includes(String(detail.data.status)) ||
          String(detail.data.control_state) === 'RUNNING')
      ) {
        break
      }
      if (detail.ok && ['COMPLETED', 'FAILED', 'ABORTED'].includes(String(detail.data.status))) {
        break
      }
      await new Promise((resolve) => setTimeout(resolve, 150))
    }
    const abortRes = await fx.request('POST', `/tasks/${slowTaskId}/abort`, {
      token: runToken,
      projectId: runDev.id,
    })
    expect([200, 202]).toContain(abortRes.status)
    const slowFinal = await waitTaskTerminal(fx, runToken, runDev.id, slowTaskId, 25_000)
    expect(['ABORTED', 'COMPLETED', 'FAILED']).toContain(slowFinal.status)
    expect(['RUNNING', 'ABORTING']).not.toContain(String(slowFinal.control_state ?? ''))

    // Another-project user cannot access this project's task or Trace (403/404).
    const otherDomain = await fx.createDomain('runother')
    const otherUser = await fx.createUser('other')
    await fx.addProjectMember(otherDomain.devProject.id, otherUser.id, 'PROJECT_OWNER')
    const otherToken = await fx.login(otherUser.username, otherUser.password, true)
    const crossHeader = await fx.request('GET', `/tasks/${taskId}`, {
      token: otherToken,
      projectId: runDev.id,
    })
    fx.expectDenied(crossHeader, [403])
    const crossTask = await fx.request('GET', `/tasks/${taskId}`, {
      token: otherToken,
      projectId: otherDomain.devProject.id,
    })
    fx.expectDenied(crossTask, [403, 404])
    const crossTrace = await fx.request('GET', `/executions/${passExecId}`, {
      token: otherToken,
      projectId: otherDomain.devProject.id,
    })
    fx.expectDenied(crossTrace, [403, 404])
  })

  test('E2E-10a 空值分面桶高亮/取消与嵌套抽屉 Tab/Esc 层级', async ({ browser }) => {
    const runToken = await fx.login(runUser.username, runUser.password, true)
    const ctx = await fx.newContext(browser, runUser, { projectCode: runDev.code })
    const page = ctx.page

    // Create personal saved views with explorer visible for owner and custom field facets.
    const ownerView = fx.expectOk(
      await fx.request('POST', '/cases/views', {
        token: runToken,
        projectId: runDev.id,
        data: {
          name: `${fx.prefix}owner facet view`,
          scope: 'PERSONAL',
          config: {
            ...defaultWorkbenchConfig(),
            explorer: { visible: true, facetField: 'owner', showTags: false },
          },
        },
      }),
      'create owner facet view',
    )
    fx.expectOk(
      await fx.request('PUT', '/cases/views/default', {
        token: runToken,
        projectId: runDev.id,
        data: { view_id: Number(ownerView.data.id) },
      }),
      'set owner facet view default',
    )
    await page.goto(`/p/${runDev.code}/cases`)
    await expect(page.getByRole('heading', { name: '用例资产' })).toBeVisible()
    const ownerEmptyRow = page.locator('.case-explorer-row').filter({ hasText: /未分配/ }).first()
    await expect(ownerEmptyRow).toBeVisible({ timeout: 20_000 })
    await ownerEmptyRow.click()
    await expect(ownerEmptyRow).toHaveClass(/is-active/)
    await ownerEmptyRow.click()
    await expect(page.locator('.case-explorer-row').filter({ hasText: '全部用例' })).toHaveClass(
      /is-active/,
    )
    await expect(ownerEmptyRow).not.toHaveClass(/is-active/)

    // Custom field "未设置" bucket: active and toggle back off (A5-02).
    const customView = fx.expectOk(
      await fx.request('POST', '/cases/views', {
        token: runToken,
        projectId: runDev.id,
        data: {
          name: `${fx.prefix}custom facet view`,
          scope: 'PERSONAL',
          config: {
            ...defaultWorkbenchConfig(),
            explorer: {
              visible: true,
              facetField: `custom:${workbenchFieldKey}`,
              showTags: false,
            },
          },
        },
      }),
      'create custom facet view',
    )
    fx.expectOk(
      await fx.request('PUT', '/cases/views/default', {
        token: runToken,
        projectId: runDev.id,
        data: { view_id: Number(customView.data.id) },
      }),
      'set custom facet view default',
    )
    await page.reload()
    const customEmptyRow = page.locator('.case-explorer-row').filter({ hasText: /未设置/ }).first()
    await expect(customEmptyRow).toBeVisible({ timeout: 20_000 })
    await customEmptyRow.click()
    await expect(customEmptyRow).toHaveClass(/is-active/)
    await customEmptyRow.click()
    await expect(page.locator('.case-explorer-row').filter({ hasText: '全部用例' })).toHaveClass(
      /is-active/,
    )
    await expect(customEmptyRow).not.toHaveClass(/is-active/)

    // Restore system default so drawer tests start from normal state.
    await fx.request('PUT', '/cases/views/default', {
      token: runToken,
      projectId: runDev.id,
      data: { view_id: null },
    })
    await page.reload()
    await page.getByRole('button', { name: '视图设置', exact: true }).click()
    const settingsDrawer = page.getByRole('dialog', { name: '视图设置' })
    await expect(settingsDrawer).toBeVisible()
    await settingsDrawer.getByRole('button', { name: /管理字段定义/ }).click()
    const fieldDrawer = page.getByRole('dialog', { name: '自定义字段管理' })
    await expect(fieldDrawer).toBeVisible()
    await expect(fieldDrawer).toHaveAttribute('aria-modal', 'true')
    // Tab cycles inside the topmost field drawer, never escaping to settings drawer.
    for (let i = 0; i < 8; i++) {
      await page.keyboard.press('Tab')
      const inside = await fieldDrawer.evaluate(
        (el) => el.contains(document.activeElement),
      )
      expect(inside, 'Tab focus must stay inside top field drawer').toBe(true)
    }
    // Esc closes only top field drawer, preserving settings drawer.
    await page.keyboard.press('Escape')
    await expect(fieldDrawer).toBeHidden()
    await expect(settingsDrawer).toBeVisible()
    await page.keyboard.press('Escape')
    await expect(settingsDrawer).toBeHidden()
  })

  test('E2E-10b Triage 聚类/清标签清理与 Trace 往返保留/不污染 cluster_*', async ({
    browser,
  }) => {
    const runToken = await fx.login(runUser.username, runUser.password, true)
    const ctx = await fx.newContext(browser, runUser, { projectCode: runDev.code })
    const page = ctx.page

    // 1) URL with cluster_* enters processing view -> banner visible; clearing tag removes cluster_*.
    const clusterQuery = `cluster_tasks=2&cluster_failures=5&cluster_task_ids=${failingTaskId},${failingTaskId + 1}`
    await page.goto(
      `/p/${runDev.code}/tasks/${failingTaskId}?tab=processing&triage_view=table&triage_tag=e2e_tag&${clusterQuery}`,
    )
    await expect(page.getByText(/跨 2 个任务/)).toBeVisible({ timeout: 20_000 })
    const clearTag = page.getByRole('button', { name: '清除标签筛选 e2e_tag' })
    await expect(clearTag).toBeVisible()
    await clearTag.click()
    await expect(page.getByText(/跨 2 个任务/)).toHaveCount(0)
    await expect
      .poll(() => new URL(page.url()).searchParams.has('cluster_tasks'))
      .toBe(false)
    const urlAfterClear = new URL(page.url())
    expect(urlAfterClear.searchParams.has('cluster_failures')).toBe(false)
    expect(urlAfterClear.searchParams.has('cluster_task_ids')).toBe(false)
    expect(urlAfterClear.searchParams.has('triage_tag')).toBe(false)

    // 2) Triage cluster click also clears cluster_* context (A5-04).
    await page.goto(
      `/p/${runDev.code}/tasks/${failingTaskId}?tab=processing&triage_view=clusters&${clusterQuery}`,
    )
    await expect(page.getByRole('heading', { name: '问题聚类' })).toBeVisible({ timeout: 20_000 })
    await expect(page.getByText(/跨 2 个任务/)).toBeVisible()
    const clusterCards = page.locator('button.card').filter({ hasText: /未关闭|已关闭/ })
    const clusterCount = await clusterCards.count()
    expect(clusterCount, 'real failing execution should form at least one triage cluster').toBeGreaterThan(0)
    await clusterCards.first().click()
    await expect(page.getByText(/跨 2 个任务/)).toHaveCount(0)
    await expect
      .poll(() => new URL(page.url()).searchParams.has('cluster_tasks'))
      .toBe(false)

    // 3) Trace roundtrip with cluster_* preserves it via in-app back; reopening without cluster_* does not backfill old cluster.
    const withClusterUrl =
      `/p/${runDev.code}/tasks/${failingTaskId}?tab=processing&triage_view=table&${clusterQuery}`
    await page.goto(withClusterUrl)
    const traceButton = page.getByRole('button', { name: 'Trace', exact: true }).first()
    await expect(traceButton).toBeVisible({ timeout: 20_000 })
    await traceButton.click()
    await expect(page).toHaveURL(/\/traces\//)
    await expect
      .poll(() => new URL(page.url()).searchParams.get('cluster_tasks'))
      .toBe('2')
    await page.getByRole('button', { name: '返回任务视图' }).click()
    await expect(page).toHaveURL(new RegExp(`/tasks/${failingTaskId}`))
    await expect
      .poll(() => new URL(page.url()).searchParams.get('cluster_tasks'))
      .toBe('2')
    expect(new URL(page.url()).searchParams.get('cluster_task_ids')).toContain(
      String(failingTaskId),
    )

    // Reopen task processing without cluster_* then Trace -> back must not backfill stale cluster.
    await page.goto(`/p/${runDev.code}/tasks/${failingTaskId}?tab=processing&triage_view=table`)
    const traceButton2 = page.getByRole('button', { name: 'Trace', exact: true }).first()
    await expect(traceButton2).toBeVisible({ timeout: 20_000 })
    await traceButton2.click()
    await expect(page).toHaveURL(/\/traces\//)
    expect(new URL(page.url()).searchParams.has('cluster_tasks')).toBe(false)
    await page.getByRole('button', { name: '返回任务视图' }).click()
    await expect(page).toHaveURL(new RegExp(`/tasks/${failingTaskId}`))
    const backUrl = new URL(page.url())
    expect(backUrl.searchParams.has('cluster_tasks')).toBe(false)
    expect(backUrl.searchParams.has('cluster_failures')).toBe(false)
    expect(backUrl.searchParams.has('cluster_task_ids')).toBe(false)
  })

  test('E2E-12 环境凭证隔离、body_template 业务字段保留与出站地址守卫', async () => {
    const admin = await fx.adminToken()
    const runnerToken = await fx.login(envRunner.username, envRunner.password, true)
    const descriptor = {
      query: '{{query}}',
      app_secret: '***',
      key: 'order_status',
      sig: 'biz-sig-123',
      email: 'ops@example.com',
      phone: '13800000000',
    }

    // Runner without environment:secret_read views shared env: app_secret masked, business fields kept.
    const shared = fx.expectOk(
      await fx.request('GET', `/environments/${envSharedId}`, {
        token: runnerToken,
        projectId: envDev.id,
      }),
      'runner view shared env',
    )
    expect(shared.data.body_template.app_secret).toBe('***')
    expect(shared.data.body_template.key).toBe('order_status')
    expect(shared.data.body_template.sig).toBe('biz-sig-123')
    expect(shared.data.body_template.email).toBe('ops@example.com')
    expect(shared.data.body_template.phone).toBe('13800000000')
    expect(shared.text).not.toContain(APP_SECRET)

    // Cross-stage domain-templates (from DEV looking at QA): BASE-01 masking + business fields kept.
    const domainTemplates = fx.expectOk(
      await fx.request('GET', '/environments/domain-templates', {
        token: runnerToken,
        projectId: envQa.id,
      }),
      'list cross-stage domain templates',
    )
    const templateRow = (domainTemplates.data as any[]).find((r) => Number(r.id) === envSharedId)
    expect(templateRow, 'shared QA env should appear in domain templates').toBeTruthy()
    expect(templateRow.body_template).toMatchObject(descriptor)
    expect(domainTemplates.text).not.toContain(APP_SECRET)
    // Non-shared PERSONAL env is not exposed as a domain template.
    expect((domainTemplates.data as any[]).some((r) => Number(r.id) === envPersonalId)).toBe(false)

    // Another user cannot access someone else's PERSONAL env (403).
    const personal = await fx.request('GET', `/environments/${envPersonalId}`, {
      token: runnerToken,
      projectId: envQa.id,
    })
    fx.expectDenied(personal, [403])

    // PATCH with masked body_template keeps business fields and does not 403 on baseline update.
    const maskedPatch = fx.expectOk(
      await fx.request('PUT', `/environments/${envSharedId}`, {
        token: runnerToken,
        projectId: envDev.id,
        data: {
          base_url: 'http://127.0.0.1:8002',
          body_template: descriptor,
        },
      }),
      'PATCH shared env with masked body_template on same origin',
    )
    expect(maskedPatch.data.body_template.app_secret).toBe('***')
    expect(maskedPatch.data.body_template.key).toBe('order_status')
    expect(maskedPatch.data.body_template.sig).toBe('biz-sig-123')
    expect(maskedPatch.data.body_template.email).toBe('ops@example.com')
    expect(maskedPatch.data.body_template.phone).toBe('13800000000')
    expect(maskedPatch.text).not.toContain(APP_SECRET)

    // Business-only env: changing base_url origin must not be falsely blocked by key/sig/email/phone (A1-05/R1-02/R1-03).
    const businessUpdate = fx.expectOk(
      await fx.request('PUT', `/environments/${envBusinessId}`, {
        token: runnerToken,
        projectId: envDev.id,
        data: {
          base_url: 'http://localhost:8002',
          body_template: {
            query: '{{query}}',
            key: 'order_status',
            sig: 'biz-sig-123',
            email: 'ops@example.com',
            phone: '13800000000',
          },
        },
      }),
      'update base_url with business-only body_template',
    )
    expect(businessUpdate.data.base_url).toBe('http://localhost:8002')

    // Outbound URL guard rejects illegal loopback/userinfo SSRF-style URL with clear message.
    const illegal = await fx.request('PUT', `/environments/${envBusinessId}`, {
      token: runnerToken,
      projectId: envDev.id,
      data: { base_url: 'http://user:pw-SSRF-SECRET@127.0.0.1:8002' },
    })
    expect([400, 422]).toContain(illegal.status)
    expect(illegal.text).not.toContain('pw-SSRF-SECRET')

    // Cross-project env ID (QA env accessed with DEV project header) -> 403/404.
    const crossProject = await fx.request('GET', `/environments/${envSharedId}`, {
      token: runnerToken,
      projectId: envQa.id,
    })
    fx.expectDenied(crossProject, [403, 404])

    // Admin with secret_read can still reveal the real secret (sanity check of stored ciphertext/plaintext).
    const revealed = fx.expectOk(
      await fx.request('GET', `/environments/${envSharedId}`, {
        token: admin,
        projectId: envDev.id,
      }),
      'admin reveal shared env',
    )
    expect(revealed.data.body_template.app_secret).toBe(APP_SECRET)
  })
})



