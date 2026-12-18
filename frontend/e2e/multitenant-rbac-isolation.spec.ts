import { expect, test } from '@playwright/test'
import {
  DEMO,
  MultiTenantFixture,
  NetworkRecorder,
  createFixture,
  type TempDomain,
  type TempProject,
  type TempUser,
} from './helpers/multitenant'

/**
 * E2E-03 / E2E-04 / E2E-05 / E2E-11: real full-stack role matrix, project
 * switching with delayed real responses, cross-domain isolation and hybrid
 * platform/project permissions. No business response mocks.
 */

let fx: MultiTenantFixture
let domain: TempDomain
let dev: TempProject
let qa: TempProject
let owner: TempUser
let runner: TempUser
let viewer: TempUser
let qaLead: TempUser
let domainViewer: TempUser
let rollbackUser: TempUser
let auditor: TempUser
let outsider: TempUser
let domainPromptId: number
let stagePromptId: number
let rollbackRoleCode: string

let multiUser: TempUser
let switchDomain: TempDomain
let switchDev: TempProject
let switchQa: TempProject

let isoDomainA: TempDomain
let isoDomainB: TempDomain
let isoUser: TempUser
let isoCaseBId: number
let isoTaskBId: number
let isoExecBId: number | null = null
let isoExecBTraceUid: string | null = null
let isoEnvBId: number
let isoPromptBId: number
let isoCandidateBId: number

const simpleEnvSpec = (fx: MultiTenantFixture, suffix: string) => ({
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
})

