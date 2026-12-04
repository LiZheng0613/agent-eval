import { getCurrentInstance, onBeforeUnmount } from 'vue'

/**
 * 统一「最新请求」竞态守卫（R2 FINAL-38）。
 *
 * - 递增请求序号 `seq`，并自动 abort 上一次尚未完成的请求（AbortController）；
 * - `isLatest()` 判断本次请求是否仍为最新，过期响应一律忽略；
 * - 自动识别并忽略 AbortError / CanceledError（主动取消不是业务错误）；
 * - 在组件 setup 内使用时，`onBeforeUnmount` 自动取消在途请求。
 *
 * 用法：
 *
 * ```ts
 * const latest = useLatestRequest()
 * async function load() {
 *   const run = latest.begin()            // 返回 { seq, signal, isLatest }
 *   try {
 *     const data = await api.cases.list(query, run.signal)
 *     if (!run.isLatest()) return         // 已有更新的请求，丢弃
 *     items.value = data.items
 *   } catch (exc) {
 *     if (!run.isLatest() || isAbortError(exc)) return
 *     toast.error(errorMessage(exc))
 *   }
 * }
 * ```
 */

export interface LatestRequest {
  /** 递增序号，每次 begin() 唯一 */
  seq: number
  /** 透传给 fetch / API 调用的 AbortSignal */
  signal: AbortSignal
  /** 本次请求是否仍为最新 */
  isLatest: () => boolean
}

export type LatestOutcome<T> =
  | { status: 'success'; value: T; request: LatestRequest }
  | { status: 'cancelled'; request: LatestRequest }
  | { status: 'error'; error: unknown; request: LatestRequest }

/** AbortError（fetch）/ CanceledError（axios 风格）统一识别 */
export function isAbortError(error: unknown): boolean {
  if (!error || typeof error !== 'object') return false
  const name = (error as { name?: unknown }).name
  return name === 'AbortError' || name === 'CanceledError'
}

export function useLatestRequest() {
  let seq = 0
  let controller: AbortController | null = null

  function cancel(): void {
    if (controller) {
      controller.abort()
      controller = null
    }
    // 让所有在途请求立即过期
    seq += 1
  }

  function begin(): LatestRequest {
    if (controller) controller.abort()
    controller = new AbortController()
    seq += 1
    const current = seq
    const signal = controller.signal
    return {
      seq: current,
      signal,
      isLatest: () => current === seq && !signal.aborted,
    }
  }

  async function run<T>(task: (signal: AbortSignal, request: LatestRequest) => Promise<T>): Promise<LatestOutcome<T>> {
    const request = begin()
    try {
      const value = await task(request.signal, request)
      if (!request.isLatest()) return { status: 'cancelled', request }
      return { status: 'success', value, request }
    } catch (error) {
      if (isAbortError(error) || !request.isLatest()) return { status: 'cancelled', request }
      return { status: 'error', error, request }
    }
  }

  // 组件内使用时自动在卸载前取消；非组件环境（如单测/普通脚本）静默跳过
  if (getCurrentInstance()) {
    onBeforeUnmount(() => cancel())
  }

  return { begin, run, cancel, currentSeq: () => seq }
}
