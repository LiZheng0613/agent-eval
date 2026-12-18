import { expect, test } from '@playwright/test'
import {
  MultiTenantFixture,
  NetworkRecorder,
  createFixture,
  type TempDomain,
  type TempProject,
  type TempUser,
} from './helpers/multitenant'

/**
 * E2E-06 / E2E-07: real approval state machine (candidate transfer,
 * self-approval guard, withdraw/reject/stale) and cross-stage Prompt
 * lineage/fork/rollback collaboration. No business response mocks.
 */

let fx: MultiTenantFixture
let domain: TempDomain
let dev: TempProject
let qa: TempProject
let qaUser: TempUser
let qaLead: TempUser
let devOwner: TempUser
let dualUser: TempUser
let otherDomain: TempDomain

let parentPromptId: number
let parentPromptCode: string
let directForkId: number
let approvalForkId: number
let otherDomainPromptId: number

function candidateDraft(code: string, answer = '待补充') {
  return {
    code,
    name: `${fx.prefix}candidate ${code}`,
    case_type: 'SINGLE',
    query: '为什么套餐资费扣费异常？',
    expected_answer: answer,
  }
}

async function createCandidate(
  token: string,
  projectId: number,
  draft: Record<string, unknown>,
): Promise<any> {
  const res = fx.expectOk(
    await fx.request('POST', '/candidates', {
      token,
      projectId,
      data: {
        source: 'TRACE',
        raw_question: `${fx.prefix}raw question ${String(draft.code)} ${Date.now()}`,
        draft,
        note: 'e2e candidate',
      },
    }),
    'create candidate',
  )
  return res.data
}

async function submitTransfer(
  token: string,
  projectId: number,
  candidateId: number,
  note = 'e2e transfer',
): Promise<number> {
  const res = fx.expectOk(
    await fx.request('POST', '/approvals', {
      token,
      projectId,
      data: { kind: 'CASE_TRANSFER', candidate_id: candidateId, note },
    }),
    'submit CASE_TRANSFER',
  )
  return Number(res.data.created[0].id)
}

