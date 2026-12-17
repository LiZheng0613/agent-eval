import { expect, test, type Page, type Route } from '@playwright/test'
import { defaultWorkbenchConfig } from '../src/utils/caseWorkbench'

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

test('R2-D16 全局 /approvals 读请求不携带无关 X-Project-Id', async ({ page }) => {
  await seedAuth(page, { username: 'admin', password: 'admin123' }, 'ask-bill-dev')
  const headers: Array<string | undefined> = []
  await page.route('**/api/v1/approvals**', async (route: Route) => {
    if (route.request().method() === 'GET') {
      headers.push(route.request().headers()['x-project-id'])
      await route.continue()
      return
    }
    await route.continue()
  })
  await page.goto('/approvals')
  await expect(page.getByRole('heading', { name: '审批中心' })).toBeVisible()
  await page.waitForLoadState('networkidle')
  expect(headers.length).toBeGreaterThan(0)
  expect(headers.every((value) => value === undefined)).toBe(true)
})

test('R2-A48 环境绑定 Telemetry Provider 保存成功', async ({ page }) => {
  await seedAuth(page, { username: 'admin', password: 'admin123' }, 'ask-bill-dev')
  const provider = {
    id: 55,
    code: 'TELEM-E2E',
    name: '回填底座 E2E',
    scope_type: 'STAGE',
    provider_type: 'HTTP_PUSH',
    base_url: 'http://127.0.0.1:8002',
    health_path: '/health',
    is_active: true,
    deprecated_at: null,
    description: 'E2E provider',
  }
  let posted: Record<string, unknown> | null = null
  await page.route(/\/api\/v1\/telemetry-providers(\?.*)?$/, async (route) => {
    if (route.request().method() === 'GET') {
      await route.fulfill({ json: { items: [provider], total: 1, page: 1, page_size: 200 } })
      return
    }
    await route.fulfill({ json: provider })
  })
  await page.route(/\/api\/v1\/environments(\?.*)?$/, async (route) => {
    if (route.request().method() === 'GET') {
      await route.fulfill({ json: { items: [], total: 0, page: 1, page_size: 20 } })
      return
    }
    if (route.request().method() === 'POST') {
      posted = route.request().postDataJSON() as Record<string, unknown>
      const body = posted
      await route.fulfill({
        status: 200,
        json: {
          id: 999,
          code: body.code,
          name: body.name,
          description: body.description ?? null,
          base_url: body.base_url,
          health_path: body.health_path,
          api_method: body.api_method,
          api_path: body.api_path,
          is_stream: Boolean(body.is_stream),
          timeout_seconds: body.timeout_seconds,
          max_concurrency: body.max_concurrency,
          verify_ssl: Boolean(body.verify_ssl),
          is_active: true,
          visibility: body.visibility ?? 'PERSONAL',
          telemetry_provider_id: body.telemetry_provider_id ?? null,
          telemetry_binding: body.telemetry_binding ?? null,
          variables: [],
          pre_hooks: null,
          session_mode: body.session_mode ?? 'SERVER_RETURNED',
        },
      })
      return
    }
    await route.fulfill({ json: {} })
  })
  await page.route('**/api/v1/approvals/pending-map**', (route) =>
    route.fulfill({ json: { items: {} } }),
  )
  await page.goto('/p/ask-bill-dev/settings?tab=environments')
  await expect(page.getByRole('heading', { name: '环境与模型' })).toBeVisible()
  await page.getByRole('button', { name: '新建环境' }).first().click()
  const dialog = page.locator('[role="dialog"]')
  await expect(dialog).toBeVisible()
  await dialog.getByPlaceholder('QA-MOCK').fill('R2E2E-ENV')
  await dialog.getByPlaceholder('QA Mock 环境').fill('E2E 环境')
  await dialog.locator('select').filter({ hasText: 'TELEM-E2E' }).selectOption('55')
  await dialog.getByRole('button', { name: '创建环境' }).click()
  await expect.poll(() => posted?.telemetry_provider_id).toBe(55)
  expect(posted?.code).toBe('R2E2E-ENV')
  await expect(page.getByText('环境 R2E2E-ENV 已创建')).toBeVisible()
})

