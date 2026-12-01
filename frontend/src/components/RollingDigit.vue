<script setup lang="ts">
import { nextTick, onBeforeUnmount, ref, watch } from 'vue'

const ROLL_MS = 240

const props = defineProps<{ value: number }>()

const strip = ref<HTMLElement | null>(null)
const offset = ref(clamp(props.value))
let timer: number | null = null

function clamp(value: number): number {
  return Math.max(0, Math.min(9, Math.trunc(value)))
}

function clearTimer(): void {
  if (timer !== null) {
    window.clearTimeout(timer)
    timer = null
  }
}

/** 立即切到目标位，不播放滚动（用于 9→0 的接缝或重置）。 */
function jumpTo(value: number): void {
  const element = strip.value
  if (element) element.style.transition = 'none'
  offset.value = value
  nextTick(() => {
    const target = strip.value
    if (!target) return
    // 强制一次布局，确保 transition: none 先生效，再恢复 CSS 过渡
    void target.offsetHeight
    window.requestAnimationFrame(() => {
      if (strip.value === target) target.style.transition = ''
    })
  })
}

watch(
  () => clamp(props.value),
  (target) => {
    if (target === offset.value) return
    clearTimer()

    if (offset.value === 9 && target === 0) {
      // 9 → 0：先向前滚到条带末尾的备用 0，再瞬移回顶部，
      // 视觉上继续向前进位，不会倒着滚。
      offset.value = 10
      timer = window.setTimeout(() => {
        timer = null
        jumpTo(0)
      }, ROLL_MS)
      return
    }

    if (offset.value === 10) {
      // 接缝期间又来了新值，直接贴合，避免停在备用 0
      jumpTo(target)
      return
    }

    if (target < offset.value) {
      // 正常推进不会回退；回退只可能来自任务重置，直接贴合
      jumpTo(target)
      return
    }

    offset.value = target
  },
)

onBeforeUnmount(clearTimer)
</script>

<template>
  <span class="rolling-digit" aria-hidden="true">
    <span
      ref="strip"
      class="rolling-digit__strip"
      :style="{ transform: `translateY(-${offset}em)` }"
    >
      <span v-for="digit in 11" :key="digit" class="rolling-digit__item">
        {{ (digit - 1) % 10 }}
      </span>
    </span>
  </span>
</template>

<style scoped>
.rolling-digit {
  display: inline-block;
  width: 0.62em;
  height: 1em;
  overflow: hidden;
  vertical-align: -0.04em;
  font-variant-numeric: tabular-nums;
  line-height: 1;
}

.rolling-digit__strip {
  display: flex;
  flex-direction: column;
  will-change: transform;
  transition: transform 240ms cubic-bezier(0.22, 0.61, 0.36, 1);
}

.rolling-digit__item {
  display: block;
  height: 1em;
  line-height: 1;
  text-align: center;
}
</style>
