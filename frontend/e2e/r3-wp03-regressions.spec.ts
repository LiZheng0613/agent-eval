import { expect, test, type Page } from '@playwright/test'

async function seedAuth(
  page: Page,
  credentials: { username: string; password: string },
  projectCode?: string,
): Promise<void> {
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
}

const task101 = {
  id: 101,
  code: 'TASK-101',
  name: '支付回归',
  status: 'COMPLETED',
  total_cases: 2,
  finished_cases: 2,
  pass_count: 1,
  fail_count: 1,
  error_count: 0,
  max_turns_count: 0,
  case_ids: [11, 12],
  environment_id: null,
  run_count: 1,
  task_role: 'RUN',
  schedule_type: 'IMMEDIATE',
  schedule_active: false,
  repeat_rounds: 1,
  round_index: 1,
  unfinished_cases: 0,
  chain_status: null,
  active_run_id: null,
  active_run_status: null,
  chain_finished_rounds: 0,
}

const triageItem = {
  execution: {
    id: 9001,
    task_id: 101,
    case_id: 11,
    case_code: 'CASE-11',
    case_name: '未打标签用例',
    case_tags: [],
    owner: 'admin',
    source: 'BATCH',
    status: 'FAIL',
    attempt_no: 1,
    attempt_count: 1,
    error_kind: 'ENV',
    pass_flag: false,
    total_score: 42,
    case_version: 1,
    turns_used: 2,
    latency_ms: 1200,
    ttft_ms: 100,
    started_at: '2026-12-12T09:00:00',
    finished_at: '2026-12-12T09:01:00',
    self_check_status: null,
    manual_issue_type: null,
    manual_root_cause: null,
    marked_at: null,
  },
  triage: {
    id: 1,
    stage: 'UNASSIGNED',
    assignee: null,
    case_owner: 'admin',
    assign_source: 'NONE',
    auto_assigned: false,
    priority: 'P1',
    issue_type: null,
    root_cause: null,
    note: null,
    due_at: '2026-12-12T09:00:00',
    closed_at: null,
    version: 1,
    updated_at: '2026-12-12T09:00:00',
  },
}

test('R3-A16/A17 未打标签/待定位聚类下钻携带 tag_unset、issue_type_unset 与环境筛选', async ({ page }) => {
  await seedAuth(page, { username: 'admin', password: 'admin123' }, 'ask-bill-dev')
  await page.route('**/api/v1/stats/batch-failures**', (route) =>
    route.fulfill({
      json: {
        generated_at: '2026-12-12T15:00:00',
        range: '7d',
        environment_id: 0,
        issue_types: [],
        summary: {
          failures: 9,
          cases: 1,
          tasks: 3,
          failure_rate: 9,
          pending: 9,
          unassigned: 3,
          recurring: 0,
          mttr_hours: 1,
          deltas: { failures: 0, cases: 0, tasks: 0, failure_rate: 0, pending: 0, recurring: 0 },
        },
        new_vs_recurring: { new: 9, recurring: 0 },
        trend: [],
        composition: [{ issue_type: 'UNKNOWN', count: 9, ratio: 1 }],
        clusters: [
          {
            id: 'UNKNOWN||ENV',
            issue_type: 'UNKNOWN',
            tag: null,
            title: '待定位 · 未打标签',
            signature: 'ENV · 未打标签',
            error_code: 'ENV',
            failures: 9,
            cases: 1,
            tasks: 3,
            open: 9,
            unassigned: 3,
            owners: ['王强'],
            trend: [],
            trend_pct: 0,
            first_seen: '2026-12-10T09:00:00',
            last_seen: '2026-12-12T14:00:00',
            samples: [
              {
                execution_id: 9001,
                case_id: 11,
                case_code: 'CASE-11',
                case_name: '未打标签用例',
                task_id: 101,
                task_code: 'TASK-101',
                task_name: '支付回归',
                owner: '王强',
                failures: 9,
                last_failed_at: '2026-12-12T14:00:00',
                stage: 'UNASSIGNED',
              },
            ],
          },
        ],
        tasks: [],
        owners: [],
        environments: [
          { id: 0, name: '未绑定环境' },
          { id: 1, name: 'QA-Finance-02' },
        ],
      },
    }),
  )
  await page.route('**/api/v1/tasks/101**', (route) =>
    route.fulfill({ json: task101 }),
  )
  await page.goto('/p/ask-bill-dev/dashboard')
  await page.getByRole('button', { name: '失败聚合' }).click()
  await page.getByLabel('按执行环境筛选').selectOption('0')
  await expect(page.getByText('待定位 · 未打标签').first()).toBeVisible()
  await page.getByText('待定位 · 未打标签').first().click()
  await expect(page.getByRole('button', { name: '去任务视图' })).toBeVisible()
  await page.getByRole('button', { name: '去任务视图' }).click()
  await page.waitForURL(/\/tasks\/101/)
  const url = new URL(page.url())
  expect(url.searchParams.get('tab')).toBe('processing')
  expect(url.searchParams.get('triage_tag_unset')).toBe('1')
  expect(url.searchParams.get('triage_issue_type_unset')).toBe('1')
  expect(url.searchParams.get('triage_env_id')).toBe('0')
  expect(url.searchParams.has('triage_tag')).toBe(false)
})

