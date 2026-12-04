import assert from 'node:assert/strict'
import { test } from 'node:test'

import { factExpectedText } from '../../src/utils/expectation.ts'

test('非金额小数去掉尾随 0，整数原样（P3-11）', () => {
  assert.equal(
    factExpectedText({ kind: 'scalar', label: '费用项数', expected: { value: 12.5, unit: '项' } }),
    '12.5 项',
  )
  assert.equal(
    factExpectedText({ kind: 'scalar', label: '费用项数', expected: { value: 10, unit: '项' } }),
    '10 项',
  )
  assert.equal(
    factExpectedText({ kind: 'scalar', label: '费用项数', expected: { value: 0.5, unit: '项' } }),
    '0.5 项',
  )
  assert.equal(
    factExpectedText({ kind: 'scalar', label: '费用项数', expected: { value: 3.14, unit: '项' } }),
    '3.14 项',
  )
})

test('金额仍保留两位小数', () => {
  assert.equal(
    factExpectedText({ kind: 'scalar', label: '账单总额', expected: { value: 100, unit: 'CNY' } }),
    '¥100.00',
  )
  assert.equal(
    factExpectedText({ kind: 'scalar', label: '账单总额', expected: { value: 99.5, unit: '元' } }),
    '¥99.50',
  )
})

test('容差与非数值期望', () => {
  assert.equal(
    factExpectedText({ kind: 'scalar', label: '账单总额', expected: { value: 100, unit: 'CNY', tolerance: 0.01 } }),
    '¥100.00（容差 ±0.01）',
  )
  assert.equal(factExpectedText({ kind: 'scalar', label: 'x', expected: { value: null } }), '—')
})
