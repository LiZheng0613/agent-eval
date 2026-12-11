<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { statusLabel } from '../utils/format'

const props = withDefaults(
  defineProps<{ status?: string | null; size?: 'sm' | 'md'; label?: string | null }>(),
  {
    status: null,
    size: 'md',
    label: null,
  },
)

function effectiveLabel(status?: string | null, label?: string | null): string {
  return label ?? statusLabel(status)
}

const displayStatus = ref<string | null>(props.status ?? null)
const displayLabel = ref(effectiveLabel(props.status, props.label))
const flipping = ref(false)

const reduceQuery =
  typeof window !== 'undefined'
    ? window.matchMedia('(prefers-reduced-motion: reduce)')
    : null

let swapTimer: number | null = null
let endTimer: number | null = null

function clearTimers(): void {
  if (swapTimer !== null) {
    window.clearTimeout(swapTimer)
    swapTimer = null
  }
  if (endTimer !== null) {
    window.clearTimeout(endTimer)
    endTimer = null
  }
}

watch(
  () => [props.status, props.label] as const,
  () => {
    const nextStatus = props.status ?? null
    const nextLabel = effectiveLabel(props.status, props.label)
    // 先清理旧定时器，防止 200ms 内 A → B → A 往返时残留 swapTimer 把展示状态覆写成 B
    clearTimers()
    if (nextStatus === displayStatus.value && nextLabel === displayLabel.value) {
      flipping.value = false
      return
    }

    if (reduceQuery?.matches) {
      displayStatus.value = nextStatus
      displayLabel.value = nextLabel
      flipping.value = false
      return
    }

    flipping.value = true
    // 翻转 90° 时换面：此刻不可见，避免看到文字/颜色的跳变
    swapTimer = window.setTimeout(() => {
      displayStatus.value = nextStatus
      displayLabel.value = nextLabel
      swapTimer = null
    }, 200)
    endTimer = window.setTimeout(() => {
      flipping.value = false
      endTimer = null
    }, 430)
  },
)

onBeforeUnmount(clearTimers)

const tone = computed(() => {
  const value = (displayStatus.value ?? '').toUpperCase()
  if (['PASS', 'COMPLETED', 'ACTIVE', 'UP', 'GOAL_ACHIEVED', 'SUCCESS'].includes(value)) {
    return 'border-emerald-200 bg-emerald-50 text-emerald-700'
  }
  if (['FAIL', 'ERROR', 'FAILED', 'DOWN', 'REPETITION_ABORT'].includes(value)) {
    return 'border-rose-200 bg-rose-50 text-rose-700'
  }
  if (['MAX_TURNS_EXCEEDED', 'GIVE_UP'].includes(value)) {
    return 'border-amber-200 bg-amber-50 text-amber-700'
  }
  if (['RUNNING', 'SANDBOX'].includes(value)) {
    return 'border-indigo-200 bg-indigo-50 text-indigo-700'
  }
  if (['ABORTING'].includes(value)) {
    return 'border-amber-200 bg-amber-50 text-amber-700'
  }
  if (['SCHEDULED'].includes(value)) {
    return 'border-sky-200 bg-sky-50 text-sky-700'
  }
  if (['PENDING', 'QUEUED', 'DRAFT', 'ABORTED', 'DISABLED'].includes(value)) {
    return 'border-slate-200 bg-slate-100 text-slate-600'
  }
  return 'border-sky-200 bg-sky-50 text-sky-700'
})

const dotTone = computed(() => {
  const value = (displayStatus.value ?? '').toUpperCase()
  if (['PASS', 'COMPLETED', 'ACTIVE', 'UP', 'GOAL_ACHIEVED'].includes(value)) return 'bg-emerald-500'
  if (['FAIL', 'ERROR', 'FAILED', 'DOWN', 'REPETITION_ABORT'].includes(value)) return 'bg-rose-500'
  if (['MAX_TURNS_EXCEEDED', 'GIVE_UP', 'ABORTING'].includes(value)) return 'bg-amber-500'
  if (['RUNNING', 'SANDBOX'].includes(value)) return 'bg-indigo-500 animate-pulse'
  return 'bg-slate-400'
})
</script>

<template>
  <span
    class="status-pill inline-flex items-center gap-1.5 whitespace-nowrap rounded-full border font-medium"
    :class="[
      tone,
      size === 'sm' ? 'min-w-[74px] justify-center px-2 py-0.5 text-[10px]' : 'px-2.5 py-0.5 text-[11px]',
      flipping ? 'is-flipping' : '',
    ]"
  >
    <span class="h-1.5 w-1.5 rounded-full" :class="dotTone" aria-hidden="true" />
    {{ displayLabel }}
  </span>
</template>
