import assert from 'node:assert/strict'
import { test } from 'node:test'

import {
  containsMaskPlaceholder,
  emptyJsonFieldValue,
  evaluateMaskedUrlEdit,
} from '../../src/utils/notificationChannelConfig.ts'

test('R1-D10：未修改的脱敏 URL 标记为保留，前端不应回传', () => {
  const original = 'https://example.com/hook?access_token=***'
  assert.equal(containsMaskPlaceholder(original), true)
  assert.deepEqual(evaluateMaskedUrlEdit(original, original, true), {
    ok: true,
    preserve: true,
  })
  assert.equal(containsMaskPlaceholder('https://example.com/hook?access_token=abc'), false)
})

test('R1-D10：带 *** 但与原回显不同的 URL 局部修改被拒绝并给出明确提示', () => {
  const original = 'https://example.com/hook?access_token=***'
  const partial = 'https://evil.example.com/hook?access_token=***'
  const result = evaluateMaskedUrlEdit(original, partial, true)
  assert.equal(result.ok, false)
  assert.equal(result.preserve, false)
  assert.match(result.message ?? '', /脱敏占位符.*重新输入完整 URL/)
  assert.equal(evaluateMaskedUrlEdit(original, 'https://example.com/hook?token=%2A%2A%2A', true).ok, false)
})

test('R1-D10：重新输入完整新 URL 或新建通道允许提交', () => {
  const original = 'https://example.com/hook?access_token=***'
  assert.deepEqual(evaluateMaskedUrlEdit(original, 'https://new.example.com/hook?access_token=real', true), {
    ok: true,
    preserve: false,
  })
  assert.deepEqual(evaluateMaskedUrlEdit('', 'https://example.com/hook?access_token=***', false), {
    ok: true,
    preserve: false,
  })
})

test('R1-D10：headers 清空提交空对象，以真实删除全部旧 key；其他 JSON 字段保留 null 清空语义', () => {
  assert.deepEqual(emptyJsonFieldValue('headers'), {})
  assert.equal(emptyJsonFieldValue('body_template'), null)
})
