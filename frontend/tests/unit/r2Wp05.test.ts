import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { test } from 'node:test'

import {
  EMPTY_FILTER_VALUE,
  applyFacetSelection,
  emptyRuntimeFilters,
  normalizeFacetValueToken,
} from '../../src/utils/caseWorkbench.ts'
import {
  DEFAULT_TRIAGE_QUEUE_QUERY,
  buildTriageProcessingQuery,
  normalizeTriageQueueQuery,
  parseTriageProcessingRoute,
  triageQueueApiQuery,
  triageQueueQuerySignature,
} from '../../src/utils/executionQueue.ts'

test('R2-A17：分面选中态统一规范化带空格/紧凑 JSON 与单选项值', () => {
  assert.equal(normalizeFacetValueToken('["A", "B"]'), normalizeFacetValueToken('["A","B"]'))
  assert.equal(normalizeFacetValueToken('["A"]'), 'A')
  assert.equal(normalizeFacetValueToken('A'), 'A')
  assert.equal(normalizeFacetValueToken('[]'), EMPTY_FILTER_VALUE)
})

test('R2-A14：普通 TEXT/SELECT 字面量 ["..."] 不误解析，MULTI_SELECT 保持数组语义', () => {
  const runtime = emptyRuntimeFilters()
  const text = applyFacetSelection(runtime, 'custom:audience', '["企业","个人"]', 'TEXT')
  assert.equal(text.customFilters.audience, '["企业","个人"]')
  const singleSelect = applyFacetSelection(runtime, 'custom:channel', '["A"]', 'SELECT')
  assert.equal(singleSelect.customFilters.channel, '["A"]')
  const multi = applyFacetSelection(runtime, 'custom:audience', '["企业","个人"]', 'MULTI_SELECT')
  assert.deepEqual(multi.customFilters.audience, ['企业', '个人'])
  // R2-D09/decision B：后端单选项桶值直接作为字符串提交，由后端按 OR 包含匹配。
  const singleOption = applyFacetSelection(runtime, 'custom:audience', '企业', 'MULTI_SELECT')
  assert.equal(singleOption.customFilters.audience, '企业')
})

test('R2-A49：Triage 队列解析/序列化/API 参数携带时间窗 triage_range', () => {
  const parsed = parseTriageProcessingRoute({
    triage_view: 'table',
    triage_range: '7d',
    triage_issue_type: 'UNKNOWN',
  })
  assert.equal(parsed.query.range, '7d')
  const query = {
    ...DEFAULT_TRIAGE_QUEUE_QUERY,
    issue_type: 'UNKNOWN',
    range: '7d' as const,
  }
  assert.equal(buildTriageProcessingQuery({ page: 1, pageSize: 50, view: 'board', query }).triage_range, '7d')
  assert.equal(triageQueueApiQuery(query).range, '7d')
  assert.match(triageQueueQuerySignature(query), /7d/)
  assert.equal(normalizeTriageQueueQuery({ range: '30d' }).range, '30d')
  assert.equal(normalizeTriageQueueQuery({ range: '99d' as never }).range, '')
})

test('R2-A18 / R2-A20 / R2-A45 / R2-A46 / R2-D16 前端契约源码断言', () => {
  const root = fileURLToPath(new URL('../../src/', import.meta.url))
  const workbench = readFileSync(`${root}views/cases/CaseWorkbenchView.vue`, 'utf8')
  assert.match(workbench, /mergeFilters\(effective\.value, runtimeFilters\)\.execEnvId/)
  const diffFooter = workbench.slice(
    workbench.indexOf('<!-- 上游 Diff -->'),
    workbench.indexOf('<!-- 流转 -->'),
  )
  assert.match(diffFooter, /v-if="canUpdateCase"[\s\S]*?ignoreUpstreamVersion/)
  assert.match(diffFooter, /v-if="!canUpdateCase"/)

  const ops = readFileSync(`${root}views/OpsView.vue`, 'utf8')
  assert.match(ops, /canPlatform\('ops:workers:drain'\)/)
  assert.match(ops, /function workerRowActions[\s\S]*?canPlatform\('ops:workers:drain'\)/)

  const approvals = readFileSync(`${root}api/approvals.ts`, 'utf8')
  assert.match(approvals, /import \{ http, platformHttp \} from '\.\/client'/)
  assert.match(approvals, /list:[\s\S]*?platformHttp\.get/)
  assert.match(approvals, /summary:[\s\S]*?platformHttp\.get/)
  assert.match(approvals, /detail:[\s\S]*?platformHttp\.get/)
  assert.match(approvals, /evidenceTrace:[\s\S]*?platformHttp\.get/)
  assert.match(approvals, /submit:[\s\S]*?http\.post/)

  const stream = readFileSync(`${root}composables/useNotificationStream.ts`, 'utf8')
  assert.match(stream, /inbox_delivery_id/)
  assert.match(stream, /notifications:replay-truncated/)
  const shell = readFileSync(`${root}components/AppShell.vue`, 'utf8')
  assert.match(shell, /replay_truncated[\s\S]*?loadNotifications\(\)/)
  const personal = readFileSync(`${root}views/PersonalCenterView.vue`, 'utf8')
  assert.match(personal, /replay_truncated[\s\S]*?loadInbox\(\)/)

  const taskDetail = readFileSync(`${root}views/TaskDetailView.vue`, 'utf8')
  assert.match(taskDetail, /generation !== socketGeneration/)
  const trace = readFileSync(`${root}views/TraceView.vue`, 'utf8')
  assert.match(trace, /generation !== socketGeneration/)

  const prompts = readFileSync(`${root}views/PromptsView.vue`, 'utf8')
  assert.match(prompts, /TEMPLATE_PAGE_SIZE/)
  assert.doesNotMatch(prompts, /preserveSelection/)
  assert.match(prompts, /api\.prompts\.rollback/)
  assert.match(prompts, /forked_from_id/)
  const center = readFileSync(`${root}views/components/PromptAssetCenter.vue`, 'utf8')
  assert.match(center, /prompt:rollback/)
  assert.match(center, /回滚到此版本/)
  assert.match(center, /派生自父模板/)
})
