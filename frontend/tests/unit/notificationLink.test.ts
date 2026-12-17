import assert from 'node:assert/strict'
import { test } from 'node:test'

import { notificationLink, safeDeepLink } from '../../src/utils/notificationLink.ts'

test('R1-A35：优先消费 payload.deep_link，并拒绝非站内相对路径', () => {
  assert.equal(
    notificationLink({
      event_type: 'approval.pending',
      resource_id: '12',
      payload: { deep_link: '/approvals?id=12' },
    }),
    '/approvals?id=12',
  )
  assert.equal(safeDeepLink('//evil.example.com/x'), null)
  assert.equal(safeDeepLink('https://evil.example.com/x'), null)
  assert.equal(safeDeepLink('javascript:alert(1)'), null)
  assert.equal(safeDeepLink('/p/demo/tasks/1\\evil'), null)
  assert.equal(safeDeepLink('/approvals?id=12'), '/approvals?id=12')
  // 非法 deep_link 回退到 approval.* 规则，而不是跳 /me。
  assert.equal(
    notificationLink({
      event_type: 'approval.approved',
      resource_id: '33',
      payload: { deep_link: 'https://evil.example.com' },
    }),
    '/approvals?id=33',
  )
})

test('R1-A35：approval.* 回退 /approvals?id=resource_id，兼容缺失 id', () => {
  assert.equal(
    notificationLink({ event_type: 'approval.stale', resource_id: '7' }),
    '/approvals?id=7',
  )
  assert.equal(notificationLink({ event_type: 'approval.rejected', resource_id: null }), '/approvals')
})

test('R1-A35：task.* / telemetry.* / 用例流转与默认回退保持统一口径', () => {
  assert.equal(
    notificationLink({
      event_type: 'task.completed',
      resource_id: '88',
      project_code: 'ask-bill-dev',
    }),
    '/p/ask-bill-dev/tasks/88',
  )
  assert.equal(
    notificationLink({
      event_type: 'telemetry.enriched',
      resource_id: '99',
      project_code: 'ask-bill-dev',
    }),
    '/p/ask-bill-dev/traces/99?execution=99',
  )
  assert.equal(
    notificationLink({
      event_type: 'telemetry.failed',
      resource_id: null,
      project_code: 'ask-bill-dev',
    }),
    '/p/ask-bill-dev/settings?tab=telemetry',
  )
  assert.equal(
    notificationLink({ event_type: 'legacy.case_promotion', resource_id: '1' }),
    '/approvals?category=CASE',
  )
  assert.equal(notificationLink({ event_type: 'unknown.event' }), '/me')
})
