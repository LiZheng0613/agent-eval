import assert from 'node:assert/strict'
import { test } from 'node:test'

import {
  DEFAULT_EXECUTION_QUEUE_QUERY,
  DEFAULT_TRIAGE_QUEUE_QUERY,
  buildExecutionQueueRouteQuery,
  buildTriageProcessingQuery,
  buildTriageQueueRouteQuery,
  createExecutionQueueSnapshot,
  executionQueueApiQuery,
  executionQueuePosition,
  executionQueueQuerySignature,
  executionQueueStorageKey,
  isFailedExecution,
  mergeExecutionQueuePage,
  parseExecutionQueueRoute,
  parseTriageProcessingRoute,
  replaceExecutionQueueRow,
  scopedExecutionQueuePlacements,
  setExecutionQueueFocus,
  toExecutionQueueRow,
  triageItemToExecutionQueueRow,
  triageQueueApiQuery,
} from '../../src/utils/executionQueue.ts'
import type { ExecutionQueueRowSource } from '../../src/utils/executionQueue.ts'

function row(
  id: number,
  status = 'PASS',
  overrides: Partial<ExecutionQueueRowSource> = {},
): ExecutionQueueRowSource {
  return {
    id,
    task_id: 7,
    case_id: 1000 + id,
    case_code: `CASE-${id}`,
    case_name: `用例 ${id}`,
    status,
    attempt_no: 1,
    pass_flag: status === 'PASS',
    total_score: status === 'PASS' ? 96 : 42,
    latency_ms: 2000,
    ...overrides,
  }
}

test('解析 URL 上下文：eq_ 参数、默认最新尝试与非法值收敛', () => {
  const parsed = parseExecutionQueueRoute(
    {
      eq_task: '12',
      eq_page: '3',
      eq_size: '20',
      eq_status: 'FAIL',
      eq_keyword: '  合同金额 ',
      eq_mark: 'MARKED',
      eq_min: '40',
      eq_max: '59.99',
      eq_sort: 'score_desc',
      eq_scope: 'failed',
      focus: '9102',
    },
    DEFAULT_EXECUTION_QUEUE_QUERY,
  )
  assert.equal(parsed.taskId, 12)
  assert.equal(parsed.page, 3)
  assert.equal(parsed.pageSize, 20)
  assert.equal(parsed.focusId, 9102)
  assert.equal(parsed.scope, 'failed')
  assert.deepEqual(parsed.query, {
    latest_per_case: true,
    status: 'FAIL',
    keyword: '合同金额',
    mark_status: 'MARKED',
    min_score: 40,
    max_score: 59.99,
    sort: 'score_desc',
  })

  const fallback = parseExecutionQueueRoute({ eq_page: '-1', eq_size: '9999', eq_sort: 'nope' })
  assert.equal(fallback.page, 1)
  assert.equal(fallback.pageSize, null)
  assert.equal(fallback.query.sort, '')
})

test('URL 序列化只写非默认筛选，并保留 focus / scope', () => {
  const route = buildExecutionQueueRouteQuery({
    taskId: 12,
    page: 2,
    pageSize: 30,
    scope: 'failed',
    focusId: 9102,
    query: {
      latest_per_case: false,
      status: 'FAIL',
      keyword: '金额',
      mark_status: 'UNMARKED',
      min_score: 0,
      max_score: 60,
      sort: 'latency_desc',
    },
  })
  assert.deepEqual(route, {
    eq_page: '2',
    eq_size: '30',
    eq_latest: '0',
    eq_task: '12',
    focus: '9102',
    eq_status: 'FAIL',
    eq_keyword: '金额',
    eq_mark: 'UNMARKED',
    eq_min: '0',
    eq_max: '60',
    eq_sort: 'latency_desc',
    eq_scope: 'failed',
  })
})

test('队列快照：跨页合并、focus 重定位与全量位置计数', () => {
  const page1 = Array.from({ length: 10 }, (_, index) => row(30 - index))
  const snapshot = createExecutionQueueSnapshot({
    projectId: 1,
    taskId: 7,
    query: DEFAULT_EXECUTION_QUEUE_QUERY,
    page: 1,
    pageSize: 10,
    total: 25,
    rows: page1,
    focusId: 28,
    failedTotal: null,
  })
  const start = executionQueuePosition(snapshot, 'all')
  assert.deepEqual(start, {
    position: 3,
    total: 25,
    inScope: true,
    atStart: false,
    atEnd: false,
  })

  const page2 = Array.from({ length: 10 }, (_, index) => row(20 - index))
  const merged = mergeExecutionQueuePage(snapshot, 2, page2, 25)
  assert.ok(merged.pages['2'])
  assert.equal(merged.focusPage, 1)
  assert.equal(merged.focusIndex, 2)

  const moved = setExecutionQueueFocus(merged, 20)
  const lastPagePosition = executionQueuePosition(moved, 'all')
  assert.equal(moved.focusPage, 2)
  assert.equal(moved.focusIndex, 0)
  assert.equal(lastPagePosition.position, 11)
  assert.equal(lastPagePosition.atEnd, false)

  const page3 = Array.from({ length: 5 }, (_, index) => row(5 - index))
  const complete = setExecutionQueueFocus(mergeExecutionQueuePage(merged, 3, page3, 25), 1)
  const endPosition = executionQueuePosition(complete, 'all')
  assert.equal(endPosition.position, 25)
  assert.equal(endPosition.atEnd, true)
})

