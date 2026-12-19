import { spawnSync } from 'node:child_process'
import { readFileSync } from 'node:fs'
import path from 'node:path'
import { expect, test, type APIRequestContext, type Page } from '@playwright/test'

/**
 * 静态多轮逐轮打分端到端验收（真实后端 + Mock LLM 8001 + Mock Target 8002 + Vite 5173）。
 *
 * 覆盖：
 * 1) 真实登录 → 调试工作台 → 点击「试运行（不保存）」触发两轮真实 Agent 交互与逐轮裁判；
 * 2) 校验后端真实落库与 REST 返回的 TurnTrace 5 列、JudgeResult.turn_index 与逐轮 Prompt；
 * 3) 真实点击 Trace 视图：对话气泡、对照、判分矩阵（含展开 T1/T2）、右侧抽屉按轮切换 Prompt/原始返回；
 * 4) 全程无控制台报错 / 5xx，结束后清理临时用例与执行记录。
 */

const PROJECT_CODE = process.env.E2E_PROJECT_CODE ?? 'ask-bill-dev'
const BACKEND_ENV_PATH = path.resolve(process.cwd(), '../backend/.env')
const BACKEND_PYTHON = path.resolve(process.cwd(), '../backend/.venv/Scripts/python.exe')

const TURN1_QUERY = '帮我查下 13800138000 在 2026-10 的账单总额和费用明细'
const TURN2_QUERY = '那这笔账单里流量超套了多少钱？'
const TURN1_EXPECTED = '手机号 13800138000 在 2026-10 的账单总额为 ¥268.50，共 4 项费用。'
const TURN2_EXPECTED = '国内流量超套 9 GB，超套费 ¥27.00。'
const SESSION_EXPECTED = '两轮均围绕手机号 13800138000：账单总额 ¥268.50，超套费 ¥27.00。'
const JUDGE_REASON = '金额、笔数与底层 Raw DB Data 完全一致'

