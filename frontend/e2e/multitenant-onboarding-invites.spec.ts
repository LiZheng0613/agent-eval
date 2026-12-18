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
 * E2E-01 / E2E-02: real full-stack multi-tenant onboarding, invites and
 * immediate credential revocation after membership downgrade/removal.
 * No page.route mocks are used for business/permission responses.
 */

let fx: MultiTenantFixture
let domain: TempDomain
let devProject: TempProject
let qaProject: TempProject
let newcomer: TempUser
let director: TempUser
let invitee: TempUser
let projectInvitee: TempUser
let memberForRevoke: TempUser
let soleOwner: TempUser
let soleDomainOwner: TempUser

async function loginToken(fx: MultiTenantFixture, user: TempUser): Promise<string> {
  return fx.login(user.username, user.password, true)
}

test.describe.serial('多租户入驻、审批与邀请码全链路', () => {
  test.beforeAll(async () => {
    fx = await createFixture()
    domain = await fx.createDomain('a')
    devProject = domain.devProject
    qaProject = domain.qaProject
    newcomer = await fx.createUser('newcomer', {
      displayName: `${fx.prefix}newcomer`,
    })
    director = await fx.createUser('director', {
      displayName: `${fx.prefix}director`,
    })
    invitee = await fx.createUser('invitee', { displayName: `${fx.prefix}invitee` })
    projectInvitee = await fx.createUser('projinv', {
      displayName: `${fx.prefix}projinv`,
    })
    memberForRevoke = await fx.createUser('revoke', {
      displayName: `${fx.prefix}revoke`,
    })
    soleOwner = await fx.createUser('soleowner', {
      displayName: `${fx.prefix}soleowner`,
    })
    soleDomainOwner = await fx.createUser('domowner', {
      displayName: `${fx.prefix}domowner`,
    })
    const addDirector = await fx.addDomainMember(domain.id, director.id, 'DOMAIN_OWNER')
    fx.expectOk(addDirector, 'add temp DOMAIN_OWNER')
  })

  test.afterAll(async () => {
    await fx?.cleanupAll()
  })

  test('E2E-01 新用户入驻、重定向 onboarding 与平台审批全闭环', async ({ browser }) => {
    const newCtx = await fx.newContext(browser, newcomer, { useUiLogin: true })
    const page = newCtx.page

    // Zero-project user lands on /onboarding and unauthorized project deep link does not loop /403.
    await expect(page).toHaveURL(/\/onboarding$/)
    await expect(page.getByText('欢迎加入，选择你的团队或项目')).toBeVisible()
    await page.goto('/')
    await expect(page).toHaveURL(/\/onboarding$/)
    await page.goto('/p/ask-bill-dev/cases')
    await expect(page).toHaveURL(/\/onboarding$/)
    await expect(page).not.toHaveURL(/\/403/)
    await expect(page.locator('body')).not.toContainText('#null')

    // Submit JOIN_PROJECT request through real onboarding UI.
    const newToken = await loginToken(fx, newcomer)
    await page.goto('/onboarding')
    const projectLabel = page.locator('label').filter({ hasText: devProject.name }).first()
    await expect(projectLabel).toBeVisible()
    await projectLabel.locator('input[type="checkbox"]').check()
    await page.getByPlaceholder('申请理由（可选）').first().fill(`${fx.prefix} onboarding request`)
    await page.getByRole('button', { name: '提交申请', exact: true }).click()
    await expect(page.getByText(/已提交 1 份团队加入申请/)).toBeVisible()
    await expect(page.getByText('我的申请记录')).toBeVisible()

    // Admin resolves the request in /approvals. Global approval calls must not carry X-Project-Id.
    const adminCtx = await fx.newContext(browser, DEMO.admin, {
      projectCode: 'ask-bill-dev',
    })
    const adminPage = adminCtx.page
    const recorder = new NetworkRecorder(adminPage)
    try {
      await adminPage.goto('/approvals')
      await expect(adminPage.getByRole('heading', { name: '审批中心' })).toBeVisible()
      const approvalCalls = recorder
        .matching('/api/v1/approvals')
        .filter((r) => r.method === 'GET')
      expect(approvalCalls.length).toBeGreaterThan(0)
      for (const call of approvalCalls) {
        expect(call.headers['x-project-id'], `global GET ${call.path} must omit X-Project-Id`).toBeUndefined()
      }

      const listRes = fx.expectOk(
        await fx.request('GET', '/approvals?box=incoming&kind=JOIN_PROJECT&page_size=200', {
          token: await fx.adminToken(),
        }),
      )
      const approval = (listRes.data.items as any[]).find(
        (row) => row.target_project_id === devProject.id && row.requested_by_id === newcomer.id,
      )
      expect(approval, 'JOIN_PROJECT approval should exist').toBeTruthy()
      const approvalId = Number(approval.id)

      const search = adminPage.locator('#approval-keyword')
      await search.fill(newcomer.username)
      await search.press('Enter')
      const row = adminPage.getByRole('row').filter({ hasText: newcomer.username }).first()
      await expect(row).toBeVisible()
      await row.getByRole('button', { name: '查看详情' }).click()
      const drawer = adminPage.getByRole('dialog')
      await expect(drawer).toBeVisible()
      await expect(drawer.getByText('审计时间线')).toBeVisible()
      await expect(drawer.getByText(newcomer.username).first()).toBeVisible()

      // Approve through the real approval UI (two-step confirmation).
      await drawer.getByLabel('审批意见').fill('同意加入')
      await drawer.getByRole('button', { name: '通过', exact: true }).click()
      await drawer.getByRole('button', { name: '二次确认：通过并执行' }).click()
      await expect(adminPage.getByText('审批已通过并执行')).toBeVisible()
      await expect
        .poll(async () => {
          const detail = fx.expectOk(
            await fx.request('GET', `/approvals/${approvalId}`, { token: await fx.adminToken() }),
          )
          return detail.data.status
        })
        .toBe('APPROVED')

      // Second request to QA is rejected through the approval UI.
      const second = fx.expectOk(
        await fx.request('POST', '/approvals', {
          token: newToken,
          data: {
            kind: 'JOIN_PROJECT',
            project_id: qaProject.id,
            requested_role_id: await fx.roleId('PROJECT_RUNNER'),
            note: `${fx.prefix} second request`,
          },
        }),
      )
      const rejectId = Number(second.data.created[0].id)
      await adminPage.goto('/approvals')
      const rejectSearch = adminPage.locator('#approval-keyword')
      await rejectSearch.fill(newcomer.username)
      await rejectSearch.press('Enter')
      const rejectRow = adminPage.getByRole('row').filter({ hasText: newcomer.username }).first()
      await expect(rejectRow).toBeVisible()
      await rejectRow.getByRole('button', { name: '查看详情' }).click()
      const rejectDrawer = adminPage.getByRole('dialog')
      await expect(rejectDrawer).toBeVisible()
      await expect(rejectDrawer.getByText('审计时间线')).toBeVisible()
      await rejectDrawer.getByLabel('审批意见').fill('E2E 拒绝原因')
      await rejectDrawer.getByRole('button', { name: '拒绝', exact: true }).click()
      await expect(adminPage.getByText('已拒绝该审批单')).toBeVisible()
      await expect
        .poll(async () => {
          const detail = fx.expectOk(
            await fx.request('GET', `/approvals/${rejectId}`, { token: await fx.adminToken() }),
          )
          return detail.data.status
        })
        .toBe('REJECTED')

      // After approval the new user can enter the granted project workspace.
      await page.goto(`/p/${devProject.code}/cases`)
      await expect(page).toHaveURL(new RegExp(`/p/${devProject.code}/cases`))
      await expect(page.getByRole('heading', { name: '用例资产' })).toBeVisible()
      const my = fx.expectOk(
        await fx.request('GET', '/workspaces/my', { token: newToken }),
      )
      const projectCodes = (my.data.domains as any[]).flatMap((d) =>
        (d.projects as any[]).map((p) => p.code),
      )
      expect(projectCodes).toContain(devProject.code)
      expect(projectCodes).not.toContain(qaProject.code)

      const outgoing = fx.expectOk(
        await fx.request('GET', '/approvals?box=outgoing&page_size=200', { token: newToken }),
      )
      const statuses = new Map<number, string>(
        (outgoing.data.items as any[]).map((row) => [Number(row.id), String(row.status)]),
      )
      expect(statuses.get(approvalId)).toBe('APPROVED')
      expect(statuses.get(rejectId)).toBe('REJECTED')

      // Notification/state consistency: inbox events include approval outcomes for this user.
      const inbox = fx.expectOk(
        await fx.request('GET', '/notifications?page_size=50', { token: newToken }),
      )
      const events = (inbox.data.items as any[]).map((item) => String(item.event_type ?? item.category ?? ''))
      expect(events.some((value) => /approval/i.test(value))).toBe(true)
    } finally {
      recorder.dispose()
    }
  })

  test('E2E-02 邀请码全生命周期、降权/移除即时吊销与最后负责人保护', async ({ browser }) => {
    const directorToken = await loginToken(fx, director)

    // Director (DOMAIN_OWNER) issues a DOMAIN invite and a PROJECT invite.
    const domainInvite = await fx.createInvite('DOMAIN', domain.id, 'DOMAIN_QA_LEAD', {
      token: directorToken,
      maxUses: 1,
      label: `${fx.prefix}dominv`,
    })
    const projectInvite = await fx.createInvite('PROJECT', qaProject.id, 'PROJECT_RUNNER', {
      token: directorToken,
      maxUses: 1,
      label: `${fx.prefix}projinv`,
    })

    // New user redeems DOMAIN invite through real onboarding UI and immediately gets role.
    const inviteCtx = await fx.newContext(browser, invitee, { useUiLogin: true })
    const invitePage = inviteCtx.page
    await expect(invitePage).toHaveURL(/\/onboarding$/)
    await invitePage.getByPlaceholder('输入团队或项目邀请码').fill(domainInvite.code)
    await invitePage.getByRole('button', { name: '兑换邀请码' }).click()
    await expect(invitePage.getByText(/已加入/)).toBeVisible()
    const inviteeToken = await loginToken(fx, invitee)
    const inviteeMy = fx.expectOk(
      await fx.request('GET', '/workspaces/my', { token: inviteeToken }),
    )
    const inviteeDomain = (inviteeMy.data.domains as any[]).find(
      (d) => d.domain.id === domain.id,
    )
    expect(inviteeDomain?.domain_role).toBe('DOMAIN_QA_LEAD')
    expect((inviteeDomain.projects as any[]).map((p) => p.code)).toEqual(
      expect.arrayContaining([devProject.code, qaProject.code]),
    )

    // PROJECT invite redeem grants PROJECT_RUNNER only on QA.
    const projToken = await loginToken(fx, projectInvitee)
    const redeem2 = await fx.redeemInvite(projToken, projectInvite.code)
    fx.expectOk(redeem2, 'redeem project invite')
    expect(redeem2.data.role_code).toBe('PROJECT_RUNNER')
    const exhausted = await fx.redeemInvite(inviteeToken, projectInvite.code)
    expect(exhausted.ok, 'exhausted invite must be rejected').toBe(false)
    expect(exhausted.status).toBeGreaterThanOrEqual(400)

    // Revoked invite is rejected immediately.
    const revokedInvite = await fx.createInvite('PROJECT', qaProject.id, 'PROJECT_VIEWER', {
      token: directorToken,
      maxUses: 5,
      label: `${fx.prefix}revoked`,
    })
    fx.expectOk(
      await fx.revokeInvite('PROJECT', qaProject.id, revokedInvite.id, directorToken),
      'revoke invite',
    )
    const revokedAttempt = await fx.redeemInvite(projToken, revokedInvite.code)
    fx.expectDenied(revokedAttempt, [403, 404, 410])

    // Member downgrade/removal: PROJECT PAT revoked, USER PAT whitelist converges, old JWT invalid.
    const revokeDevMember = await fx.addProjectMember(
      devProject.id,
      memberForRevoke.id,
      'PROJECT_OWNER',
    )
    const revokeQaMember = await fx.addProjectMember(
      qaProject.id,
      memberForRevoke.id,
      'PROJECT_RUNNER',
    )
    const memberToken = await loginToken(fx, memberForRevoke)
    const projectPat = await fx.createProjectToken(memberToken, devProject.id, {
      name: `${fx.prefix}project-pat`,
      scopes: ['project:read', 'case:read', 'case:create'],
    })
    const userPat = await fx.createUserToken(memberToken, {
      name: `${fx.prefix}user-pat`,
      scopes: ['project:read', 'case:read', 'case:create', 'notification:read'],
      scope_type: 'USER',
      allowed_project_ids: [devProject.id, qaProject.id],
    })
    const casePayload = (code: string) => ({
      code,
      name: `${fx.prefix} case ${code}`,
      description: 'e2e credential revocation probe',
      case_type: 'SINGLE',
      status: 'ACTIVE',
      priority: 'P2',
      query: '账单查询',
      expected_answer: '账单结果',
    })
    const createdCaseIds: number[] = []
    const createCaseViaToken = async (token: string, projectId: number, code: string) => {
      const res = await fx.request('POST', '/cases', {
        token,
        projectId,
        data: casePayload(code),
      })
      if (res.ok && res.data?.id) createdCaseIds.push(Number(res.data.id))
      return res
    }

    const beforeProj = await createCaseViaToken(projectPat.token, devProject.id, `E2E-PAT-${fx.runId}-1`)
    fx.expectOk(beforeProj, 'project PAT should write before downgrade')
    const beforeUserDev = await createCaseViaToken(userPat.token, devProject.id, `E2E-UPAT-${fx.runId}-1`)
    fx.expectOk(beforeUserDev, 'USER PAT should write allowed DEV project')
    const beforeUserQa = await createCaseViaToken(userPat.token, qaProject.id, `E2E-UPAT-${fx.runId}-2`)
    fx.expectOk(beforeUserQa, 'USER PAT should write allowed QA project')

    const downgraded = await fx.updateProjectMember(
      devProject.id,
      revokeDevMember.id,
      'PROJECT_VIEWER',
    )
    fx.expectOk(downgraded, 'downgrade PROJECT_OWNER to PROJECT_VIEWER')

    // Project PAT is revoked immediately (401/403), old JWT invalidated.
    const afterProj = await fx.request('GET', '/cases?page_size=1', {
      token: projectPat.token,
      projectId: devProject.id,
    })
    fx.expectDenied(afterProj, [401, 403])
    const oldJwt = await fx.request('GET', '/auth/me', { token: memberToken })
    fx.expectDenied(oldJwt, [401, 403])

    // USER PAT whitelist converges on DEV (viewer cannot write) while QA remains runner.
    const afterUserDev = await createCaseViaToken(userPat.token, devProject.id, `E2E-UPAT-${fx.runId}-3`)
    fx.expectDenied(afterUserDev, [403, 401])
    const afterUserQa = await createCaseViaToken(userPat.token, qaProject.id, `E2E-UPAT-${fx.runId}-4`)
    fx.expectOk(afterUserQa, 'USER PAT should still write QA project')
    // Whitelist converged to QA only: bound DEV header is rejected, /workspaces/my shows QA only.
    const myWithPat = fx.expectOk(
      await fx.request('GET', '/workspaces/my', { token: userPat.token }),
    )
    const patProjects = (myWithPat.data.domains as any[]).flatMap((d) =>
      (d.projects as any[]).map((p) => p.code),
    )
    expect(patProjects).toContain(qaProject.code)
    expect(patProjects).not.toContain(devProject.code)
    const boundDev = await fx.request('GET', '/cases?page_size=1', {
      token: userPat.token,
      projectId: devProject.id,
    })
    fx.expectDenied(boundDev, [401, 403])

    // Remove member from QA: USER PAT has no eligible project left and is revoked immediately.
    const removed = await fx.removeProjectMember(qaProject.id, revokeQaMember.id)
    fx.expectOk(removed, 'remove project member')
    const afterRemoveQa = await createCaseViaToken(userPat.token, qaProject.id, `E2E-UPAT-${fx.runId}-5`)
    fx.expectDenied(afterRemoveQa, [401, 403])
    const userPatMe = await fx.request('GET', '/auth/me', { token: userPat.token })
    fx.expectDenied(userPatMe, [401])
    const myAfterRemove = await fx.request('GET', '/workspaces/my', { token: userPat.token })
    fx.expectDenied(myAfterRemove, [401])

    // Cleanup already-created probe cases via admin API (best-effort).
    const admin = await fx.adminToken()
    for (const id of createdCaseIds) {
      await fx.request('DELETE', `/cases/${id}`, { token: admin, projectId: devProject.id })
      await fx.request('DELETE', `/cases/${id}`, { token: admin, projectId: qaProject.id })
    }

    // Last direct PROJECT_OWNER cannot be downgraded/removed by a non-platform manager (director).
    const soleMember = await fx.addProjectMember(
      devProject.id,
      soleOwner.id,
      'PROJECT_OWNER',
    )
    const downgradeSole = await fx.updateProjectMember(
      devProject.id,
      soleMember.id,
      'PROJECT_VIEWER',
      directorToken,
    )
    expect(downgradeSole.status, downgradeSole.text).toBe(409)
    expect(downgradeSole.text).toContain('最后一位负责人')
    const removeSole = await fx.removeProjectMember(
      devProject.id,
      soleMember.id,
      directorToken,
    )
    expect(removeSole.status, removeSole.text).toBe(409)
    expect(removeSole.text).toContain('最后一位负责人')

    // Sole DOMAIN_OWNER protection: create a temp domain using a temp SYSTEM_ADMIN,
    // then strip the platform role so the only domain owner is a non-platform user.
    await fx.setPlatformRoles(soleDomainOwner, ['SYSTEM_ADMIN'])
    const soleAdminToken = await loginToken(fx, soleDomainOwner)
    const soleDomainCode = fx.domainCode('sole')
    const createdDomain = fx.expectOk(
      await fx.request('POST', '/workspaces/domains', {
        token: soleAdminToken,
        data: {
          code: soleDomainCode,
          name: `${fx.prefix}sole_domain`,
          description: `${fx.prefix} sole domain`,
          provision_default_projects: true,
        },
      }),
      'create sole-owner domain',
    )
    const soleDomainId = Number(createdDomain.data.domain.id)
    await fx.setPlatformRoles(soleDomainOwner, ['PLATFORM_MEMBER'])
    fx.invalidateTokenCache(soleDomainOwner.username)
    // Admin-issued GLOBAL token with domain:members:manage is non-platform-admin and
    // can see/manage domain members, so last-owner protection must return 409.
    const globalTokenRes = fx.expectOk(
      await fx.request('POST', '/auth/tokens', {
        token: await fx.adminToken(),
        data: {
          name: `${fx.prefix}global-adm`,
          scopes: ['domain:read', 'domain:members:manage'],
          scope_type: 'GLOBAL',
          expires_in_days: 1,
        },
      }),
      'issue global domain:members:manage token',
    )
    const globalToken = String(globalTokenRes.data.token)
    const soleMembers = await fx.listDomainMembers(soleDomainId, globalToken)
    const ownerRow = (soleMembers as any[]).find(
      (m) => Number(m.user_id) === soleDomainOwner.id && m.role_code === 'DOMAIN_OWNER',
    )
    expect(ownerRow).toBeTruthy()
    // Ensure admin's automatic creator owner row does not mask sole ownership.
    const adminRow = (soleMembers as any[]).find((m) => m.role_code === 'DOMAIN_OWNER' && m.user_id !== soleDomainOwner.id)
    // (Domain was created by temp SYSTEM_ADMIN, so admin is not a member of this temp domain.)
    expect(adminRow).toBeUndefined()
    const domDowngrade = await fx.updateDomainMember(
      soleDomainId,
      Number(ownerRow.id),
      'DOMAIN_VIEWER',
      globalToken,
    )
    expect(domDowngrade.status, domDowngrade.text).toBe(409)
    expect(domDowngrade.text).toContain('最后一位负责人')
    const domRemove = await fx.removeDomainMember(
      soleDomainId,
      Number(ownerRow.id),
      globalToken,
    )
    expect(domRemove.status, domRemove.text).toBe(409)
    expect(domRemove.text).toContain('最后一位负责人')
    // Revoke issued global PAT via admin's tokens list (cleanup also deletes).
    await fx.request('DELETE', `/auth/tokens/${Number(globalTokenRes.data.id)}`, {
      token: await fx.adminToken(),
    })
  })
})