test('队列顺序与列表一致：运行中优先，其余按 id 倒序', () => {
  const rows = createExecutionQueueSnapshot({
    projectId: 1,
    taskId: 7,
    query: DEFAULT_EXECUTION_QUEUE_QUERY,
    page: 1,
    pageSize: 10,
    total: 4,
    rows: [
      row(1, 'FAIL'),
      row(2, 'RUNNING'),
      row(3, 'PENDING'),
      row(4, 'PASS'),
    ],
    focusId: 2,
  })
  assert.deepEqual(
    rows.pages['1'].map((item) => item.id),
    [2, 3, 4, 1],
  )
  const manual = createExecutionQueueSnapshot({
    projectId: 1,
    taskId: 7,
    query: { ...DEFAULT_EXECUTION_QUEUE_QUERY, sort: 'score_desc' },
    page: 1,
    pageSize: 10,
    total: 4,
    rows: [
      row(1, 'FAIL'),
      row(2, 'RUNNING'),
      row(3, 'PENDING'),
      row(4, 'PASS'),
    ],
    focusId: 2,
  })
  assert.deepEqual(
    manual.pages['1'].map((item) => item.id),
    [1, 2, 3, 4],
  )
})

test('未通过范围：失败状态口径、位置与总数', () => {
  const rows = [
    row(10, 'PASS'),
    row(9, 'FAIL'),
    row(8, 'ERROR'),
    row(7, 'ABORTED'),
    row(6, 'MAX_TURNS_EXCEEDED'),
    row(5, 'REPETITION_ABORT'),
  ]
  const snapshot = createExecutionQueueSnapshot({
    projectId: 1,
    taskId: 7,
    query: DEFAULT_EXECUTION_QUEUE_QUERY,
    page: 1,
    pageSize: 10,
    total: 6,
    rows,
    focusId: 8,
    failedTotal: 4,
  })
  const failed = scopedExecutionQueuePlacements(snapshot, 'failed')
  assert.deepEqual(
    failed.map((item) => item.row.id),
    [9, 8, 6, 5],
  )
  assert.equal(isFailedExecution('REPETITION_ABORT'), true)
  assert.equal(isFailedExecution('ABORTED'), false)

  const position = executionQueuePosition(snapshot, 'failed')
  assert.deepEqual(position, {
    position: 2,
    total: 4,
    inScope: true,
    atStart: false,
    atEnd: false,
  })
})

test('队列行更新：状态与得分原地替换，不改变队列位置', () => {
  const snapshot = createExecutionQueueSnapshot({
    projectId: 1,
    taskId: 7,
    query: DEFAULT_EXECUTION_QUEUE_QUERY,
    page: 1,
    pageSize: 10,
    total: 2,
    rows: [row(2, 'PASS'), row(1, 'FAIL')],
    focusId: 2,
    failedTotal: 1,
  })
  const updated = replaceExecutionQueueRow(snapshot, {
    ...row(2, 'FAIL'),
    total_score: 12,
  })
  const placement = updated.pages['1'][0]
  assert.equal(placement.status, 'FAIL')
  assert.equal(placement.total_score, 12)
  assert.equal(updated.focusId, 2)
  assert.equal(updated.focusIndex, 0)
})

test('筛选签名与存储 key 对同一口径稳定、对不同口径隔离', () => {
  const base = { ...DEFAULT_EXECUTION_QUEUE_QUERY }
  const same = { ...base, keyword: '金额' }
  const different = { ...base, status: 'FAIL' }
  assert.equal(executionQueueQuerySignature(base), executionQueueQuerySignature({ ...base }))
  assert.notEqual(executionQueueQuerySignature(same), executionQueueQuerySignature(different))
  assert.equal(executionQueueStorageKey(1, 7, base), executionQueueStorageKey(1, 7, { ...base }))
  assert.notEqual(executionQueueStorageKey(1, 7, base), executionQueueStorageKey(2, 7, base))
})