test.describe.serial('多租户 RBAC、项目切换与跨域隔离', () => {
  test.beforeAll(async () => {
    fx = await createFixture()
    // ---- E2E-03 world ----
    domain = await fx.createDomain('rbac')
    dev = domain.devProject
    qa = domain.qaProject
    owner = await fx.createUser('owner')
    runner = await fx.createUser('runner')
    viewer = await fx.createUser('viewer')
    qaLead = await fx.createUser('qalead')
    domainViewer = await fx.createUser('domview')
    rollbackUser = await fx.createUser('rollback')
    auditor = await fx.createUser('auditor', { platformRole: 'PLATFORM_AUDITOR' })
    outsider = await fx.createUser('outsider')

    await fx.addProjectMember(dev.id, owner.id, 'PROJECT_OWNER')
    await fx.addProjectMember(dev.id, runner.id, 'PROJECT_RUNNER')
    await fx.addProjectMember(dev.id, viewer.id, 'PROJECT_VIEWER')
    await fx.addProjectMember(dev.id, auditor.id, 'PROJECT_VIEWER')
    fx.expectOk(
      await fx.addDomainMember(domain.id, qaLead.id, 'DOMAIN_QA_LEAD'),
      'add DOMAIN_QA_LEAD',
    )
    fx.expectOk(
      await fx.addDomainMember(domain.id, domainViewer.id, 'DOMAIN_VIEWER'),
      'add DOMAIN_VIEWER',
    )

    const admin = await fx.adminToken()
    rollbackRoleCode = `E2E_MT_${fx.runId.toUpperCase()}_RB`
    const roleRes = fx.expectOk(
      await fx.request('POST', '/roles', {
        token: admin,
        data: {
          code: rollbackRoleCode,
          name: `${fx.prefix}rollback_role`,
          scope: 'PROJECT',
          permission_codes: ['project:read', 'dashboard:read', 'prompt:read', 'prompt:rollback'],
        },
      }),
      'create rollback-only role',
    )
    const rollbackRoleId = Number(roleRes.data.id)
    const addRollback = await fx.request('POST', `/workspaces/projects/${dev.id}/members`, {
      token: admin,
      data: { user_id: rollbackUser.id, role_id: rollbackRoleId },
    })
    fx.expectOk(addRollback, 'add rollback-only member')

    // DOMAIN prompt with 2 versions.
    const domPrompt = fx.expectOk(
      await fx.request('POST', '/prompts', {
        token: admin,
        projectId: dev.id,
        data: {
          code: `E2E_MT_${fx.runId.toUpperCase()}_DOM`,
          name: `${fx.prefix}domain prompt`,
          template_type: 'USER_SIMULATOR',
          content: 'DOMAIN_TEMPLATE_V1 {{user_goal}} {{current_turn}}',
          changelog: 'v1',
          scope: 'DOMAIN',
        },
      }),
      'create domain prompt',
    )
    domainPromptId = Number(domPrompt.data.id)
    fx.expectOk(
      await fx.request('POST', `/prompts/${domainPromptId}/versions`, {
        token: admin,
        projectId: dev.id,
        data: { content: 'DOMAIN_TEMPLATE_V2 {{user_goal}} {{current_turn}}', changelog: 'v2' },
      }),
      'create domain prompt v2',
    )

    const stgPrompt = fx.expectOk(
      await fx.request('POST', '/prompts', {
        token: admin,
        projectId: dev.id,
        data: {
          code: `E2E_MT_${fx.runId.toUpperCase()}_STG`,
          name: `${fx.prefix}stage prompt`,
          template_type: 'USER_SIMULATOR',
          content: 'STAGE_TEMPLATE_V1 {{user_goal}} {{current_turn}}',
          changelog: 'v1',
          scope: 'STAGE',
        },
      }),
      'create stage prompt',
    )
    stagePromptId = Number(stgPrompt.data.id)
    fx.expectOk(
      await fx.request('POST', `/prompts/${stagePromptId}/versions`, {
        token: admin,
        projectId: dev.id,
        data: { content: 'STAGE_TEMPLATE_V2 {{user_goal}} {{current_turn}}', changelog: 'v2' },
      }),
      'create stage prompt v2',
    )

    // ---- E2E-04 world ----
    switchDomain = await fx.createDomain('switch')
    switchDev = switchDomain.devProject
    switchQa = switchDomain.qaProject
    multiUser = await fx.createUser('multi')
    await fx.addProjectMember(switchDev.id, multiUser.id, 'PROJECT_RUNNER')
    await fx.addProjectMember(switchQa.id, multiUser.id, 'PROJECT_RUNNER')
    for (const [project, suffix] of [
      [switchDev, 'DEVCASE'],
      [switchQa, 'QACASE'],
    ] as const) {
      const created = fx.expectOk(
        await fx.request('POST', '/cases', {
          token: admin,
          projectId: project.id,
          data: {
            code: `E2E_MT_${fx.runId.toUpperCase()}_${suffix}`,
            name: `${fx.prefix}${suffix}`,
            description: 'switch isolation case',
            case_type: 'SINGLE',
            status: 'ACTIVE',
            priority: 'P2',
            query: '查询 13800138000 账单',
            expected_answer: '账单金额 268.50',
          },
        }),
        `create ${suffix}`,
      )
      expect(created.data.id).toBeTruthy()
    }

    // ---- E2E-05 world ----
    isoDomainA = await fx.createDomain('isoa')
    isoDomainB = await fx.createDomain('isob')
    isoUser = await fx.createUser('isouser')
    await fx.addProjectMember(isoDomainA.devProject.id, isoUser.id, 'PROJECT_RUNNER')

    const envB = await fx.createEnvironment(admin, isoDomainB.devProject.id, simpleEnvSpec(fx, 'ISOB'))
    isoEnvBId = envB.id
    const promptB = fx.expectOk(
      await fx.request('POST', '/prompts', {
        token: admin,
        projectId: isoDomainB.devProject.id,
        data: {
          code: `E2E_MT_${fx.runId.toUpperCase()}_BPROMPT`,
          name: `${fx.prefix}B prompt`,
          template_type: 'USER_SIMULATOR',
          content: 'ISOLATION_B_PROMPT {{user_goal}}',
          scope: 'STAGE',
        },
      }),
      'create B prompt',
    )
    isoPromptBId = Number(promptB.data.id)
    const candidateB = fx.expectOk(
      await fx.request('POST', '/candidates', {
        token: admin,
        projectId: isoDomainB.devProject.id,
        data: { source: 'MANUAL', raw_question: `${fx.prefix}B question` },
      }),
      'create B candidate',
    )
    isoCandidateBId = Number(candidateB.data.id)
    const caseB = fx.expectOk(
      await fx.request('POST', '/cases', {
        token: admin,
        projectId: isoDomainB.devProject.id,
        data: {
          code: `E2E_MT_${fx.runId.toUpperCase()}_BCASE`,
          name: `${fx.prefix}B case`,
          description: 'isolation probe B',
          case_type: 'SINGLE',
          status: 'ACTIVE',
          priority: 'P2',
          environment_id: isoEnvBId,
          query: '帮我查一下 13800138000 本月账单总额',
          expected_answer: '268.50',
        },
      }),
      'create B case',
    )
    isoCaseBId = Number(caseB.data.id)
    const taskB = fx.expectOk(
      await fx.request('POST', '/tasks', {
        token: admin,
        projectId: isoDomainB.devProject.id,
        data: {
          name: `${fx.prefix}B task`,
          description: 'isolation task',
          environment_id: isoEnvBId,
          case_scope: 'SELECTED',
          case_ids: [isoCaseBId],
          concurrency: 1,
          qps_limit: 10,
          auto_start: true,
        },
      }),
      'create B task',
    )
    isoTaskBId = Number(taskB.data.id)

    // Wait for real Worker to produce an execution + trace for isolation checks.
    const deadline = Date.now() + 60_000
    while (Date.now() < deadline) {
      const detail = await fx.request('GET', `/tasks/${isoTaskBId}`, {
        token: admin,
        projectId: isoDomainB.devProject.id,
      })
      if (detail.ok && ['COMPLETED', 'FAILED', 'ABORTED'].includes(String(detail.data.status))) {
        break
      }
      await new Promise((resolve) => setTimeout(resolve, 500))
    }
    const execs = fx.expectOk(
      await fx.request('GET', `/tasks/${isoTaskBId}/executions`, {
        token: admin,
        projectId: isoDomainB.devProject.id,
      }),
      'list B executions',
    )
    const execItems = Array.isArray(execs.data) ? execs.data : execs.data.items ?? []
    expect(execItems.length, 'real worker should create an execution').toBeGreaterThan(0)
    isoExecBId = Number(execItems[0].id ?? execItems[0].execution_id)
    isoExecBTraceUid = execItems[0].trace_uid ?? null
  }, 120_000)

  test.afterAll(async () => {
    await fx?.cleanupAll()
  })

  test('E2E-03 角色权限矩阵：DOMAIN Prompt 写/回滚按钮与真实 API 双断言', async ({ browser }) => {
    const qaToken = await fx.login(qaLead.username, qaLead.password, true)
    const qaCtx = await fx.newContext(browser, qaLead, { projectCode: qa.code })
    const qaPage = qaCtx.page
    await qaPage.goto(`/p/${qa.code}/prompts`)
    await expect(qaPage.getByRole('heading', { name: 'Prompt 资产' })).toBeVisible()
    await qaPage.getByRole('button').filter({ hasText: `E2E_MT_${fx.runId.toUpperCase()}_DOM` }).first().click()
    await expect(qaPage.getByRole('heading', { name: `${fx.prefix}domain prompt` })).toBeVisible()
    await expect(qaPage.getByRole('button', { name: '发布新版本', exact: true })).toBeVisible()
    await expect(qaPage.getByRole('button', { name: '编辑', exact: true })).toBeVisible()
    await expect(qaPage.getByRole('button', { name: '删除', exact: true })).toBeVisible()
    await expect(qaPage.getByRole('button', { name: '回滚到此版本' }).first()).toBeVisible()

    // QA lead (QA owner) can write DOMAIN prompt via real API.
    const qaWrite = await fx.request('POST', `/prompts/${domainPromptId}/versions`, {
      token: qaToken,
      projectId: qa.id,
      data: { content: 'DOMAIN_TEMPLATE_QA_V3 {{user_goal}} {{current_turn}}', changelog: 'qa v3' },
    })
    fx.expectOk(qaWrite, 'DOMAIN_QA_LEAD should write DOMAIN prompt in QA')

    // Switching to DEV (derived PROJECT_VIEWER, no prompt:write) hides all write/share/sync buttons.
    await qaPage.goto(`/p/${dev.code}/prompts`)
    await qaPage.getByRole('button').filter({ hasText: `E2E_MT_${fx.runId.toUpperCase()}_DOM` }).first().click()
    await expect(qaPage.getByRole('heading', { name: `${fx.prefix}domain prompt` })).toBeVisible()
    for (const name of ['发布新版本', '编辑', '删除', '共享到项目', '申请项目共享', '回滚到此版本']) {
      await expect(qaPage.getByRole('button', { name, exact: true }), `${name} should be hidden in DEV viewer`).toHaveCount(0)
    }
    await expect(qaPage.getByRole('button', { name: /同步更新/ })).toHaveCount(0)
    const devWrite = await fx.request('POST', `/prompts/${domainPromptId}/versions`, {
      token: qaToken,
      projectId: dev.id,
      data: { content: 'DOMAIN_TEMPLATE_DEV_FORBIDDEN {{user_goal}}', changelog: 'forbidden' },
    })
    fx.expectDenied(devWrite, [403])
    const devRollback = await fx.request('POST', `/prompts/${domainPromptId}/rollback`, {
      token: qaToken,
      projectId: dev.id,
      data: { target_version: 1, changelog: 'forbidden rollback' },
    })
    fx.expectDenied(devRollback, [403])
    const devUpdate = await fx.request('PUT', `/prompts/${domainPromptId}`, {
      token: qaToken,
      projectId: dev.id,
      data: { name: `${fx.prefix}forbidden rename` },
    })
    fx.expectDenied(devUpdate, [403])

    // Rollback-only custom role: rollback button visible and API succeeds, write buttons hidden.
    const rbToken = await fx.login(rollbackUser.username, rollbackUser.password, true)
    const rbCtx = await fx.newContext(browser, rollbackUser, { projectCode: dev.code })
    const rbPage = rbCtx.page
    await rbPage.goto(`/p/${dev.code}/prompts`)
    await rbPage.getByRole('button').filter({ hasText: `E2E_MT_${fx.runId.toUpperCase()}_STG` }).first().click()
    await expect(rbPage.getByRole('heading', { name: `${fx.prefix}stage prompt` })).toBeVisible()
    await expect(rbPage.getByRole('button', { name: '发布新版本', exact: true })).toHaveCount(0)
    await expect(rbPage.getByRole('button', { name: '编辑', exact: true })).toHaveCount(0)
    await expect(rbPage.getByRole('button', { name: '回滚到此版本' }).first()).toBeVisible()
    const beforeRollback = fx.expectOk(
      await fx.request('GET', `/prompts/${stagePromptId}`, { token: rbToken, projectId: dev.id }),
    )
    const beforeVersion = Number(beforeRollback.data.current_version)
    await rbPage.getByRole('button', { name: '回滚到此版本' }).first().click()
    await expect(rbPage.getByRole('button', { name: '确认回滚' })).toBeVisible()
    await rbPage.getByRole('button', { name: '确认回滚' }).click()
    await expect(rbPage.getByText(/已回滚至 v/)).toBeVisible()
    await expect
      .poll(async () => {
        const detail = await fx.request('GET', `/prompts/${stagePromptId}`, {
          token: rbToken,
          projectId: dev.id,
        })
        return Number(detail.data?.current_version ?? 0)
      })
      .toBeGreaterThan(beforeVersion)
    const rbDirect = await fx.request('POST', `/prompts/${stagePromptId}/rollback`, {
      token: rbToken,
      projectId: dev.id,
      data: { target_version: 1, changelog: 'rollback-only API check' },
    })
    fx.expectOk(rbDirect, 'prompt:rollback-only user can rollback via API')
    const rbWrite = await fx.request('POST', `/prompts/${stagePromptId}/versions`, {
      token: rbToken,
      projectId: dev.id,
      data: { content: 'SHOULD_FORBIDDEN_ROLLBACK_ONLY', changelog: 'no write' },
    })
    fx.expectDenied(rbWrite, [403])

    // Owner / runner can write STAGE prompt in DEV; viewer / domain viewer / auditor cannot.
    for (const user of [owner, runner]) {
      const token = await fx.login(user.username, user.password, true)
      const ctx = await fx.newContext(browser, user, { projectCode: dev.code })
      await ctx.page.goto(`/p/${dev.code}/prompts`)
      await expect(ctx.page.getByRole('button', { name: /新建模板/ })).toBeVisible()
      await ctx.page.getByRole('button').filter({ hasText: `E2E_MT_${fx.runId.toUpperCase()}_STG` }).first().click()
      await expect(ctx.page.getByRole('heading', { name: `${fx.prefix}stage prompt` })).toBeVisible()
      await expect(ctx.page.getByRole('button', { name: '发布新版本', exact: true })).toBeVisible()
      const write = await fx.request('POST', `/prompts/${stagePromptId}/versions`, {
        token,
        projectId: dev.id,
        data: { content: `STAGE_TEMPLATE_${user.username} {{user_goal}}`, changelog: 'role write' },
      })
      fx.expectOk(write, `${user.username} can write STAGE prompt`)
    }

    for (const user of [viewer, domainViewer, auditor]) {
      const token = await fx.login(user.username, user.password, true)
      const ctx = await fx.newContext(browser, user, { projectCode: dev.code })
      await ctx.page.goto(`/p/${dev.code}/prompts`)
      await expect(ctx.page.getByRole('heading', { name: 'Prompt 资产' })).toBeVisible()
      await expect(ctx.page.getByRole('button', { name: /新建模板/ })).toHaveCount(0)
      await ctx.page.getByRole('button').filter({ hasText: `E2E_MT_${fx.runId.toUpperCase()}_STG` }).first().click()
      await expect(ctx.page.getByRole('heading', { name: `${fx.prefix}stage prompt` })).toBeVisible()
      await expect(ctx.page.getByRole('button', { name: '发布新版本', exact: true })).toHaveCount(0)
      await expect(ctx.page.getByRole('button', { name: '回滚到此版本' })).toHaveCount(0)
      const write = await fx.request('POST', `/prompts/${stagePromptId}/versions`, {
        token,
        projectId: dev.id,
        data: { content: 'SHOULD_BE_FORBIDDEN_BY_ROLE {{user_goal}}', changelog: 'denied' },
      })
      fx.expectDenied(write, [403])
    }

    // Auditor is read-only in cases workspace as well.
    const auditorCtx = await fx.newContext(browser, auditor, { projectCode: dev.code })
    await auditorCtx.page.goto(`/p/${dev.code}/cases`)
    await expect(auditorCtx.page.getByRole('heading', { name: '用例资产' })).toBeVisible()
    await expect(auditorCtx.page.getByRole('button', { name: /新建用例/ })).toHaveCount(0)
  })

  test('E2E-04 多项目切换、陈旧响应隔离与全局路由无项目头', async ({ browser }) => {
    const ctx = await fx.newContext(browser, multiUser, { projectCode: switchDev.code })
    const page = ctx.page
    const recorder = new NetworkRecorder(page)
    let releaseDelay!: () => void
    const delayGate = new Promise<void>((resolve) => {
      releaseDelay = resolve
    })
    let notifyDelayed!: () => void
    const delayedStarted = new Promise<void>((resolve) => {
      notifyDelayed = resolve
    })
    let interceptedDev = 0
    let delayedCompleted = 0
    await page.route('**/api/v1/cases**', async (route) => {
      const req = route.request()
      const url = new URL(req.url())
      const pid = req.headers()['x-project-id']
      const isListOrFacets =
        url.pathname === '/api/v1/cases' || url.pathname === '/api/v1/cases/facets'
      if (isListOrFacets && pid === String(switchDev.id)) {
        interceptedDev += 1
        notifyDelayed()
        await Promise.race([delayGate, new Promise((resolve) => setTimeout(resolve, 10_000))])
        await route.continue()
        delayedCompleted += 1
        return
      }
      await route.continue()
    })
    try {
      await page.goto(`/p/${switchDev.code}/cases`, { waitUntil: 'domcontentloaded' })
      await Promise.race([
        delayedStarted,
        new Promise((_resolve, reject) =>
          setTimeout(() => reject(new Error('DEV list/facets request was not intercepted')), 15_000),
        ),
      ])
      expect(interceptedDev).toBeGreaterThan(0)
      expect(delayedCompleted).toBe(0)

      // Switch to QA through the real shell project switcher while DEV responses are still pending.
      await page.getByTitle('切换 Agent / 阶段').click()
      const menu = page.getByRole('menu')
      await expect(menu).toBeVisible()
      await menu.getByRole('button').filter({ hasText: switchQa.name }).click()
      await expect(page).toHaveURL(new RegExp(`/p/${switchQa.code}/cases`))
      await expect(page.getByRole('heading', { name: '用例资产' })).toBeVisible()
      const qaCode = `E2E_MT_${fx.runId.toUpperCase()}_QACASE`
      const devCode = `E2E_MT_${fx.runId.toUpperCase()}_DEVCASE`
      await expect(page.getByText(qaCode).first()).toBeVisible()
      // Now deterministically release the delayed real DEV response after QA is rendered;
      // it must settle cleanly without overwriting the QA view.
      releaseDelay()
      await expect.poll(() => delayedCompleted, { timeout: 10_000 }).toBeGreaterThan(0)
      await page.waitForTimeout(300)
      await expect(page.getByText(qaCode).first()).toBeVisible()
      await expect(page.getByText(devCode)).toHaveCount(0)

      // Direct URL navigation between projects also loads corresponding tenant data & headers.
      await page.goto(`/p/${switchDev.code}/cases`)
      await expect(page.getByText(devCode).first()).toBeVisible()
      await page.goto(`/p/${switchQa.code}/cases`)
      await expect(page.getByText(qaCode).first()).toBeVisible()
      await page.waitForTimeout(300)
      const projectRequests = recorder.records.filter(
        (r) =>
          r.path === '/api/v1/cases' ||
          r.path === '/api/v1/cases/facets' ||
          r.path.startsWith('/api/v1/cases?'),
      )
      expect(projectRequests.length).toBeGreaterThan(0)
      for (const req of projectRequests) {
        const pid = req.headers['x-project-id']
        expect(
          [String(switchDev.id), String(switchQa.id)],
          `${req.method} ${req.url} must carry its own X-Project-Id`,
        ).toContain(pid)
      }
    } finally {
      releaseDelay()
      recorder.dispose()
    }

    // Unauthorized project deep link goes to forbidden/onboarding, never /403 loop.
    const outCtx = await fx.newContext(browser, outsider)
    await outCtx.page.goto(`/p/${switchDev.code}/cases`)
    await expect(outCtx.page).toHaveURL(/\/onboarding$/)

    // Global routes never send X-Project-Id even when admin has a last project.
    const adminCtx = await fx.newContext(browser, DEMO.admin, { projectCode: 'ask-bill-dev' })
    const globalRecorder = new NetworkRecorder(adminCtx.page)
    try {
      for (const path of ['/approvals', '/domains', '/me', '/admin/users', '/onboarding']) {
        await adminCtx.page.goto(path)
        await adminCtx.page.waitForLoadState('networkidle')
      }
      const globalPaths = [
        '/api/v1/approvals',
        '/api/v1/workspaces/my',
        '/api/v1/workspaces/directory',
        '/api/v1/workspaces/domains/overview',
        '/api/v1/auth/me',
        '/api/v1/users',
      ]
      const globals = globalRecorder.records.filter(
        (r) =>
          r.method === 'GET' &&
          globalPaths.some((p) => r.path === p || r.path.startsWith(`${p}/`)),
      )
      expect(globals.length).toBeGreaterThan(0)
      for (const call of globals) {
        expect(
          call.headers['x-project-id'],
          `global GET ${call.path} must not send X-Project-Id`,
        ).toBeUndefined()
      }
    } finally {
      globalRecorder.dispose()
    }
  })

  test('E2E-05 跨业务域与项目硬隔离：URL/API/列表搜索全链路', async ({ browser }) => {
    const token = await fx.login(isoUser.username, isoUser.password, true)
    const ctx = await fx.newContext(browser, isoUser, { projectCode: isoDomainA.devProject.code })

    // Project URL of domain B is forbidden.
    await ctx.page.goto(`/p/${isoDomainB.devProject.code}/cases`)
    await expect(ctx.page).toHaveURL(/\/403$/)

    // API calls bound to domain A cannot read domain B resources.
    const a = isoDomainA.devProject.id
    const b = isoDomainB.devProject.id
    const tryA = async (method: string, path: string, data?: unknown) =>
      fx.request(method, path, { token, projectId: a, ...(data !== undefined ? { data } : {}) })

    const checks: Array<[string, string, unknown?]> = [
      ['GET', `/cases/${isoCaseBId}`],
      ['GET', `/cases/${isoCaseBId}/executions`],
      ['GET', `/cases/${isoCaseBId}/revisions`],
      ['GET', `/cases/${isoCaseBId}/export/executions`],
      ['GET', `/tasks/${isoTaskBId}`],
      ['GET', `/tasks/${isoTaskBId}/executions`],
      ['GET', `/tasks/${isoTaskBId}/triage/summary`],
      ['GET', `/tasks/${isoTaskBId}/triage/items`],
      ['GET', `/environments/${isoEnvBId}`],
      ['GET', `/prompts/${isoPromptBId}`],
      ['GET', `/candidates/${isoCandidateBId}`],
    ]
    if (isoExecBId !== null) {
      checks.push(['GET', `/executions/${isoExecBId}`])
      checks.push(['GET', `/executions/${isoExecBId}/raw`])
      checks.push([
        'PATCH',
        `/tasks/${isoTaskBId}/triage/items/${isoExecBId}`,
        { stage: 'DONE', version: 1 },
      ])
    }
    checks.push([
      'GET',
      '/auth/export-preflight?target=task_results&target_id=' + isoTaskBId,
    ])
    for (const [method, path, data] of checks) {
      const res = await tryA(method, path, data)
      fx.expectDenied(res, [403, 404])
    }

    // Directly requesting domain B as project context is 403 for a non-member.
    const foreignHeader = await fx.request('GET', '/cases', { token, projectId: b })
    fx.expectDenied(foreignHeader, [403])
    const foreignTask = await fx.request('GET', `/tasks/${isoTaskBId}`, {
      token,
      projectId: b,
    })
    fx.expectDenied(foreignTask, [403])

    // Lists and keyword searches never leak domain B records into domain A.
    const caseSearch = fx.expectOk(
      await tryA('GET', `/cases?keyword=${encodeURIComponent(`E2E_MT_${fx.runId.toUpperCase()}_BCASE`)}`),
    )
    expect((caseSearch.data.items as any[]).some((x) => x.id === isoCaseBId)).toBe(false)
    const taskSearch = fx.expectOk(
      await tryA('GET', `/tasks?keyword=${encodeURIComponent(`${fx.prefix}B task`)}`),
    )
    const taskItems = Array.isArray(taskSearch.data) ? taskSearch.data : taskSearch.data.items
    expect(taskItems.some((x: any) => Number(x.id) === isoTaskBId)).toBe(false)
    const promptSearch = fx.expectOk(
      await tryA(
        'GET',
        `/prompts?keyword=${encodeURIComponent(`E2E_MT_${fx.runId.toUpperCase()}_BPROMPT`)}`,
      ),
    )
    expect((promptSearch.data.items as any[]).some((x) => Number(x.id) === isoPromptBId)).toBe(false)
    const envList = fx.expectOk(
      await tryA('GET', `/environments?page_size=200&visibility=ALL`),
    )
    expect((envList.data.items as any[]).some((x) => Number(x.id) === isoEnvBId)).toBe(false)
    const candidateList = fx.expectOk(await tryA('GET', '/candidates?page_size=200'))
    expect(
      (candidateList.data.items as any[]).some((x) => Number(x.id) === isoCandidateBId),
    ).toBe(false)

    // Notifications visible to domain A user do not contain domain B project events.
    const inbox = fx.expectOk(
      await fx.request('GET', '/notifications?page_size=50', { token }),
    )
    const leaked = (inbox.data.items as any[]).filter(
      (item) => Number(item.project_id) === b || String(item.project_code ?? '') === isoDomainB.devProject.code,
    )
    expect(leaked).toEqual([])

    // Trace API is also isolated when an actual execution trace exists.
    if (isoExecBId !== null) {
      const trace = await tryA('GET', `/executions/${isoExecBId}`)
      fx.expectDenied(trace, [403, 404])
    }
  })

  test('E2E-11 零项目与平台混合权限（grader:run + 项目身份）落地与受限路由边界', async ({
    browser,
  }) => {
    const admin = await fx.adminToken()
    const graderRoleCode = `E2E_MT_${fx.runId.toUpperCase()}_GRADER`
    const projectMemberRoleCode = `E2E_MT_${fx.runId.toUpperCase()}_PMEM`
    const graderRole = fx.expectOk(
      await fx.request('POST', '/roles', {
        token: admin,
        data: {
          code: graderRoleCode,
          name: `${fx.prefix}grader_platform`,
          scope: 'PLATFORM',
          permission_codes: ['grader:run', 'notification:read', 'notification:subscribe_self'],
        },
      }),
      'create grader-only platform role',
    )
    const projectRole = fx.expectOk(
      await fx.request('POST', '/roles', {
        token: admin,
        data: {
          code: projectMemberRoleCode,
          name: `${fx.prefix}minimal_project_member`,
          scope: 'PROJECT',
          permission_codes: ['project:read'],
        },
      }),
      'create minimal project member role',
    )
    const hybrid = await fx.createUser('hybrid', { platformRole: null })
    fx.expectOk(
      await fx.request('PUT', `/users/${hybrid.id}/roles`, {
        token: admin,
        data: {
          role_ids: [
            await fx.roleId('PLATFORM_MEMBER'),
            Number(graderRole.data.id),
          ],
        },
      }),
      'assign grader platform role',
    )
    fx.expectOk(
      await fx.request('POST', `/workspaces/projects/${dev.id}/members`, {
        token: admin,
        data: { user_id: hybrid.id, role_id: Number(projectRole.data.id) },
      }),
      'assign minimal project role',
    )
    const hybridCtx = await fx.newContext(browser, hybrid, { useUiLogin: true })
    const hybridPage = hybridCtx.page
    // Root must land on an ops entry (project or platform) via grader:run without 403 (A5-03).
    await expect(hybridPage).toHaveURL(new RegExp(`(/p/${dev.code}/(ops|dashboard)|/admin/ops)$`))
    await expect(hybridPage).not.toHaveURL(/\/403/)
    await hybridPage.goto(`/p/${dev.code}/ops`)
    await expect(hybridPage).toHaveURL(new RegExp(`/p/${dev.code}/ops`))
    await expect(hybridPage.getByRole('heading').first()).toBeVisible()
    await hybridPage.goto('/admin/ops')
    await expect(hybridPage).toHaveURL(/\/admin\/ops/)
    await expect(hybridPage.getByRole('heading').first()).toBeVisible()

    // Zero-project user lands onboarding and cannot enter restricted admin/ops.
    const zero = await fx.createUser('zero')
    const zeroCtx = await fx.newContext(browser, zero, { useUiLogin: true })
    await expect(zeroCtx.page).toHaveURL(/\/onboarding$/)
    await zeroCtx.page.goto('/admin/ops')
    await expect(zeroCtx.page).not.toHaveURL(/\/admin\/ops/)
    await expect(zeroCtx.page.locator('body')).not.toContainText('#null')

    // Platform auditor can read audit routes but cannot write project data.
    const auditorRoleToken = await fx.login(auditor.username, auditor.password, true)
    const auditRoute = await fx.request('GET', '/audit-logs?page_size=1', {
      token: auditorRoleToken,
    })
    fx.expectOk(auditRoute, 'PLATFORM_AUDITOR can read audit logs')
    const platformAuditorUser = await fx.createUser('paudit', {
      platformRole: 'PLATFORM_AUDITOR',
    })
    const pauditCtx = await fx.newContext(browser, platformAuditorUser, { projectCode: dev.code })
    await pauditCtx.page.goto(`/p/${dev.code}/cases`)
    await expect(pauditCtx.page).not.toHaveURL(/\/cases$/)
    const pauditWrite = await fx.request('POST', '/cases', {
      token: await fx.login(platformAuditorUser.username, platformAuditorUser.password, true),
      projectId: dev.id,
      data: {
        code: `E2E_MT_${fx.runId.toUpperCase()}_PAUDIT`,
        name: 'should not create',
        case_type: 'SINGLE',
        status: 'ACTIVE',
        query: 'q',
        expected_answer: 'a',
      },
    })
    fx.expectDenied(pauditWrite, [403])

    // Restricted PAT (project/user scoped, read-only) cannot call platform ops APIs or access admin UI.
    const viewerToken = await fx.login(multiUser.username, multiUser.password, true)
    const restricted = await fx.createUserToken(viewerToken, {
      name: `${fx.prefix}restricted`,
      scopes: ['project:read', 'case:read'],
      scope_type: 'USER',
      allowed_project_ids: [switchDev.id],
    })
    const opsCall = await fx.request('GET', '/ops/workers', {
      token: restricted.token,
      projectId: switchDev.id,
    })
    fx.expectDenied(opsCall, [401, 403])
    const usersCall = await fx.request('GET', '/users', {
      token: restricted.token,
      projectId: switchDev.id,
    })
    fx.expectDenied(usersCall, [401, 403])

    // Browser with restricted PAT token: admin route is blocked/forbidden.
    const patCtx = await fx.newContext(browser, multiUser, {
      projectCode: switchDev.code,
      token: restricted.token,
    })
    await patCtx.page.goto('/admin/users')
    await expect(patCtx.page).not.toHaveURL(/\/admin\/users/)
  })
})