test('R2-A50 / R2-D06 模板超过 200 条时新建/编辑/发版本/回滚保持当前选中', async ({ page }) => {
  await seedAuth(page, { username: 'admin', password: 'admin123' }, 'ask-bill-dev')
  const now = '2026-12-17T10:00:00'
  const items = Array.from({ length: 220 }, (_, index) => ({
    id: 1000 + index,
    code: `TPL-${index}`,
    name: `模板 ${index}`,
    template_type: 'USER_SIMULATOR',
    description: null,
    current_version: 1,
    ref_count: 0,
    is_builtin: false,
    is_active: true,
    scope_type: 'STAGE',
    project_id: 1,
    domain_id: 1,
    forked_from_id: null,
    forked_from_version: null,
    deprecated_at: null,
    upstream_updated: false,
    upstream_version: null,
    created_at: now,
    updated_at: now,
  }))
  const makeDetail = (item: (typeof items)[number], versions: unknown[]) => ({
    ...item,
    versions,
  })
  const firstDetail = makeDetail(items[0], [
    {
      id: 1,
      version: 1,
      content: '初始模板内容 v1',
      variables: [],
      changelog: '初始版本',
      created_by: 'admin',
      created_at: now,
    },
  ])
  let createdDetail: Record<string, unknown> | null = null
  let rollbackBody: Record<string, unknown> | null = null
  const listItems = () =>
    createdDetail
      ? [{ ...createdDetail, versions: undefined }, ...items].slice(0, 50)
      : items.slice(0, 50)
  await page.route('**/api/v1/approvals/pending-map**', (route) =>
    route.fulfill({ json: { items: {} } }),
  )
  await page.route('**/api/v1/prompts**', async (route: Route) => {
    const request = route.request()
    const url = new URL(request.url())
    const path = url.pathname
    const method = request.method()
    if (method === 'GET' && /\/api\/v1\/prompts$/.test(path)) {
      const pageNo = Number(url.searchParams.get('page') || 1)
      const pageSize = Number(url.searchParams.get('page_size') || 50)
      const all = createdDetail
        ? [{ ...createdDetail, versions: undefined }, ...items]
        : items
      const pageItems = pageNo === 1 ? listItems() : all.slice((pageNo - 1) * pageSize, pageNo * pageSize)
      await route.fulfill({
        json: { items: pageItems, total: all.length, page: pageNo, page_size: pageSize },
      })
      return
    }
    if (method === 'POST' && /\/api\/v1\/prompts$/.test(path)) {
      const body = request.postDataJSON() as Record<string, unknown>
      const base = {
        ...items[0],
        id: 9001,
        code: String(body.code),
        name: String(body.name),
        template_type: String(body.template_type || 'USER_SIMULATOR'),
        description: (body.description as string | null) ?? null,
        current_version: 1,
      }
      createdDetail = makeDetail(base, [
        {
          id: 90011,
          version: 1,
          content: String(body.content),
          variables: [],
          changelog: String(body.changelog || '初始版本'),
          created_by: 'admin',
          created_at: now,
        },
      ]) as unknown as Record<string, unknown>
      await route.fulfill({ json: createdDetail })
      return
    }
    if (createdDetail && method === 'GET' && path.endsWith('/prompts/9001')) {
      await route.fulfill({ json: createdDetail })
      return
    }
    if (createdDetail && method === 'PUT' && path.endsWith('/prompts/9001')) {
      const body = request.postDataJSON() as Record<string, unknown>
      createdDetail = { ...createdDetail, name: String(body.name ?? createdDetail.name) }
      await route.fulfill({ json: createdDetail })
      return
    }
    if (createdDetail && method === 'POST' && path.endsWith('/prompts/9001/versions')) {
      const body = request.postDataJSON() as Record<string, unknown>
      const versions = [...((createdDetail.versions as Array<Record<string, unknown>>) ?? [])]
      const next = Math.max(...versions.map((item) => Number(item.version))) + 1
      versions.push({
        id: 90011 + next,
        version: next,
        content: String(body.content),
        variables: [],
        changelog: String(body.changelog || ''),
        created_by: 'admin',
        created_at: now,
      })
      createdDetail = { ...createdDetail, current_version: next, versions }
      await route.fulfill({ json: createdDetail })
      return
    }
    if (createdDetail && method === 'POST' && path.endsWith('/prompts/9001/rollback')) {
      rollbackBody = request.postDataJSON() as Record<string, unknown>
      const versions = [...((createdDetail.versions as Array<Record<string, unknown>>) ?? [])]
      const target = versions.find((item) => Number(item.version) === Number(rollbackBody?.target_version))
      const next = Math.max(...versions.map((item) => Number(item.version))) + 1
      versions.push({
        id: 90011 + next,
        version: next,
        content: String(target?.content ?? ''),
        variables: [],
        changelog: String(rollbackBody?.changelog ?? ''),
        created_by: 'admin',
        created_at: now,
      })
      createdDetail = { ...createdDetail, current_version: next, versions }
      await route.fulfill({ json: createdDetail })
      return
    }
    if (method === 'GET' && /\/api\/v1\/prompts\/\d+$/.test(path)) {
      const id = Number(path.split('/').pop())
      const item = items.find((row) => row.id === id)
      await route.fulfill({ json: item ? makeDetail(item, firstDetail.versions) : firstDetail })
      return
    }
    await route.fulfill({ json: { items: [] } })
  })
  await page.goto('/p/ask-bill-dev/prompts')
  await expect(page.getByRole('heading', { name: 'Prompt 资产' })).toBeVisible()
  await expect(page.getByText(/共 220 条/)).toBeVisible()

  await page.getByRole('button', { name: '新建模板' }).click()
  let dialog = page.locator('[role="dialog"]')
  await dialog.getByPlaceholder('SIM_MY_SCENARIO').fill('R2E2E')
  await dialog.getByPlaceholder('我的模拟器模板').fill('E2E 新模板')
  await dialog.locator('textarea').first().fill('E2E 模板初始内容足够长 {{ user_goal }}')
  await dialog.getByRole('button', { name: '创建模板' }).click()
  await expect(page.locator('h2', { hasText: 'E2E 新模板' })).toBeVisible()
  await expect(page.getByText('R2E2E').first()).toBeVisible()

  await page.getByRole('button', { name: '编辑', exact: true }).click()
  dialog = page.locator('[role="dialog"]')
  await dialog.locator('input').first().fill('E2E 新模板-改')
  await dialog.getByRole('button', { name: '保存', exact: true }).click()
  await expect(page.locator('h2', { hasText: 'E2E 新模板-改' })).toBeVisible()

  await page.getByRole('button', { name: '发布新版本', exact: true }).click()
  dialog = page.locator('[role="dialog"]')
  await dialog.locator('textarea').fill('E2E 模板第二版内容足够长')
  await dialog.getByRole('button', { name: '发布新版本', exact: true }).click()
  await expect(page.locator('h2', { hasText: 'E2E 新模板-改' })).toBeVisible()
  await expect(page.getByText('v2').first()).toBeVisible()

  const rollbackButton = page.getByRole('button', { name: '回滚到此版本' }).first()
  await expect(rollbackButton).toBeVisible()
  await rollbackButton.click()
  dialog = page.locator('[role="alertdialog"]')
  await dialog.getByRole('button', { name: '确认回滚' }).click()
  await expect.poll(() => rollbackBody?.target_version).toBe(1)
  await expect(page.locator('h2', { hasText: 'E2E 新模板-改' })).toBeVisible()
  await expect(page.getByText('v3').first()).toBeVisible()
})