test('API 查询参数与默认筛选保持一致，空值不下发', () => {
  assert.deepEqual(executionQueueApiQuery(DEFAULT_EXECUTION_QUEUE_QUERY), {
    latest_per_case: true,
    status: undefined,
    keyword: undefined,
    mark_status: undefined,
    min_score: undefined,
    max_score: undefined,
    sort: undefined,
  })
  const api = executionQueueApiQuery({
    ...DEFAULT_EXECUTION_QUEUE_QUERY,
    status: 'FAIL',
    keyword: '金额',
    sort: 'score_asc',
    min_score: 0,
  })
  assert.equal(api.status, 'FAIL')
  assert.equal(api.keyword, '金额')
  assert.equal(api.sort, 'score_asc')
  assert.equal(api.min_score, 0)
  assert.equal(api.max_score, undefined)
})

test('行字段裁剪：只保留抽屉展示所需字段', () => {
  const compact = toExecutionQueueRow({
    ...row(3, 'FAIL'),
    case_description: '不会进入快照',
    answer: '不会进入快照',
  } as ExecutionQueueRowSource & Record<string, unknown>)
  assert.equal(compact.case_code, 'CASE-3')
  assert.equal(compact.status, 'FAIL')
  assert.equal('case_description' in compact, false)
  assert.equal('answer' in compact, false)
})

test('处理视图 URL 上下文：来源、视图、筛选与分页独立解析', () => {
  const parsed = parseExecutionQueueRoute({
    from: 'processing',
    eq_source: 'triage',
    eq_task: '9',
    eq_page: '2',
    eq_size: '50',
    focus: '9001',
    triage_view: 'table',
    triage_scope: 'actionable',
    triage_stage: 'IN_PROGRESS',
    triage_assignee: 'alice',
    triage_issue_type: 'DATA',
    triage_issue_type_unset: '0',
    triage_error_code: 'HTTP 504',
    triage_tag: '合同',
    triage_priority: 'P0',
    triage_keyword: '金额',
    triage_mine: '1',
  })
  assert.equal(parsed.source, 'triage')
  assert.equal(parsed.triageView, 'table')
  assert.equal(parsed.page, 2)
  assert.equal(parsed.pageSize, 50)
  assert.deepEqual(parsed.triageQuery, {
    scope: 'actionable',
    stage: 'IN_PROGRESS',
    assignee: 'alice',
    issue_type: 'DATA',
    issue_type_unset: false,
    error_code: 'HTTP 504',
    tag: '合同',
    tag_unset: false,
    priority: 'P0',
    keyword: '金额',
    mine: true,
    range: '',
    environment_id: null,
  })
})

test('处理视图返回参数与 Trace 队列参数分离', () => {
  const query = {
    ...DEFAULT_TRIAGE_QUEUE_QUERY,
    scope: 'actionable' as const,
    stage: 'PENDING_VERIFY',
    priority: 'P1',
    issue_type: 'SYSTEM',
    error_code: 'HTTP 504',
    tag: '支付',
    keyword: '超时',
    mine: true,
  }
  const processing = buildTriageProcessingQuery({
    page: 3,
    pageSize: 50,
    view: 'table',
    query,
    focusId: 88,
  })
  assert.equal(processing.triage_view, 'table')
  assert.equal(processing.triage_page, '3')
  assert.equal(processing.triage_stage, 'PENDING_VERIFY')
  assert.equal(processing.triage_issue_type, 'SYSTEM')
  assert.equal(processing.triage_error_code, 'HTTP 504')
  assert.equal(processing.triage_tag, '支付')
  assert.equal(processing.triage_keyword, '超时')
  assert.equal(processing.triage_mine, '1')
  assert.equal(processing.focus, '88')
  assert.equal('eq_source' in processing, false)
  const apiQuery = triageQueueApiQuery(query)
  assert.equal(apiQuery.error_code, 'HTTP 504')
  assert.equal(apiQuery.issue_type, 'SYSTEM')
  assert.equal(apiQuery.tag, '支付')
  assert.equal(apiQuery.keyword, '超时')

  const trace = buildTriageQueueRouteQuery({
    taskId: 9,
    page: 3,
    pageSize: 50,
    view: 'table',
    query,
    focusId: 88,
  })
  assert.equal(trace.eq_source, 'triage')
  assert.equal(trace.eq_task, '9')
  assert.equal(trace.eq_page, '3')
  assert.equal(trace.triage_page, '3')
  assert.equal(trace.triage_scope, 'actionable')
  assert.equal(trace.focus, '88')
})

