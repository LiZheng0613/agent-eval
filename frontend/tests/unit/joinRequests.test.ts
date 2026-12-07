import assert from 'node:assert/strict'
import { test } from 'node:test'

import {
  applyJoinOutcomeToSelection,
  pendingProjectIdsFromRequests,
  submitProjectJoinRequests,
} from '../../src/utils/joinRequests.ts'

class FakeApiError extends Error {
  status: number
  constructor(status: number, message: string) {
    super(message)
    this.status = status
  }
}

test('AUDIT-033：批量申请加入团队逐条容错——部分失败不影响其余项目，结果按成功 / 失败分流', async () => {
  const calls: number[] = []
  const create = async (payload: { project_id: number }) => {
    calls.push(payload.project_id)
    if (payload.project_id === 2) throw new FakeApiError(409, '已存在在途申请')
    return { ok: true }
  }
  const outcome = await submitProjectJoinRequests(
    create,
    [1, 2, 3].map((projectId) => ({ projectId, requestedRoleId: 7, reason: 'r' })),
  )
  assert.deepEqual(outcome.succeeded, [1, 3])
  assert.equal(outcome.failed.length, 1)
  assert.equal(outcome.failed[0].projectId, 2)
  assert.match(outcome.failed[0].message, /在途申请/)
  // 全部项目都被提交（不再像串行 for-await 那样在第一个失败处中断）
  assert.deepEqual([...calls].sort(), [1, 2, 3])
})

test('AUDIT-033：成功项从选中列表移除、失败项保留，再次提交不会重复提交已成功项', async () => {
  let attempt = 0
  const create = async (payload: { project_id: number }) => {
    attempt += 1
    if (payload.project_id === 2 && attempt <= 3) throw new FakeApiError(500, '目录标记过期')
    return {}
  }
  const submissions = [1, 2, 3].map((projectId) => ({ projectId, requestedRoleId: 1, reason: '' }))
  const first = await submitProjectJoinRequests(create, submissions)
  let selected = applyJoinOutcomeToSelection([1, 2, 3], first)
  assert.deepEqual(selected, [2])
  const second = await submitProjectJoinRequests(
    create,
    selected.map((projectId) => ({ projectId, requestedRoleId: 1, reason: '' })),
  )
  selected = applyJoinOutcomeToSelection(selected, second)
  assert.deepEqual(second.succeeded, [2])
  assert.deepEqual(selected, [])
})

test('AUDIT-033：空选择直接返回空结果，不发起任何请求', async () => {
  let called = 0
  const outcome = await submitProjectJoinRequests(async () => {
    called += 1
    return {}
  }, [])
  assert.deepEqual(outcome, { succeeded: [], failed: [] })
  assert.equal(called, 0)
})

test('AUDIT-033：目录 pending 标记按最新「我的申请」重算，只统计 PENDING 的团队申请', () => {
  const ids = pendingProjectIdsFromRequests([
    { id: 1, target_type: 'PROJECT', request_kind: 'JOIN', project_id: 11, domain_id: null, user_id: 1, requested_role_id: 1, approved_role_id: null, reason: null, status: 'PENDING', reviewer_id: null, review_comment: null, reviewed_at: null, created_at: '' },
    { id: 2, target_type: 'PROJECT', request_kind: 'JOIN', project_id: 12, domain_id: null, user_id: 1, requested_role_id: 1, approved_role_id: null, reason: null, status: 'APPROVED', reviewer_id: 1, review_comment: null, reviewed_at: null, created_at: '' },
    { id: 3, target_type: 'DOMAIN', request_kind: 'JOIN', project_id: null, domain_id: 3, user_id: 1, requested_role_id: 1, approved_role_id: null, reason: null, status: 'PENDING', reviewer_id: null, review_comment: null, reviewed_at: null, created_at: '' },
  ])
  assert.deepEqual([...ids], [11])
})
