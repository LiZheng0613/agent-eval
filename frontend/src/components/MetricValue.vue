<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { formatMs, formatNumber, formatPercent, formatScore, formatSeconds } from '../utils/format'

type MetricFormat = 'percent' | 'score' | 'ms' | 'number' | 'seconds'

const props = withDefaults(
  defineProps<{
    value: number | null | undefined
    format?: MetricFormat
    /** 追赶时长参考值：越大越慢，默认 620ms。 */
    duration?: number
  }>(),
  { format: 'number', duration: 620 },
)

const reduceQuery =
  typeof window !== 'undefined'
    ? window.matchMedia('(prefers-reduced-motion: reduce)')
    : null

/** 目标值：null / 非数字统一视为「无数据」。 */
const target = computed<number | null>(() => {
  const raw = props.value
  if (raw === null || raw === undefined) return null
  return Number.isFinite(raw) ? raw : null
})

/**
 * 显示值直接承接第一帧目标，不做入场自增：
 * 打开一个已完成任务时数字不应该假装从 0 涨上来，只有真实变化才补间。
 */
const shown = ref<number | null>(target.value)

let frame = 0
let last = 0

function stop(): void {
  if (frame) {
    cancelAnimationFrame(frame)
    frame = 0
  }
}

function tick(now: number): void {
  const goal = target.value
  if (goal === null) {
    stop()
    shown.value = null
    return
  }
  const dt = Math.min(64, Math.max(0, now - last))
  last = now
  const current = shown.value ?? goal
  const delta = goal - current
  const tau = Math.max(70, props.duration / 4)
  if (Math.abs(delta) < 0.005) {
    shown.value = goal
    stop()
    return
  }
  shown.value = current + delta * (1 - Math.exp(-dt / tau))
  frame = requestAnimationFrame(tick)
}

watch(target, (next, previous) => {
  stop()
  if (next === null) {
    shown.value = null
    return
  }
  // 从无数据到有数据：直接落位，避免「—」慢慢跳成数字。
  if (shown.value === null || previous === null || previous === undefined) {
    shown.value = next
    return
  }
  if (reduceQuery?.matches) {
    shown.value = next
    return
  }
  // 连续更新时从当前显示值继续追赶，不重置到上一个目标，避免高频刷新时来回跳。
  last = performance.now()
  frame = requestAnimationFrame(tick)
})

onBeforeUnmount(stop)

const text = computed(() => {
  const value = shown.value
  if (value === null) return '—'
  switch (props.format) {
    case 'percent':
      return formatPercent(value, 1)
    case 'score':
      return formatScore(value)
    case 'ms':
      return formatMs(value)
    case 'seconds':
      return formatSeconds(value)
    default:
      return formatNumber(Math.round(value))
  }
})
</script>

<template>
  <span class="metric-value">{{ text }}</span>
</template>