test('处理队列快照：保持服务端处理顺序，并保留阶段/优先级/处理人', () => {
  const items = [
    triageItemToExecutionQueueRow({
      execution: row(20, 'FAIL'),
      triage: { stage: 'UNASSIGNED', priority: 'P0', assignee: null },
    }),
    triageItemToExecutionQueueRow({
      execution: row(30, 'ERROR'),
      triage: { stage: 'UNASSIGNED', priority: 'P1', assignee: 'alice' },
    }),
    triageItemToExecutionQueueRow({
      execution: row(10, 'FAIL'),
      triage: { stage: 'IN_PROGRESS', priority: 'P0', assignee: 'bob' },
    }),
  ]
  const snapshot = createExecutionQueueSnapshot({
    source: 'triage',
    projectId: 1,
    taskId: 7,
    query: DEFAULT_EXECUTION_QUEUE_QUERY,
    triageQuery: { ...DEFAULT_TRIAGE_QUEUE_QUERY, stage: 'UNASSIGNED' },
    triageView: 'board',
    page: 1,
    pageSize: 50,
    total: 3,
    rows: items,
    focusId: 30,
  })
  assert.equal(snapshot.version, 2)
  assert.equal(snapshot.source, 'triage')
  assert.equal(snapshot.triageView, 'board')
  assert.deepEqual(snapshot.pages['1'].map((item) => item.id), [20, 30, 10])
  assert.equal(snapshot.pages['1'][1].triage_priority, 'P1')
  assert.equal(snapshot.pages['1'][2].triage_assignee, 'bob')
  assert.equal(snapshot.focusIndex, 1)

  const storageTriage = executionQueueStorageKey(
    1,
    7,
    DEFAULT_EXECUTION_QUEUE_QUERY,
    'triage',
    snapshot.triageQuery,
  )
  const storageExecution = executionQueueStorageKey(1, 7, DEFAULT_EXECUTION_QUEUE_QUERY)
  assert.notEqual(storageTriage, storageExecution)
})

test('处理视图自身路由：支持看板/台账/人员/聚合视图分页恢复', () => {
  const board = parseTriageProcessingRoute({ triage_view: 'board', triage_page: '2', triage_size: '100' })
  assert.equal(board.view, 'board')
  assert.equal(board.page, 2)
  assert.equal(board.pageSize, 100)

  const people = parseTriageProcessingRoute({ triage_view: 'people', triage_size: '50' })
  assert.equal(people.view, 'people')
  assert.equal(people.query.scope, 'queue')
})

test('处理视图 API 参数：只下发非默认筛选', () => {
  assert.deepEqual(triageQueueApiQuery(DEFAULT_TRIAGE_QUEUE_QUERY), {
    scope: 'queue',
    stage: undefined,
    assignee: undefined,
    issue_type: undefined,
    issue_type_unset: undefined,
    error_code: undefined,
    tag: undefined,
    tag_unset: undefined,
    priority: undefined,
    keyword: undefined,
    mine: false,
    range: undefined,
    environment_id: undefined,
  })
  const api = triageQueueApiQuery({
    ...DEFAULT_TRIAGE_QUEUE_QUERY,
    scope: 'actionable',
    stage: 'IN_PROGRESS',
    priority: 'P0',
    keyword: '超时',
    mine: true,
  })
  assert.equal(api.scope, 'actionable')
  assert.equal(api.stage, 'IN_PROGRESS')
  assert.equal(api.priority, 'P0')
  assert.equal(api.keyword, '超时')
  assert.equal(api.mine, true)
})

test('R3-A17：triage_env_id 支持 0=UNBOUND 解析、序列化与 API 透传', () => {
  const parsed = parseTriageProcessingRoute({ triage_view: 'table', triage_env_id: '0' })
  assert.equal(parsed.query.environment_id, 0)
  const built = buildTriageProcessingQuery({
    page: 1,
    pageSize: 50,
    view: 'board',
    query: { ...DEFAULT_TRIAGE_QUEUE_QUERY, environment_id: 0 },
  })
  assert.equal(built.triage_env_id, '0')
  assert.equal(triageQueueApiQuery({ ...DEFAULT_TRIAGE_QUEUE_QUERY, environment_id: 0 }).environment_id, 0)
  assert.equal(
    triageQueueApiQuery({ ...DEFAULT_TRIAGE_QUEUE_QUERY, environment_id: null }).environment_id,
    undefined,
  )
  const parsedDefault = parseTriageProcessingRoute({ triage_view: 'board' })
  assert.equal(parsedDefault.query.environment_id, null)
  assert.equal('triage_env_id' in buildTriageProcessingQuery({
    page: 1,
    pageSize: 50,
    view: 'board',
    query: DEFAULT_TRIAGE_QUEUE_QUERY,
  }), false)
})
