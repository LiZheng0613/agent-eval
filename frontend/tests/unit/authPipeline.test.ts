import assert from 'node:assert/strict'
import { test } from 'node:test'

import {
  createPreHookStep,
  movePreHookStep,
  normalizePreHookSteps,
  parseCookieTemplate,
  preHookVariableKeys,
  togglePreHookStep,
} from '../../src/utils/authPipeline.ts'
import type { PreHookStep } from '../../src/types.ts'

test('多步鉴权链默认值、上下移动与启停', () => {
  const first = createPreHookStep(0)
  const second = createPreHookStep(1)
  assert.equal(first.step_id, 'step_1')
  assert.equal(first.method, 'POST')
  assert.equal(first.forward_cookies_across_hosts, true)
  const moved = movePreHookStep([first, second], 1, -1)
  assert.deepEqual(moved.map((item) => item.step_id), ['step_2', 'step_1'])
  const toggled = togglePreHookStep([first], 0)
  assert.equal(toggled[0].enabled, false)
  assert.equal(movePreHookStep([first], 0, -1)[0].step_id, 'step_1')
})

test('归一化补齐 step_id / extract / cookies 并保留顺序', () => {
  const steps = normalizePreHookSteps([
    { step_id: '', method: 'POST', path: '', headers: {}, cookies: {}, extract: {} },
  ] as PreHookStep[])
  assert.equal(steps[0].step_id, 'step_1')
  assert.equal(steps[0].path, '/')
  assert.deepEqual(steps[0].extract, {})
  assert.equal(steps[0].enabled, true)
})

test('删除中间步骤后新增步骤生成唯一 step_id，历史缺失/重复 ID 也被稳定补齐', () => {
  const first = createPreHookStep(0)
  const second = createPreHookStep(1)
  const third = createPreHookStep(2)
  let steps = [first, second, third]
  steps = steps.filter((step) => step.step_id !== 'step_2')
  const added = createPreHookStep(steps)
  assert.equal(added.step_id, 'step_4')
  assert.equal(new Set([...steps, added].map((step) => step.step_id)).size, 3)

  const normalized = normalizePreHookSteps([
    { step_id: '', method: 'POST', path: '/a', headers: {}, cookies: {}, extract: {} },
    { step_id: 'step_1', method: 'POST', path: '/b', headers: {}, cookies: {}, extract: {} },
    { step_id: 'step_1', method: 'POST', path: '/c', headers: {}, cookies: {}, extract: {} },
  ] as PreHookStep[])
  const ids = normalized.map((step) => step.step_id)
  assert.equal(new Set(ids).size, ids.length)
})

test('前置步骤变量名来自 extract 或 token_var', () => {
  const steps: PreHookStep[] = [
    {
      step_id: 'login',
      method: 'POST',
      path: '/login',
      headers: {},
      cookies: {},
      extract: { auth_token: '$.data.token', sso: { source: 'cookie', expr: 'SSO' } },
    },
    {
      step_id: 'disabled',
      enabled: false,
      method: 'POST',
      path: '/x',
      headers: {},
      cookies: {},
      extract: { hidden: '$.x' },
    },
  ]
  assert.deepEqual(preHookVariableKeys(steps), ['auth_token', 'sso'])
})

test('Cookie 模板解析只接受 JSON 对象', () => {
  assert.deepEqual(parseCookieTemplate('{"x-auth-token":"{{auth_token}}"}'), {
    'x-auth-token': '{{auth_token}}',
  })
  assert.throws(() => parseCookieTemplate('[]'))
  assert.throws(() => parseCookieTemplate('not-json'))
})