function migrationUrl(): string {
  const raw = readFileSync(BACKEND_ENV_PATH, 'utf8')
  const match = raw.match(/^MIGRATION_DATABASE_URL=(.+)$/m)
  const url = (match?.[1] ?? 'postgresql+psycopg://postgres:postgres@127.0.0.1:5432/batch_test_master').trim()
  return url.replace(/^postgresql\+psycopg:\/\//, 'postgresql://')
}

function cleanupCaseArtifacts(caseId: number | null): void {
  if (!caseId) return
  const script = `
import sys
import psycopg

case_id = int(sys.argv[1])
url = sys.argv[2]
with psycopg.connect(url) as conn:
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM execution_record WHERE case_id = %s", (case_id,))
        execution_ids = [row[0] for row in cur.fetchall()]
        if execution_ids:
            cur.execute("DELETE FROM fact_result WHERE execution_id = ANY(%s)", (execution_ids,))
            cur.execute("DELETE FROM judge_result WHERE execution_id = ANY(%s)", (execution_ids,))
            cur.execute("DELETE FROM turn_trace WHERE execution_id = ANY(%s)", (execution_ids,))
            cur.execute("DELETE FROM execution_record WHERE id = ANY(%s)", (execution_ids,))
        cur.execute("DELETE FROM case_execution_stat WHERE case_id = %s", (case_id,))
        cur.execute("DELETE FROM test_case_revision WHERE case_id = %s", (case_id,))
        cur.execute("DELETE FROM sys_audit_log WHERE resource_id = %s AND resource IN ('test_case', 'case')", (str(case_id),))
        cur.execute("DELETE FROM test_case WHERE id = %s", (case_id,))
    conn.commit()
`
  const result = spawnSync(BACKEND_PYTHON, ['-c', script, String(caseId), migrationUrl()], {
    encoding: 'utf8',
  })
  if (result.status !== 0) {
    console.warn(`清理临时用例 ${caseId} 失败: ${result.stderr || result.stdout}`)
  }
}

async function apiLogin(request: APIRequestContext): Promise<string> {
  const response = await request.post('/api/v1/auth/login', {
    data: { username: 'admin', password: 'admin123' },
  })
  expect(response.ok(), await response.text()).toBeTruthy()
  return (await response.json()).access_token as string
}

async function apiJson(
  request: APIRequestContext,
  token: string,
  url: string,
  method = 'GET',
  data?: unknown,
) {
  const response = await request.fetch(url, {
    method,
    headers: {
      Authorization: `Bearer ${token}`,
      'X-Project-Code': PROJECT_CODE,
      ...(data === undefined ? {} : { 'Content-Type': 'application/json' }),
    },
    ...(data === undefined ? {} : { data }),
  })
  return response
}

async function loginViaUi(page: Page): Promise<void> {
  await page.goto('/login')
  await page.locator('#username').fill('admin')
  await page.locator('#password').fill('admin123')
  await page.getByRole('button', { name: '进入控制台' }).click()
  await expect(page).not.toHaveURL(/\/login/)
}

test('STATIC_MULTI 真实两轮逐轮打分与 Trace 页面完整点击验收', async ({ page, request }) => {
  test.setTimeout(120_000)
  const consoleErrors: string[] = []
  const badResponses: string[] = []
  page.on('console', (message) => {
    if (message.type() === 'error') consoleErrors.push(message.text())
  })
  page.on('response', (response) => {
    if (response.status() >= 500) badResponses.push(`${response.status()} ${response.url()}`)
  })

  const token = await apiLogin(request)
  const envResponse = await apiJson(request, token, '/api/v1/environments?page_size=200')
  expect(envResponse.ok(), await envResponse.text()).toBeTruthy()
  const envBody = await envResponse.json()
  const environment = (envBody.items as Array<Record<string, unknown>>).find(
    (item) => item.code === 'QA-MOCK-JSON' && item.is_active !== false,
  )
  expect(environment, '未找到 Mock 环境 QA-MOCK-JSON').toBeTruthy()

  const modelResponse = await apiJson(request, token, '/api/v1/models?page_size=200')
  expect(modelResponse.ok(), await modelResponse.text()).toBeTruthy()
  const modelBody = await modelResponse.json()
  const judgeModel = (modelBody.items as Array<Record<string, unknown>>).find(
    (item) =>
      String(item.role).toUpperCase() === 'JUDGE' &&
      item.is_active !== false &&
      item.code === 'MOCK-JUDGE',
  )
  expect(judgeModel, '未找到 Mock 裁判模型 MOCK-JUDGE').toBeTruthy()

  const stamp = `${Date.now()}`.slice(-9)
  const caseCode = `E2E-STATIC-${stamp}`
  let caseId: number | null = null
  let executionId: number | null = null
  try {
    const createResponse = await apiJson(request, token, '/api/v1/cases', 'POST', {
      code: caseCode,
      name: `E2E 静态多轮逐轮打分 ${stamp}`,
      case_type: 'STATIC_MULTI',
      status: 'ACTIVE',
      priority: 'P2',
      environment_id: environment!.id,
      grading_mode: 'LEGACY',
      request_variables: { userid: '13800138000', custid: 'C0001' },
      turns: [
        {
          query: TURN1_QUERY,
          expected_answer: TURN1_EXPECTED,
          expected_rules: {
            amounts: [{ label: '账单总额', value: 268.5, tolerance: 0.01 }],
            counts: [{ label: '费用项数', value: 4 }],
          },
          notes: '第一轮核对账单总额与费用项数',
        },
        {
          query: TURN2_QUERY,
          expected_answer: TURN2_EXPECTED,
          expected_rules: {
            amounts: [{ label: '超套费', value: 27.0, tolerance: 0.01 }],
            must_contain: ['超套'],
          },
          notes: '第二轮核对流量超套费',
        },
      ],
      session_expected: {
        expected_answer: SESSION_EXPECTED,
        expected_rules: {
          amounts: [
            { label: '账单总额', value: 268.5, tolerance: 0.01 },
            { label: '超套费', value: 27.0, tolerance: 0.01 },
          ],
        },
      },
      fail_fast: false,
      judge_model_ids: [judgeModel!.id],
      judge_strategy: 'AVG',
      pass_threshold: 60,
    })
    expect(createResponse.ok(), await createResponse.text()).toBeTruthy()
    const createdCase = await createResponse.json()
    caseId = Number(createdCase.id)

    await loginViaUi(page)
    await page.goto(`/p/${PROJECT_CODE}/cases/${caseId}/debug`)
    await expect(page.getByRole('heading', { name: '调试工作台' })).toBeVisible()
    const runButton = page.getByRole('button', { name: /试运行（不保存）/ })
    await expect(runButton).toBeEnabled({ timeout: 30_000 })

    const debugResponsePromise = page.waitForResponse(
      (response) =>
        response.url().includes(`/api/v1/cases/${caseId}/debug`) &&
        response.request().method() === 'POST',
      { timeout: 60_000 },
    )
    await runButton.click()
    const debugResponse = await debugResponsePromise
    expect(debugResponse.status(), await debugResponse.text()).toBe(200)
    const execution = await debugResponse.json()
    executionId = Number(execution.id)
    expect(execution.status).toBe('PASS')
    expect(execution.pass_flag).toBe(true)

    // ---- 后端真实落库与 REST 契约校验 ----
    const detailResponse = await apiJson(request, token, `/api/v1/executions/${executionId}`)
    expect(detailResponse.ok(), await detailResponse.text()).toBeTruthy()
    const detail = await detailResponse.json()
    expect(detail.turns).toHaveLength(2)
    expect(detail.pass_flag).toBe(true)
    expect(detail.total_score).toBe(94)
    expect(detail.judge_result.scoring_scope).toBe('PER_TURN')
    expect(detail.judge_result.turn_count).toBe(2)
    expect(detail.judge_result.turn_scores).toEqual([94, 94])
    expect(detail.judge_result.judge_count).toBe(1)
    for (const turn of detail.turns) {
      expect(turn.judge_score).toBe(94)
      expect(turn.judge_pass).toBe(true)
      expect(Object.keys(turn.dimension_scores).sort()).toEqual([
        'data_accuracy',
        'goal_completion',
        'logic_consistency',
        'tone_clarity',
      ])
      expect(turn.judge_reason).toContain(JUDGE_REASON)
      expect(Array.isArray(turn.error_tags)).toBe(true)
    }
    expect(
      (detail.judges as Array<Record<string, unknown>>)
        .map((item) => Number(item.turn_index))
        .sort((a, b) => a - b),
    ).toEqual([1, 2])
    expect(
      (detail.rule_result.checks as Array<Record<string, unknown>>).some((check) =>
        String(check.label).startsWith('会话级 · '),
      ),
    ).toBe(true)

    const rawResponse = await apiJson(request, token, `/api/v1/executions/${executionId}/raw`)
    expect(rawResponse.ok(), await rawResponse.text()).toBeTruthy()
    const raw = await rawResponse.json()
    const prompts = new Map<number, string>(
      (raw.turns as Array<Record<string, unknown>>).map((item) => [
        Number(item.turn),
        String(item.judge_prompt ?? ''),
      ]),
    )
    expect(prompts.get(1)).toContain('第 1 / 2 轮')
    expect(prompts.get(2)).toContain('第 2 / 2 轮')
    expect(prompts.get(1)).not.toContain('第 2 / 2 轮')
    expect(
      (raw.judges as Array<Record<string, unknown>>)
        .map((item) => Number(item.turn_index))
        .sort((a, b) => a - b),
    ).toEqual([1, 2])

    // ---- 真实页面点击：进入 Trace 视图 ----
    await expect(page.getByText(/试运行结果|第 1 次试运行|PASS/).first()).toBeVisible()
    await page.getByRole('button', { name: /查看完整轨迹/ }).click()
    await expect(page).toHaveURL(new RegExp(`/traces/${executionId}`))
    await expect(page.getByRole('button', { name: '判分', exact: true })).toBeVisible()

    // 1) 对话轮次（气泡）：T1/T2 都有真实分数与通过状态
    await expect(page.getByRole('button', { name: '对话', exact: true })).toHaveAttribute(
      'aria-pressed',
      'true',
    )
    for (const index of [1, 2]) {
      const item = page.locator(`.turn-item[data-turn="${index}"]`)
      await expect(item).toBeVisible()
      await expect(item.locator('.stat-pill').first()).toContainText('通过')
      await expect(item.locator('.lk-judge .score')).toHaveText('94')
      await expect(item.locator('.bbubble-user')).toContainText(
        index === 1 ? '账单总额和费用明细' : '流量超套了多少钱',
      )
    }

    // 2) 对照模式：逐轮期望 vs 实际与得分
    await page.getByRole('button', { name: '对照', exact: true }).click()
    await expect(page.locator('.cmpcard')).toHaveCount(2)
    const compare1 = page.locator('.cmpcard').nth(0)
    await expect(compare1).toContainText('T1')
    await expect(compare1).toContainText('268.50')
    await expect(compare1).toContainText('共 4 项费用')
    await expect(compare1.locator('.cscore')).toContainText('94')
    const compare2 = page.locator('.cmpcard').nth(1)
    await expect(compare2).toContainText('T2')
    await expect(compare2).toContainText('27.00')
    await expect(compare2).toContainText('超套')
    await expect(compare2.locator('.cscore')).toContainText('94')

    // 3) 判分页：矩阵 T1/T2、四维热力分、均分汇总行、展开 T1/T2 行
    await page.getByRole('button', { name: '判分', exact: true }).click()
    const row1 = page.locator('tr.heat-row[data-jrow="1"]')
    const row2 = page.locator('tr.heat-row[data-jrow="2"]')
    await expect(row1).toContainText('T1')
    await expect(row2).toContainText('T2')
    for (const row of [row1, row2]) {
      await expect(row.locator('td.gate').nth(0).locator('.cell')).toHaveText('2/2')
      await expect(row.locator('td').nth(5)).toContainText('40')
      await expect(row.locator('td').nth(6)).toContainText('28')
      await expect(row.locator('td').nth(7)).toContainText('18')
      await expect(row.locator('td').nth(8)).toContainText('8')
      await expect(row.locator('.cell.total')).toHaveText('94')
    }
    const summary = page.locator('tr.sum')
    await expect(summary).toContainText('均分')
    await expect(summary.locator('.cell.total')).toHaveText('94.0')
    await expect(summary).toContainText('2/2 通过')

    await row2.click()
    const expanded2 = page.locator('tr.heat-row[data-jrow="2"] + tr.jx')
    await expect(expanded2).toBeVisible()
    await expect(expanded2).toContainText('轮次级')
    await expect(expanded2).toContainText('裁判理由')
    await expect(expanded2).toContainText(JUDGE_REASON)
    await expect(expanded2).toContainText('27.00')

    await row1.click()
    const expanded1 = page.locator('tr.heat-row[data-jrow="1"] + tr.jx')
    await expect(expanded1).toBeVisible()
    await expect(expanded1).toContainText('轮次级')
    await expect(expanded1).toContainText(JUDGE_REASON)
    await expect(expanded1).toContainText('268.50')

    // 4) 右侧抽屉：T1 评分详情 → 顶部切换 T2 → 证据 · 流程裁决 Prompt/原始返回切换
    await expanded1.getByRole('button', { name: '评分详情' }).click()
    const drawer = page.locator('aside.drawer')
    await expect(drawer).toBeVisible()
    await expect(drawer.locator('.dr-id')).toHaveText('T1')
    await expect(drawer.locator('.djv-model')).toContainText('Mock')
    const drawerRows = drawer.locator('.dr-payload .djrow')
    await expect(drawerRows).toHaveCount(2)
    await drawerRows.nth(0).click()
    await drawerRows.nth(1).click()
    await expect(drawer).toContainText('第 1 / 2 轮')
    await expect(drawer).not.toContainText('第 2 / 2 轮')
    await expect(drawer).toContainText('total_score')
    const tokens1 = await drawer
      .locator('.dkv .kv')
      .filter({ hasText: '裁判 tokens' })
      .textContent()

    await drawer.locator('.dr-turns button').filter({ hasText: 'T2' }).click()
    await expect(drawer.locator('.dr-id')).toHaveText('T2')
    await expect(drawer.locator('.djv-model')).toContainText('Mock')
    await expect(drawer).toContainText('第 2 / 2 轮')
    await expect(drawer).not.toContainText('第 1 / 2 轮')
    await expect(drawer).toContainText('total_score')
    const tokens2 = await drawer
      .locator('.dkv .kv')
      .filter({ hasText: '裁判 tokens' })
      .textContent()
    expect(tokens2).not.toBe(tokens1)

    await drawer.locator('.dr-seg button').filter({ hasText: '证据' }).click()
    await drawer.locator('.dtabs button').filter({ hasText: '流程裁决' }).click()
    await expect(drawer).toContainText('流程裁决')
    const evidenceRows = drawer.locator('.dr-payload .djrow')
    const promptRow = evidenceRows.filter({ hasText: '发送的裁决 Prompt' })
    if ((await promptRow.getAttribute('aria-expanded')) !== 'true') await promptRow.click()
    const rawRow = evidenceRows.filter({ hasText: '裁判原始返回' })
    if ((await rawRow.getAttribute('aria-expanded')) !== 'true') await rawRow.click()
    await expect(drawer).toContainText('第 2 / 2 轮')
    await expect(drawer).not.toContainText('第 1 / 2 轮')
    await expect(drawer).toContainText('total_score')

    await drawer.locator('.dr-turns button').filter({ hasText: 'T1' }).click()
    await expect(drawer.locator('.dr-id')).toHaveText('T1')
    await expect(drawer).toContainText('第 1 / 2 轮')
    await expect(drawer).not.toContainText('第 2 / 2 轮')

    expect(consoleErrors, consoleErrors.join('\n')).toEqual([])
    expect(badResponses, badResponses.join('\n')).toEqual([])
  } finally {
    cleanupCaseArtifacts(caseId)
  }
})