test.describe.serial('多租户审批状态机与跨阶段 Prompt 协作', () => {
  test.beforeAll(async () => {
    fx = await createFixture()
    domain = await fx.createDomain('apv')
    dev = domain.devProject
    qa = domain.qaProject
    qaUser = await fx.createUser('qauser')
    qaLead = await fx.createUser('qalead')
    devOwner = await fx.createUser('devowner')
    dualUser = await fx.createUser('dual')
    await fx.addProjectMember(qa.id, qaUser.id, 'PROJECT_RUNNER')
    await fx.addProjectMember(qa.id, qaLead.id, 'PROJECT_OWNER')
    await fx.addProjectMember(qa.id, dualUser.id, 'PROJECT_OWNER')
    await fx.addProjectMember(dev.id, devOwner.id, 'PROJECT_OWNER')
    await fx.addProjectMember(dev.id, dualUser.id, 'PROJECT_OWNER')
    fx.expectOk(
      await fx.addDomainMember(domain.id, qaLead.id, 'DOMAIN_QA_LEAD'),
      'add DOMAIN_QA_LEAD for prompt tests',
    )

    const admin = await fx.adminToken()
    // DOMAIN parent prompt for E2E-07.
    parentPromptCode = `E2E_MT_${fx.runId.toUpperCase()}_PARENT`
    const parent = fx.expectOk(
      await fx.request('POST', '/prompts', {
        token: admin,
        projectId: qa.id,
        data: {
          code: parentPromptCode,
          name: `${fx.prefix}parent domain prompt`,
          template_type: 'USER_SIMULATOR',
          content: 'PARENT_DOMAIN_V1 {{user_goal}} {{current_turn}}',
          changelog: 'parent v1',
          scope: 'DOMAIN',
        },
      }),
      'create domain parent prompt',
    )
    parentPromptId = Number(parent.data.id)

    // Fork #1: renamed fork, direct publish path.
    const directFork = fx.expectOk(
      await fx.request('POST', `/prompts/${parentPromptId}/fork`, {
        token: await fx.login(qaLead.username, qaLead.password, true),
        projectId: qa.id,
        data: {
          code: `E2E_MT_${fx.runId.toUpperCase()}_FORK1`,
          name: `${fx.prefix}fork one`,
        },
      }),
      'fork parent prompt #1',
    )
    directForkId = Number(directFork.data.id)
    fx.expectOk(
      await fx.request('POST', `/prompts/${directForkId}/versions`, {
        token: await fx.login(qaLead.username, qaLead.password, true),
        projectId: qa.id,
        data: {
          content: 'PARENT_DOMAIN_V2_DIRECT_PATH {{user_goal}} {{current_turn}}',
          changelog: 'fork1 edit',
        },
      }),
      'edit fork #1',
    )

    // Fork #2: renamed+edited fork, publish via ASSET_PUBLISH approval path.
    const approvalFork = fx.expectOk(
      await fx.request('POST', `/prompts/${parentPromptId}/fork`, {
        token: await fx.login(qaLead.username, qaLead.password, true),
        projectId: qa.id,
        data: {
          code: `E2E_MT_${fx.runId.toUpperCase()}_FORK2`,
          name: `${fx.prefix}fork two`,
        },
      }),
      'fork parent prompt #2',
    )
    approvalForkId = Number(approvalFork.data.id)
    fx.expectOk(
      await fx.request('POST', `/prompts/${approvalForkId}/versions`, {
        token: await fx.login(qaLead.username, qaLead.password, true),
        projectId: qa.id,
        data: {
          content: 'PARENT_DOMAIN_V2_APPROVAL_PATH {{user_goal}} {{current_turn}}',
          changelog: 'fork2 edit',
        },
      }),
      'edit fork #2',
    )

    otherDomain = await fx.createDomain('otherapv')
    const otherPrompt = fx.expectOk(
      await fx.request('POST', '/prompts', {
        token: admin,
        projectId: otherDomain.qaProject.id,
        data: {
          code: `E2E_MT_${fx.runId.toUpperCase()}_OTHER`,
          name: `${fx.prefix}other domain prompt`,
          template_type: 'USER_SIMULATOR',
          content: 'OTHER_DOMAIN_PROMPT {{user_goal}}',
          scope: 'STAGE',
        },
      }),
      'create other domain prompt',
    )
    otherDomainPromptId = Number(otherPrompt.data.id)
  })

  test.afterAll(async () => {
    await fx?.cleanupAll()
  })

  test('E2E-06 CASE_TRANSFER 全状态机、自审拦截、撤回/拒绝/STALE 与审批 UI', async ({
    browser,
  }) => {
    const qaToken = await fx.login(qaUser.username, qaUser.password, true)
    const devToken = await fx.login(devOwner.username, devOwner.password, true)
    const admin = await fx.adminToken()

    // 1) Initiate candidate transfer from QA -> DEV.
    const candidate = await createCandidate(
      qaToken,
      qa.id,
      candidateDraft(`E2E-MT-${fx.runId.toUpperCase()}-C1`),
    )
    const approvalId = await submitTransfer(qaToken, qa.id, Number(candidate.id))
    expect(await fx.request('GET', `/approvals/${approvalId}`, { token: devToken })).toMatchObject({
      ok: true,
    })
    // PENDING lock: candidate draft cannot be edited.
    const pendingPatch = await fx.request('PATCH', `/candidates/${candidate.id}`, {
      token: qaToken,
      projectId: qa.id,
      data: { note: 'pending edit should fail' },
    })
    expect(pendingPatch.status).toBe(409)

    // Reviewer uses real /approvals UI (no X-Project-Id on global reads) to request changes.
    const reviewerCtx = await fx.newContext(browser, devOwner, { projectCode: dev.code })
    const page = reviewerCtx.page
    const recorder = new NetworkRecorder(page)
    try {
      await page.goto(`/approvals?id=${approvalId}`)
      const drawer = page.getByRole('dialog')
      await expect(drawer).toBeVisible()
      await expect(drawer.getByText('审计时间线')).toBeVisible()
      const approvalGets = recorder
        .matching('/api/v1/approvals')
        .filter((r) => r.method === 'GET')
      expect(approvalGets.length).toBeGreaterThan(0)
      for (const call of approvalGets) {
        expect(call.headers['x-project-id'], 'approval global GET must omit X-Project-Id').toBeUndefined()
      }
      await drawer.getByLabel('审批意见').fill('请补充清晰期望口径')
      await drawer.getByRole('button', { name: '退回修改' }).click()
      await expect(page.getByText('已退回修改')).toBeVisible()
    } finally {
      recorder.dispose()
    }
    await expect
      .poll(async () => {
        const detail = await fx.request('GET', `/approvals/${approvalId}`, { token: devToken })
        return detail.data?.status
      })
      .toBe('CHANGES_REQUESTED')

    // A2-04: CHANGES_REQUESTED allows draft/note patch, blocks status patch, then resubmit.
    const statusPatch = await fx.request('PATCH', `/candidates/${candidate.id}`, {
      token: qaToken,
      projectId: qa.id,
      data: { status: 'TRIAGED' },
    })
    expect(statusPatch.status).toBe(409)
    const patchedDraft = candidateDraft(
      `E2E-MT-${fx.runId.toUpperCase()}-C1`,
      '补充后的清晰预期',
    )
    const patched = fx.expectOk(
      await fx.request('PATCH', `/candidates/${candidate.id}`, {
        token: qaToken,
        projectId: qa.id,
        data: { draft: patchedDraft, note: '已补充预期口径' },
      }),
      'patch candidate draft after request_changes',
    )
    expect(patched.data.draft.expected_answer).toBe('补充后的清晰预期')
    const resubmitted = fx.expectOk(
      await fx.request('POST', `/approvals/${approvalId}/resubmit`, {
        token: qaToken,
        data: { comment: '已补充' },
      }),
      'resubmit CASE_TRANSFER',
    )
    expect(resubmitted.data.status).toBe('PENDING')
    const detailAfterResubmit = fx.expectOk(
      await fx.request('GET', `/approvals/${approvalId}`, { token: devToken }),
    )
    expect(
      detailAfterResubmit.data.detail_json?.source_snapshot?.expected_answer ??
        detailAfterResubmit.data.detail_json?.expected_answer,
    ).toBe('补充后的清晰预期')
    const relocked = await fx.request('PATCH', `/candidates/${candidate.id}`, {
      token: qaToken,
      projectId: qa.id,
      data: { note: 'after resubmit should be locked' },
    })
    expect(relocked.status).toBe(409)

    // Reviewer approves via UI two-step confirmation and the target DEV case is created.
    const approveCtx = await fx.newContext(browser, devOwner, { projectCode: dev.code })
    await approveCtx.page.goto(`/approvals?id=${approvalId}`)
    const approveDrawer = approveCtx.page.getByRole('dialog')
    await expect(approveDrawer).toBeVisible()
    await expect(approveDrawer.getByText('审计时间线')).toBeVisible()
    await approveDrawer.getByRole('button', { name: '通过', exact: true }).click()
    await approveDrawer.getByRole('button', { name: '二次确认：通过并执行' }).click()
    await expect(approveCtx.page.getByText('审批已通过并执行')).toBeVisible()
    await expect
      .poll(async () => {
        const detail = await fx.request('GET', `/approvals/${approvalId}`, { token: devToken })
        return detail.data?.status
      })
      .toBe('APPROVED')
    const promoted = fx.expectOk(
      await fx.request('GET', `/candidates/${candidate.id}`, {
        token: qaToken,
        projectId: qa.id,
      }),
    )
    expect(promoted.data.status).toBe('PROMOTED')
    expect(Number(promoted.data.promoted_case_id)).toBeGreaterThan(0)
    const createdDevCases = fx.expectOk(
      await fx.request('GET', `/cases?keyword=${encodeURIComponent(`E2E-MT-${fx.runId.toUpperCase()}-C1`)}`, {
        token: devToken,
        projectId: dev.id,
      }),
    )
    expect((createdDevCases.data.items as any[]).length).toBeGreaterThan(0)

    // 2) Self approval is forbidden even for dual DEV/QA owner.
    const dualToken = await fx.login(dualUser.username, dualUser.password, true)
    const selfCandidate = await createCandidate(
      dualToken,
      qa.id,
      candidateDraft(`E2E-MT-${fx.runId.toUpperCase()}-SELF`),
    )
    const selfApprovalId = await submitTransfer(dualToken, qa.id, Number(selfCandidate.id))
    const selfApprove = await fx.request('POST', `/approvals/${selfApprovalId}/approve`, {
      token: dualToken,
      data: { comment: 'self approve' },
    })
    expect(selfApprove.status).toBe(403)
    expect(selfApprove.data?.code).toBe('SELF_APPROVAL_FORBIDDEN')
    const selfStatus = fx.expectOk(
      await fx.request('GET', `/approvals/${selfApprovalId}`, { token: dualToken }),
    )
    expect(selfStatus.data.status).toBe('PENDING')
    // Withdraw cleans candidate state and marks WITHDRAWN.
    const withdraw = fx.expectOk(
      await fx.request('POST', `/approvals/${selfApprovalId}/withdraw`, {
        token: dualToken,
        data: {},
      }),
      'withdraw approval',
    )
    expect(withdraw.data.status).toBe('WITHDRAWN')
    const afterWithdraw = fx.expectOk(
      await fx.request('GET', `/candidates/${selfCandidate.id}`, {
        token: dualToken,
        projectId: qa.id,
      }),
    )
    expect(afterWithdraw.data.status).not.toBe('PROMOTED')

    // 3) Reject path: candidate becomes REJECTED and rejected approval cannot be approved.
    const rejectCandidate = await createCandidate(
      qaToken,
      qa.id,
      candidateDraft(`E2E-MT-${fx.runId.toUpperCase()}-REJ`),
    )
    const rejectApprovalId = await submitTransfer(qaToken, qa.id, Number(rejectCandidate.id))
    const rejected = fx.expectOk(
      await fx.request('POST', `/approvals/${rejectApprovalId}/reject`, {
        token: devToken,
        data: { comment: '属于重复工单' },
      }),
      'reject approval',
    )
    expect(rejected.data.status).toBe('REJECTED')
    const afterReject = fx.expectOk(
      await fx.request('GET', `/candidates/${rejectCandidate.id}`, {
        token: qaToken,
        projectId: qa.id,
      }),
    )
    expect(afterReject.data.status).toBe('REJECTED')
    const approveRejected = await fx.request('POST', `/approvals/${rejectApprovalId}/approve`, {
      token: devToken,
      data: { comment: 'cannot approve rejected' },
    })
    expect(approveRejected.status).toBe(409)

    // 4) STALE drift: ASSET_PUBLISH approval prepared, source prompt changes before decide.
    const staleCode = `E2E_MT_${fx.runId.toUpperCase()}_STALE`
    const stalePrompt = fx.expectOk(
      await fx.request('POST', '/prompts', {
        token: devToken,
        projectId: dev.id,
        data: {
          code: staleCode,
          name: `${fx.prefix}stale prompt`,
          template_type: 'USER_SIMULATOR',
          content: 'STALE_SOURCE_V1 {{user_goal}}',
          scope: 'STAGE',
          changelog: 'v1',
        },
      }),
      'create stale test prompt',
    )
    const stalePromptId = Number(stalePrompt.data.id)
    const staleSubmit = fx.expectOk(
      await fx.request('POST', '/approvals', {
        token: devToken,
        projectId: dev.id,
        data: {
          kind: 'ASSET_PUBLISH',
          resource_type: 'prompt_template',
          resource_id: stalePromptId,
          changelog: 'publish v1',
        },
      }),
      'submit ASSET_PUBLISH for stale test',
    )
    const staleApprovalId = Number(staleSubmit.data.created[0].id)
    fx.expectOk(
      await fx.request('POST', `/prompts/${stalePromptId}/versions`, {
        token: devToken,
        projectId: dev.id,
        data: { content: 'STALE_SOURCE_V2 {{user_goal}}', changelog: 'v2 drift' },
      }),
      'mutate source prompt version to trigger drift',
    )
    const staleApprove = await fx.request('POST', `/approvals/${staleApprovalId}/approve`, {
      token: admin,
      data: { comment: 'try approve stale' },
    })
    expect(staleApprove.status).toBe(409)
    expect(staleApprove.text).toContain('STALE')
    const staleDetail = fx.expectOk(
      await fx.request('GET', `/approvals/${staleApprovalId}`, { token: admin }),
    )
    expect(staleDetail.data.status).toBe('STALE')
    // Original action did not create a domain template.
    const domainTemplates = fx.expectOk(
      await fx.request('GET', `/prompts?keyword=${encodeURIComponent(staleCode)}&page_size=100`, {
        token: admin,
        projectId: qa.id,
      }),
    )
    const leakedDomain = (domainTemplates.data.items as any[]).filter(
      (item) => item.code === staleCode && item.scope_type === 'DOMAIN',
    )
    expect(leakedDomain).toEqual([])
  })

  test('E2E-07 跨阶段 Prompt 共享/改名派生/回滚与筛选重置', async ({ browser }) => {
    const qaLeadToken = await fx.login(qaLead.username, qaLead.password, true)
    const admin = await fx.adminToken()

    // Direct publish path: renamed fork writes back to lineage parent, no duplicate template.
    const beforeParent = fx.expectOk(
      await fx.request('GET', `/prompts/${parentPromptId}`, { token: admin, projectId: qa.id }),
    )
    const beforeVersion = Number(beforeParent.data.current_version)
    const direct = fx.expectOk(
      await fx.request('POST', `/prompts/${directForkId}/publish-to-domain`, {
        token: qaLeadToken,
        projectId: qa.id,
        data: { overwrite_existing: true, changelog: 'direct lineage publish' },
      }),
      'direct publish renamed fork',
    )
    expect(Number(direct.data.id)).toBe(parentPromptId)
    expect(direct.data.code).toBe(parentPromptCode)
    expect(Number(direct.data.current_version)).toBeGreaterThan(beforeVersion)

    const duplicateDirect = fx.expectOk(
      await fx.request('GET', `/prompts?keyword=${encodeURIComponent(`E2E_MT_${fx.runId.toUpperCase()}_FORK1`)}&page_size=100`, {
        token: admin,
        projectId: qa.id,
      }),
    )
    const dupDomain1 = (duplicateDirect.data.items as any[]).filter(
      (item) =>
        item.code === `E2E_MT_${fx.runId.toUpperCase()}_FORK1` &&
        item.scope_type === 'DOMAIN',
    )
    expect(dupDomain1).toEqual([])

    // ASSET_PUBLISH approval path: renamed+edited fork also writes back via lineage (A2-01).
    const beforeApprovalPublish = fx.expectOk(
      await fx.request('GET', `/prompts/${parentPromptId}`, { token: admin, projectId: qa.id }),
    )
    const versionBeforeApproval = Number(beforeApprovalPublish.data.current_version)
    const approvalSubmit = fx.expectOk(
      await fx.request('POST', '/approvals', {
        token: qaLeadToken,
        projectId: qa.id,
        data: {
          kind: 'ASSET_PUBLISH',
          resource_type: 'prompt_template',
          resource_id: approvalForkId,
          overwrite_existing: true,
          changelog: 'approval lineage publish',
        },
      }),
      'submit fork approval publish',
    )
    const approvalId = Number(approvalSubmit.data.created[0].id)
    const decided = fx.expectOk(
      await fx.request('POST', `/approvals/${approvalId}/approve`, {
        token: admin,
        data: { comment: 'approve lineage publish', overwrite_existing: true },
      }),
      'approve lineage publish',
    )
    expect(decided.data.status).toBe('APPROVED')
    expect(Number(decided.data.result_resource_id)).toBe(parentPromptId)

    const parentAfter = fx.expectOk(
      await fx.request('GET', `/prompts/${parentPromptId}`, { token: admin, projectId: qa.id }),
    )
    expect(Number(parentAfter.data.current_version)).toBeGreaterThan(versionBeforeApproval)
    const versions = parentAfter.data.versions as any[]
    expect(versions.some((v) => String(v.content).includes('PARENT_DOMAIN_V2_APPROVAL_PATH'))).toBe(
      true,
    )
    const duplicateApproval = fx.expectOk(
      await fx.request('GET', `/prompts?keyword=${encodeURIComponent(`E2E_MT_${fx.runId.toUpperCase()}_FORK2`)}&page_size=100`, {
        token: admin,
        projectId: qa.id,
      }),
    )
    const dupDomain2 = (duplicateApproval.data.items as any[]).filter(
      (item) =>
        item.code === `E2E_MT_${fx.runId.toUpperCase()}_FORK2` &&
        item.scope_type === 'DOMAIN',
    )
    expect(dupDomain2).toEqual([])

    // A2-05 rollback scope audit: DOMAIN rollback logs domain_id only; STAGE rollback logs project_id only.
    const rollbackParent = fx.expectOk(
      await fx.request('POST', `/prompts/${parentPromptId}/rollback`, {
        token: qaLeadToken,
        projectId: qa.id,
        data: { target_version: 1, changelog: 'domain rollback audit check' },
      }),
      'rollback DOMAIN parent',
    )
    expect(Number(rollbackParent.data.current_version)).toBeGreaterThan(
      Number(parentAfter.data.current_version),
    )
    // STAGE prompt rollback
    const stagePrompt = fx.expectOk(
      await fx.request('POST', '/prompts', {
        token: qaLeadToken,
        projectId: qa.id,
        data: {
          code: `E2E_MT_${fx.runId.toUpperCase()}_STGAUD`,
          name: `${fx.prefix}stage audit prompt`,
          template_type: 'USER_SIMULATOR',
          content: 'STAGE_AUDIT_V1 {{user_goal}}',
          scope: 'STAGE',
        },
      }),
      'create stage audit prompt',
    )
    const stageId = Number(stagePrompt.data.id)
    fx.expectOk(
      await fx.request('POST', `/prompts/${stageId}/versions`, {
        token: qaLeadToken,
        projectId: qa.id,
        data: { content: 'STAGE_AUDIT_V2 {{user_goal}}', changelog: 'v2' },
      }),
      'create stage audit v2',
    )
    fx.expectOk(
      await fx.request('POST', `/prompts/${stageId}/rollback`, {
        token: qaLeadToken,
        projectId: qa.id,
        data: { target_version: 1, changelog: 'stage rollback audit check' },
      }),
      'rollback STAGE prompt',
    )
    await new Promise((resolve) => setTimeout(resolve, 300))
    const audits = fx.expectOk(
      await fx.request('GET', '/audit-logs?action=prompt:rollback&page_size=100', {
        token: admin,
      }),
      'query prompt rollback audit logs',
    )
    const items = (audits.data.items ?? audits.data) as any[]
    const domainAudit = items.find((row) => Number(row.resource_id) === parentPromptId)
    const stageAudit = items.find((row) => Number(row.resource_id) === stageId)
    expect(domainAudit, 'domain rollback audit should exist').toBeTruthy()
    expect(Number(domainAudit.domain_id)).toBe(domain.id)
    expect(domainAudit.project_id ?? null).toBeNull()
    expect(stageAudit, 'stage rollback audit should exist').toBeTruthy()
    expect(Number(stageAudit.project_id)).toBe(qa.id)
    expect(stageAudit.domain_id ?? null).toBeNull()

    // Cross-domain prompt is invisible to this domain's member.
    const crossDomain = await fx.request('GET', `/prompts/${otherDomainPromptId}`, {
      token: qaLeadToken,
      projectId: qa.id,
    })
    fx.expectDenied(crossDomain, [403, 404])
    const crossSearch = fx.expectOk(
      await fx.request(
        'GET',
        `/prompts?keyword=${encodeURIComponent(`E2E_MT_${fx.runId.toUpperCase()}_OTHER`)}&page_size=100`,
        { token: qaLeadToken, projectId: qa.id },
      ),
    )
    expect(
      (crossSearch.data.items as any[]).some((item) => Number(item.id) === otherDomainPromptId),
    ).toBe(false)

    // UI: creating a template and forking after filtering resets filters and keeps new detail selected.
    const ctx = await fx.newContext(browser, qaLead, { projectCode: qa.code })
    const page = ctx.page
    await page.goto(`/p/${qa.code}/prompts`)
    await expect(page.getByRole('heading', { name: 'Prompt 资产' })).toBeVisible()
    const keywordInput = page.getByPlaceholder('搜索编码 / 名称（分号分隔多词）')
    await keywordInput.fill(parentPromptCode)
    await keywordInput.press('Enter')
    await expect(page.getByRole('button').filter({ hasText: parentPromptCode }).first()).toBeVisible()

    const createdCode = `E2E_MT_${fx.runId.toUpperCase()}_UICREATE`
    await page.getByRole('button', { name: /新建模板/ }).click()
    const modal = page.locator('[role="dialog"]').filter({ hasText: '新建 Prompt 模板' })
    await expect(modal).toBeVisible()
    await modal.getByPlaceholder('SIM_MY_SCENARIO').fill(createdCode)
    await modal.getByPlaceholder('我的模拟器模板').fill(`${fx.prefix}UI created`)
    await modal.locator('textarea').fill('UI_CREATED_TEMPLATE {{user_goal}} content')
    await modal.getByRole('button', { name: '创建模板' }).click()
    await expect(page.getByText(`模板 ${createdCode} 已创建`)).toBeVisible()
    await expect(keywordInput).toHaveValue('')
    await expect(page.getByRole('heading', { name: `${fx.prefix}UI created` })).toBeVisible()
    await expect(page.getByText(createdCode).first()).toBeVisible()

    // Fork after filtering resets keyword and keeps the new fork selected.
    await keywordInput.fill(parentPromptCode)
    await keywordInput.press('Enter')
    await page.getByRole('button').filter({ hasText: parentPromptCode }).first().click()
    await expect(page.getByRole('heading', { name: `${fx.prefix}parent domain prompt` })).toBeVisible()
    await page.getByRole('button', { name: '复制到本团队', exact: true }).click()
    const forkModal = page.locator('[role="dialog"]').filter({ hasText: '复制到本团队独立使用' })
    await expect(forkModal).toBeVisible()
    const forkCode = `E2E_MT_${fx.runId.toUpperCase()}_UIFORK`
    await forkModal.locator('input').first().fill(forkCode)
    await forkModal.getByRole('button', { name: '确认复制' }).click()
    await expect(page.getByText('已复制到本团队独立使用')).toBeVisible()
    await expect(keywordInput).toHaveValue('')
    await expect(page.getByText(forkCode).first()).toBeVisible()
    await expect(page.locator('body')).toContainText(forkCode)
  })
})