test('R2-A17 / R2-A14 MULTI_SELECT 单选项分面高亮、命中与取消', async ({ page }) => {
  await seedAuth(page, { username: 'admin', password: 'admin123' }, 'ask-bill-dev')
  const viewConfig = {
    ...defaultWorkbenchConfig(),
    explorer: { visible: true, facetField: 'custom:audience', showTags: false },
  }
  const view = {
    id: 10,
    owner_user_id: 1,
    scope: 'PERSONAL',
    name: '受众视图',
    description: null,
    config: viewConfig,
    created_by: 'admin',
    updated_by: 'admin',
    is_default: true,
  }
  const field = {
    id: 1,
    key: 'audience',
    label: '受众',
    field_type: 'MULTI_SELECT',
    options: [
      { value: 'A', label: '企业' },
      { value: 'B', label: '个人' },
    ],
    required: false,
    applies_to: 'ALL',
    show_in_list: true,
    sort_order: 1,
    is_system: false,
    is_active: true,
    deleted_at: null,
  }
  const listCalls: Array<Record<string, string>> = []
  await page.route('**/api/v1/cases**', async (route: Route) => {
    const url = new URL(route.request().url())
    if (url.pathname === '/api/v1/cases/fields') {
      await route.fulfill({ json: [field] })
      return
    }
    if (url.pathname === '/api/v1/cases/views') {
      await route.fulfill({ json: [view] })
      return
    }
    if (url.pathname === '/api/v1/cases/views/default') {
      await route.fulfill({ json: { view_id: 10, view } })
      return
    }
    if (url.pathname === '/api/v1/cases/facets') {
      await route.fulfill({
        json: {
          facet_field: url.searchParams.get('facet_field') || 'custom:audience',
          items: [
            { value: 'A', count: 2 },
            { value: 'B', count: 1 },
            { value: '未设置', count: 1 },
          ],
          tags: [],
          total: 3,
        },
      })
      return
    }
    if (url.pathname === '/api/v1/cases' && route.request().method() === 'GET') {
      const query: Record<string, string> = {}
      url.searchParams.forEach((value, key) => {
        query[key] = value
      })
      listCalls.push(query)
      await route.fulfill({
        json: { items: [], total: 0, page: 1, page_size: 20 },
      })
      return
    }
    await route.continue()
  })
  await page.goto('/p/ask-bill-dev/cases')
  await expect(page.getByRole('heading', { name: '用例资产' })).toBeVisible()
  const facetRow = page.locator('.case-explorer-row', { hasText: '企业' })
  await expect(facetRow).toBeVisible()
  await facetRow.click()
  await expect(facetRow).toHaveClass(/is-active/)
  await expect
    .poll(() => listCalls.map((call) => call.custom_filters).filter(Boolean).length)
    .toBeGreaterThan(0)
  const matched = listCalls.find((call) => call.custom_filters)
  expect(JSON.parse(matched!.custom_filters)).toEqual({ audience: 'A' })
  // 再次点击同一桶取消筛选，恢复“全部用例”高亮。
  await facetRow.click()
  await expect(page.locator('.case-explorer-row', { hasText: '全部用例' })).toHaveClass(
    /is-active/,
  )
  const last = listCalls[listCalls.length - 1]
  expect(last.custom_filters ?? '').toBe('')
})

