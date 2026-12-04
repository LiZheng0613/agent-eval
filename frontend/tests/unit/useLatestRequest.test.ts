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

/**
 * 模拟 TasksView.load 的修复后语义（silent 不打断手动加载 + 最新请求兜底复位）。
 * 回归 M-05：手动加载在途时到来静默刷新，最终 loading 必须归 false。
 */
function createTasksLoader(
  latest: ReturnType<typeof useLatestRequest>,
  api: (signal: AbortSignal) => Promise<string>,
) {
  const state = { loading: false, data: '' }
  async function load(silent = false): Promise<boolean> {
    if (silent && state.loading) return false
    const run = latest.begin()
    if (!silent) state.loading = true
    try {
      const value = await api(run.signal)
      if (!run.isLatest()) return false
      state.data = value
      return true
    } catch {
      return false
    } finally {
      if (run.isLatest()) state.loading = false
    }
  }
  return { state, load }
}

test('手动加载在途时静默刷新被跳过，且 loading 最终归 false', async () => {
  const latest = useLatestRequest()
  const manualResult = deferred<string>()
  let manualAborted = false
  const loader = createTasksLoader(latest, (signal) => {
    signal.addEventListener('abort', () => {
      manualAborted = true
    })
    return fetchLike(signal, manualResult)
  })

  const manualPromise = loader.load(false)
  assert.equal(loader.state.loading, true)

  // 静默刷新到来：必须直接跳过，不得 abort 手动请求
  const skipped = await loader.load(true)
  assert.equal(skipped, false)
  assert.equal(manualAborted, false, '静默刷新不得取消在途的手动加载')
  assert.equal(latest.currentSeq(), 1, '跳过静默刷新不应递增请求序号')

  manualResult.resolve('manual-data')
  assert.equal(await manualPromise, true)
  assert.equal(loader.state.loading, false, '手动加载完成后 loading 必须复位')
  assert.equal(loader.state.data, 'manual-data')
})

test('静默请求被后续手动加载接管时 loading 仍能复位', async () => {
  const latest = useLatestRequest()
  const silentResult = deferred<string>()
  const manualResult = deferred<string>()
  let first = true
  const loader = createTasksLoader(latest, (signal) => {
    if (first) {
      first = false
      return fetchLike(signal, silentResult)
    }
    return fetchLike(signal, manualResult)
  })

  const silentPromise = loader.load(true)
  const manualPromise = loader.load(false)
  assert.equal(loader.state.loading, true)

  // 静默请求被 abort，旧 finally 不复位；由最新的手动请求负责复位
  await silentPromise
  assert.equal(loader.state.loading, true, '旧静默请求不得提前复位 loading')

  manualResult.resolve('manual-data')
  assert.equal(await manualPromise, true)
  assert.equal(loader.state.loading, false, '最新手动请求完成后 loading 必须复位')
  assert.equal(loader.state.data, 'manual-data')
})
