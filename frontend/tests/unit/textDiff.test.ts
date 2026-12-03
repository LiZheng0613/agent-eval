import assert from 'node:assert/strict'
import { test } from 'node:test'

import { MAX_DIFF_CELLS, diffText } from '../../src/utils/textDiff.ts'

test('短文本逐句 diff 行为不变', () => {
  const result = diffText('本期账单金额 100 元。共 3 笔。', '本期账单金额 100 元。共 4 笔。')
  assert.equal(result.degraded, undefined)
  assert.equal(result.changes, 1)
  assert.equal(result.hasDiff, true)
  assert.equal(result.rows[0].kind, 'same')
})

test('超过 MAX_DIFF_CELLS 自动降级为块级摘要且耗时可控', () => {
  const sentence = (index: number) => `第${index}句账单金额为${index}元。`
  const left = Array.from({ length: 3000 }, (_, index) => sentence(index)).join('')
  const right = Array.from({ length: 3000 }, (_, index) =>
    index === 2999 ? '结尾不同。' : sentence(index),
  ).join('')
  const started = performance.now()
  const result = diffText(left, right)
  const elapsed = performance.now() - started
  assert.ok(3000 * 3000 > MAX_DIFF_CELLS)
  assert.equal(result.degraded, true)
  assert.ok(elapsed < 500, `降级 diff 耗时 ${elapsed.toFixed(1)}ms`)
  assert.ok(result.rows.length <= 3001)
  // 公共前缀逐句对齐，结尾差异压缩为一行 change
  assert.equal(result.rows[result.rows.length - 1].kind, 'change')
})

test('完全一致的超长文本降级后无差异', () => {
  const text = Array.from({ length: 2000 }, (_, index) => `第${index}句。`).join('')
  const result = diffText(text, text)
  assert.equal(result.degraded, true)
  assert.equal(result.hasDiff, false)
})

test('空文本与空输入不受影响', () => {
  assert.deepEqual(diffText(null, null), { rows: [], changes: 0, extras: 0, missing: 0, hasDiff: false })
  const onlyRight = diffText('', '多出来的句子。')
  assert.equal(onlyRight.extras, 1)
  assert.equal(onlyRight.degraded, undefined)
})