test('R2-A49 / R2-D15 BatchFailure 时间窗与跨任务切换下钻', async ({ page }) => {
  await seedAuth(page, { username: 'admin', password: 'admin123' }, 'ask-bill-dev')
  await page.route('**/api/v1/stats/batch-failures**', (route) => {
    const url = new URL(route.request().url())
    const range = url.searchParams.get('range') || '24h'
    const failures = range === '7d' ? 21 : 26
    route.fulfill({
      json: {
        generated_at: '2026-12-17T15:00:00',
        range,
        environment_id: null,
        issue_types: [],
        summary: {
          failures,
          cases: failures,
          tasks: 2,
          failure_rate: 12,
          pending: failures,
          unassigned: 2,
          recurring: 0,
          mttr_hours: 1,
          deltas: { failures: 0, cases: 0, tasks: 0, failure_rate: 0, pending: 0, recurring: 0 },
        },
        new_vs_recurring: { new: failures, recurring: 0 },
        trend: [],
        composition: [{ issue_type: 'UNKNOWN', count: failures, ratio: 1 }],
        clusters: [
          {
            id: 'UNKNOWN|演示|FAIL',
            issue_type: 'UNKNOWN',
            tag: '演示',
            title: '待定位 · 演示',
            signature: 'FAIL',
            error_code: 'FAIL',
            failures,
            cases: failures,
            tasks: 2,
            open: failures,
            unassigned: 2,
            owners: ['admin'],
            trend: [],
            trend_pct: 0,
            first_seen: '2026-12-10T09:00:00',
            last_seen: '2026-12-17T14:00:00',
            samples: [
              {
                execution_id: 1,
                case_id: 11,
                case_code: 'CASE-11',
                case_name: '用例 11',
                task_id: 101,
                task_code: 'TASK-101',
                task_name: '任务 101',
                owner: 'admin',
                failures: 2,
                last_failed_at: '2026-12-17T14:00:00',
                stage: 'UNASSIGNED',
              },
              {
                execution_id: 2,
                case_id: 12,
                case_code: 'CASE-12',
                case_name: '用例 12',
                task_id: 202,
                task_code: 'TASK-202',
                task_name: '任务 202',
                owner: 'admin',
                failures: 2,
                last_failed_at: '2026-12-17T14:00:00',
                stage: 'UNASSIGNED',
              },
            ],
          },
        ],
        tasks: [],
        owners: [],
        environments: [{ id: 0, name: '未绑定环境' }],
      },
    })
  })
  await page.goto('/p/ask-bill-dev/dashboard')
  await page.getByRole('button', { name: '失败聚合' }).click()
  await page.getByRole('button', { name: '近 7 天' }).click()
  await expect(page.getByText('待定位 · 演示').first()).toBeVisible()
  await page.getByText('待定位 · 演示').first().click()
  await expect(page.getByText(/跨 2 个任务（共 21 条失败）/)).toBeVisible()
  await page.getByRole('button', { name: /#202/ }).click()
  await page.getByRole('button', { name: '去任务视图' }).click()
  await page.waitForURL(/\/tasks\/202/)
  const url = new URL(page.url())
  expect(url.searchParams.get('tab')).toBe('processing')
  expect(url.searchParams.get('triage_range')).toBe('7d')
  expect(url.searchParams.get('cluster_tasks')).toBe('2')
  expect(url.searchParams.get('cluster_failures')).toBe('21')
  expect(url.searchParams.get('cluster_task_ids')).toBe('101,202')
})
