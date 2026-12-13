import assert from 'node:assert/strict'
import { test } from 'node:test'

import {
  DEFAULT_READONLY_SCOPES,
  SECRET_READ_SCOPES,
  mcpConfigBoundProjectId,
  mcpConfigProjectIds,
  mcpConfigScopeHint,
  mcpServersJson,
} from '../../src/utils/mcpToken.ts'

const PROJECT_TOKEN = {
  token: 'ae_pat_project',
  scope_type: 'PROJECT' as const,
  project_id: 7,
  allowed_project_ids: null,
}

const SINGLE_USER_TOKEN = {
  token: 'ae_pat_single',
  scope_type: 'USER' as const,
  project_id: null,
  allowed_project_ids: [7],
}

const MULTI_USER_TOKEN = {
  token: 'ae_pat_multi',
  scope_type: 'USER' as const,
  project_id: null,
  allowed_project_ids: [7, 8],
}

const GLOBAL_TOKEN = {
  token: 'ae_adm_global',
  scope_type: 'GLOBAL' as const,
  project_id: null,
  allowed_project_ids: null,
}

function headersOf(token: Parameters<typeof mcpServersJson>[0]): Record<string, string> {
  const parsed = JSON.parse(mcpServersJson(token)) as {
    mcpServers: { 'agent-eval': { url: string; type: string; headers: Record<string, string> } }
  }
  return parsed.mcpServers['agent-eval'].headers
}

test('mcpServersJson: 单项目令牌与仅含 1 个白名单项目的多项目令牌都写入 X-Project-Id', () => {
  assert.equal(headersOf(PROJECT_TOKEN)['X-Project-Id'], '7')
  assert.equal(headersOf(SINGLE_USER_TOKEN)['X-Project-Id'], '7')
  assert.equal(headersOf(PROJECT_TOKEN).Authorization, 'Bearer ae_pat_project')
})

test('mcpServersJson: 多项目配置不绑定项目，并给出拆分建议', () => {
  assert.equal('X-Project-Id' in headersOf(MULTI_USER_TOKEN), false)
  assert.equal(mcpConfigBoundProjectId(MULTI_USER_TOKEN), null)
  assert.match(
    mcpConfigScopeHint(MULTI_USER_TOKEN, () => '项目'),
    /可访问 2 个项目.*建议按项目拆分单项目令牌/,
  )
})

test('mcpConfigScopeHint: 单项目配置明确提示仅可访问该项目', () => {
  assert.equal(mcpConfigProjectIds(SINGLE_USER_TOKEN).length, 1)
  assert.equal(mcpConfigScopeHint(SINGLE_USER_TOKEN, () => '问账开发'), '该配置已绑定项目，仅可访问项目「问账开发」。')
  assert.equal(mcpConfigScopeHint(PROJECT_TOKEN, () => '问账开发'), '该配置已绑定项目，仅可访问项目「问账开发」。')
})

test('mcpServersJson: 超管全局令牌不写入 X-Project-Id，并提示按调用传项目', () => {
  assert.equal('X-Project-Id' in headersOf(GLOBAL_TOKEN), false)
  assert.equal(mcpConfigBoundProjectId(GLOBAL_TOKEN), null)
  assert.match(
    mcpConfigScopeHint(GLOBAL_TOKEN),
    /可访问全平台.*project_id \/ project_code/,
  )
})

test('默认权限只含基础只读项，且不含密钥明文读取权限', () => {
  assert.ok(DEFAULT_READONLY_SCOPES.length > 0)
  for (const scope of DEFAULT_READONLY_SCOPES) {
    assert.ok(scope.endsWith(':read'), `${scope} 不是只读权限`)
    assert.ok(!SECRET_READ_SCOPES.includes(scope as never), `${scope} 不应默认勾选`)
  }
})
