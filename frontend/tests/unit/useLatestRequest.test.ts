import assert from 'node:assert/strict'
import { test } from 'node:test'

import {
  isAbortError,
  useLatestRequest,
  type LatestRequest,
} from '../../src/composables/useLatestRequest.ts'

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason?: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

/** 模拟 fetch：signal 中止时以 DOMException AbortError 拒绝 */
function fetchLike<T>(signal: AbortSignal, deferredResult: ReturnType<typeof deferred<T>>): Promise<T> {
  return new Promise<T>((resolve, reject) => {
    signal.addEventListener(
      'abort',
      () => {
        const error = new DOMException('The operation was aborted.', 'AbortError')
        deferredResult.reject(error)
        reject(error)
      },
      { once: true },
    )
    deferredResult.promise.then(resolve, reject)
  })
}

test('begin() 递增序号并自动 abort 上一次在途请求', async () => {
  const latest = useLatestRequest()
  const first = latest.begin()
  const firstResult = deferred<number>()
  const firstPromise = fetchLike(first.signal, firstResult)

  const second = latest.begin()
  assert.equal(second.seq, first.seq + 1)
  assert.equal(first.signal.aborted, true)
  assert.equal(first.isLatest(), false)
  assert.equal(second.isLatest(), true)

  await assert.rejects(firstPromise, (error: unknown) => isAbortError(error))
  firstResult.resolve(1)
})

test('过期响应被忽略：只有最新请求允许渲染', async () => {
  const latest = useLatestRequest()
  const applied: string[] = []

  const run1 = latest.begin()
  const d1 = deferred<string>()
  const p1 = fetchLike(run1.signal, d1).catch(() => 'stale')
  const run2 = latest.begin()
  const d2 = deferred<string>()
  const p2 = fetchLike(run2.signal, d2).catch(() => 'stale')

  d2.resolve('second')
  await p2
  if (run2.isLatest()) applied.push('second')
  d1.resolve('first')
  assert.equal(await p1, 'stale')
  if (run1.isLatest()) applied.push('first')

  assert.deepEqual(applied, ['second'])
})

test('cancel() 让所有在途请求过期（卸载时自动取消的语义）', () => {
  const latest = useLatestRequest()
  const run = latest.begin()
  assert.equal(run.isLatest(), true)
  latest.cancel()
  assert.equal(run.signal.aborted, true)
  assert.equal(run.isLatest(), false)
})

test('run() 返回区分成功 / 取消 / 错误的结果，AbortError 不当作业务错误', async () => {
  const latest = useLatestRequest()
  const ok = await latest.run(async () => 42)
  assert.equal(ok.status, 'success')
  assert.ok(ok.status === 'success' && ok.value === 42)

  const outcome = await latest.run(async (signal: AbortSignal) => {
    await new Promise((resolve) => setTimeout(resolve, 50))
    signal.throwIfAborted()
    return 'late'
  })
  // 没有更新的请求，run 正常完成
  assert.equal(outcome.status, 'success')

  const cancelled = await latest.run(async () => {
    const error = new DOMException('aborted', 'AbortError')
    throw error
  })
  assert.equal(cancelled.status, 'cancelled')

  const failed = await latest.run(async () => {
    throw new Error('boom')
  })
  assert.equal(failed.status, 'error')
  assert.ok(failed.status === 'error' && failed.error instanceof Error)
})

test('同一信号不会被两次 begin 复用', () => {
  const latest = useLatestRequest()
  const a: LatestRequest = latest.begin()
  const b: LatestRequest = latest.begin()
  assert.notEqual(a.signal, b.signal)
  assert.equal(b.signal.aborted, false)
})

test('isAbortError 识别 AbortError / CanceledError，放过普通错误', () => {
  assert.equal(isAbortError(new DOMException('x', 'AbortError')), true)
  assert.equal(isAbortError(Object.assign(new Error('x'), { name: 'CanceledError' })), true)
  assert.equal(isAbortError(new Error('x')), false)
  assert.equal(isAbortError(null), false)
  assert.equal(isAbortError('AbortError'), false)
})
