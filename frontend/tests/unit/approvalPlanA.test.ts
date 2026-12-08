import assert from 'node:assert/strict'
import { test } from 'node:test'

import {
  approvalKindLabel,
  approvalScopeLabel,
} from '../../src/utils/approval.ts'

test('审批中心 DOMAIN 统一为「团队」、PROJECT 统一为「项目」', () => {
  assert.equal(approvalScopeLabel('DOMAIN'), '团队')
  assert.equal(approvalScopeLabel('PROJECT'), '项目')
  assert.equal(approvalKindLabel('JOIN_DOMAIN'), '团队加入')
  assert.equal(approvalKindLabel('DOMAIN_REGISTRATION'), '新团队注册')
  assert.equal(approvalKindLabel('JOIN_PROJECT'), '项目入组')
})