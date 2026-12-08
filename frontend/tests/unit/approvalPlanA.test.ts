import assert from 'node:assert/strict'
import { test } from 'node:test'

import {
  approvalKindLabel,
  approvalScopeLabel,
} from '../../src/utils/approval.ts'

test('审批中心 DOMAIN 统一为「项目」、PROJECT 统一为「团队」', () => {
  assert.equal(approvalScopeLabel('DOMAIN'), '项目')
  assert.equal(approvalScopeLabel('PROJECT'), '团队')
  assert.equal(approvalKindLabel('JOIN_DOMAIN'), '加入项目')
  assert.equal(approvalKindLabel('UPGRADE_DOMAIN_ROLE'), '项目角色升级')
  assert.equal(approvalKindLabel('DOMAIN_REGISTRATION'), '新建项目')
  assert.equal(approvalKindLabel('JOIN_PROJECT'), '加入团队')
  assert.equal(approvalKindLabel('UPGRADE_PROJECT_ROLE'), '团队角色升级')
})