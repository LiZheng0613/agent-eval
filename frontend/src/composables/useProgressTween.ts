import { onBeforeUnmount, ref, watch, type Ref } from 'vue'

type NumberSource = Ref<number> | (() => number)

export interface ProgressTweenOptions {
  /** 追赶速度：越小越快，默认 220ms。 */
  tau?: number
  /** 短暂回退的保持时间，默认 900ms。 */
  regressionGrace?: number
  /** 持续回退时用于慢速对账的时间常数，默认 420ms。 */
  regressionTau?: number
  /** 小于该差值时直接吸附到目标，避免无限逼近。 */
  snapThreshold?: number
  /**
   * 目标一次性下跌超过该值时视为重置（换任务 / 重新执行），
   * 直接吸附而不是先保持、再慢速倒退。
   */
  snapDrop?: number
}

export interface ProgressTween {
  shown: Ref<number>
  reset: (value?: number) => void
}

/**
 * 把分段到达的目标值插值成一个连续显示值。
 *
 * - 宽度、条数、百分比都应从同一个 shown 取值，避免各自 transition。
 * - 短暂回退（重算 / 乱序快照）先保持；持续回退才慢速对账。
 * - 目标大幅下跌（重新执行）直接吸附，等待组件层 reset。
 */
export function useProgressTween(
  target: NumberSource,
  options: ProgressTweenOptions = {},
): ProgressTween {
  const read = typeof target === 'function' ? target : () => target.value
  const initialRaw = read()
  const initial = Number.isFinite(initialRaw) ? initialRaw : 0
  const shown = ref(initial)

  const tau = options.tau ?? 220
  const regressionGrace = options.regressionGrace ?? 900
  const regressionTau = options.regressionTau ?? 420
  const snapThreshold = options.snapThreshold ?? 0.02
  const snapDrop = options.snapDrop ?? Number.POSITIVE_INFINITY

  const reduceQuery =
    typeof window !== 'undefined'
      ? window.matchMedia('(prefers-reduced-motion: reduce)')
      : null

  let frame = 0
  let last = typeof performance !== 'undefined' ? performance.now() : 0
  let regressionAt = 0

  function stop(): void {
    if (frame) {
      window.cancelAnimationFrame(frame)
      frame = 0
    }
  }

  function ensureRunning(): void {
    if (typeof window === 'undefined' || frame) return
    last = typeof performance !== 'undefined' ? performance.now() : 0
    frame = window.requestAnimationFrame(tick)
  }

  function reset(value = read()): void {
    stop()
    shown.value = Number.isFinite(value) ? value : 0
    regressionAt = 0
    last = typeof performance !== 'undefined' ? performance.now() : 0
  }

  function tick(now: number): void {
    frame = 0
    const dt = Math.min(64, Math.max(0, now - last))
    last = now
    const rawGoal = read()
    const goal = Number.isFinite(rawGoal) ? rawGoal : 0

    if (reduceQuery?.matches) {
      shown.value = goal
      regressionAt = 0
      return
    }
    if (goal < shown.value) {
      if (shown.value - goal >= snapDrop) {
        // 重新执行 / 切换任务：避免从 100% 慢慢倒退回 0
        shown.value = goal
        regressionAt = 0
      } else {
        if (!regressionAt) regressionAt = now
        if (now - regressionAt >= regressionGrace) {
          const factor = 1 - Math.exp(-dt / regressionTau)
          shown.value += (goal - shown.value) * factor
        }
      }
    } else {
      regressionAt = 0
      const factor = 1 - Math.exp(-dt / tau)
      shown.value += (goal - shown.value) * factor
    }

    if (Math.abs(goal - shown.value) < snapThreshold) {
      shown.value = goal
      regressionAt = 0
      return
    }
    frame = window.requestAnimationFrame(tick)
  }

  watch(read, (next) => {
    const goal = Number.isFinite(next) ? next : 0
    if (reduceQuery?.matches) {
      stop()
      shown.value = goal
      regressionAt = 0
      return
    }
    if (goal !== shown.value) {
      ensureRunning()
    }
  })

  onBeforeUnmount(stop)

  return { shown, reset }
}