test('R3-A17/A21 Triage 恢复环境筛选且跨任务横幅当前条数等于过滤列表 total', async ({ page }) => {
  await seedAuth(page, { username: 'admin', password: 'admin123' }, 'ask-bill-dev')
  const triageRequests: string[] = []
  await page.route('**/api/v1/tasks/101**', (route) => {
    const path = new URL(route.request().url()).pathname
    if (path === '/api/v1/tasks/101') {
      return route.fulfill({ json: task101 })
    }
    if (path.endsWith('/metrics')) {
      return route.fulfill({
        json: {
          task_id: 101,
          status: 'COMPLETED',
          control_state: 'FINISHED',
          total_cases: 2,
          finished_cases: 2,
          progress: 100,
          status_distribution: {
            PASS: 1,
            FAIL: 1,
            ERROR: 0,
            MAX_TURNS_EXCEEDED: 0,
            REPETITION_ABORT: 0,
            ABORTED: 0,
            RUNNING: 0,
            PENDING: 0,
          },
          pass_rate: 50,
          avg_score: 50,
          avg_ttft_ms: 100,
          avg_latency_ms: 1200,
          p95_latency_ms: 1200,
          avg_turns: 2,
          simulator_tokens: 0,
          judge_tokens: 0,
          total_tokens: 0,
          env_retry_count: 0,
          retry_count: 0,
          eta_seconds: null,
          elapsed_seconds: 1,
          throughput_per_minute: 0,
        },
      })
    }
    if (path.endsWith('/executions')) {
      return route.fulfill({ json: { items: [], total: 0, page: 1, page_size: 20 } })
    }
    if (path.endsWith('/retry-candidates')) {
      return route.fulfill({ json: { groups: [], total: 0, retrying_cases: [] } })
    }
    return route.continue()
  })
  await page.route('**/api/v1/tasks/101/triage/summary**', (route) => {
    triageRequests.push(route.request().url())
    return route.fulfill({
      json: {
        task_id: 101,
        total: 3,
        counts: { unassigned: 3, in_progress: 0, pending_verify: 0, done: 0, ignored: 0 },
        closed: 0,
        closure_rate: 0,
        overdue: 0,
        auto_assigned: 0,
        unassigned: 3,
      },
    })
  })
  await page.route('**/api/v1/tasks/101/triage/items**', (route) => {
    triageRequests.push(route.request().url())
    return route.fulfill({ json: { items: [triageItem], total: 1, page: 1, page_size: 50 } })
  })
  await page.route('**/api/v1/tasks/101/triage/assignees**', (route) =>
    route.fulfill({ json: [] }),
  )
  await page.route('**/api/v1/tasks/101/triage/clusters**', (route) =>
    route.fulfill({ json: [] }),
  )
  await page.goto(
    '/p/ask-bill-dev/tasks/101?tab=processing&triage_view=table&triage_range=7d&triage_env_id=0&triage_tag_unset=1&triage_issue_type_unset=1&triage_issue_type=UNKNOWN&cluster_tasks=3&cluster_failures=9&cluster_task_ids=101,102,103',
  )
  await expect(page.getByText('当前查看任务 #101（1 条）')).toBeVisible()
  await expect(page.getByText('未打标签用例').first()).toBeVisible()
  const itemsRequest = triageRequests.find((url) => url.includes('/triage/items'))
  expect(itemsRequest).toBeTruthy()
  const itemsUrl = new URL(itemsRequest!)
  expect(itemsUrl.searchParams.get('environment_id')).toBe('0')
  expect(itemsUrl.searchParams.get('tag_unset')).toBe('true')
  expect(itemsUrl.searchParams.get('issue_type_unset')).toBe('true')
  const summaryRequest = triageRequests.find((url) => url.includes('/triage/summary'))
  expect(summaryRequest).toBeTruthy()
  expect(new URL(summaryRequest!).searchParams.get('environment_id')).toBe('0')
})
