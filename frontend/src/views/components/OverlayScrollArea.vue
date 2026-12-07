<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'

const props = withDefaults(
  defineProps<{
    refreshKey?: string | number
    contentClass?: string
  }>(),
  {
    refreshKey: '',
    contentClass: '',
  },
)

const rootRef = ref<HTMLElement | null>(null)
const contentRef = ref<HTMLElement | null>(null)
const hovering = ref(false)
const metrics = ref({ scrollWidth: 0, clientWidth: 0, scrollLeft: 0 })
let resizeObserver: ResizeObserver | null = null

const hasOverflow = computed(
  () => metrics.value.scrollWidth > metrics.value.clientWidth + 1,
)
const canScrollLeft = computed(() => metrics.value.scrollLeft > 1)
const canScrollRight = computed(() => {
  const { scrollWidth, clientWidth, scrollLeft } = metrics.value
  return scrollLeft + clientWidth < scrollWidth - 1
})

function measure(): void {
  const el = contentRef.value
  if (!el) return
  metrics.value = {
    scrollWidth: el.scrollWidth,
    clientWidth: el.clientWidth,
    scrollLeft: el.scrollLeft,
  }
}

function scrollBy(direction: -1 | 1): void {
  const el = contentRef.value
  if (!el) return
  const step = Math.max(160, Math.round(el.clientWidth * 0.8))
  el.scrollBy({ left: direction * step, behavior: 'smooth' })
}

watch(
  () => props.refreshKey,
  async () => {
    await nextTick()
    measure()
  },
)

onMounted(() => {
  measure()
  window.addEventListener('resize', measure)
  if (typeof ResizeObserver !== 'undefined' && rootRef.value) {
    resizeObserver = new ResizeObserver(measure)
    resizeObserver.observe(rootRef.value)
  }
})

onBeforeUnmount(() => {
  window.removeEventListener('resize', measure)
  resizeObserver?.disconnect()
})
</script>

<template>
  <div
    ref="rootRef"
    class="relative min-w-0"
    @mouseenter="hovering = true"
    @mouseleave="hovering = false"
    @focusin="hovering = true"
    @focusout="hovering = false"
  >
    <div
      ref="contentRef"
      class="overlay-content flex overflow-x-auto"
      :class="[contentClass, hasOverflow ? 'px-5' : '']"
      @scroll="measure"
    >
      <slot />
    </div>
    <button
      v-if="hovering && hasOverflow && canScrollLeft"
      type="button"
      class="scroll-arrow scroll-arrow-left"
      aria-label="向左滚动"
      @click.stop="scrollBy(-1)"
    >
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
        <path stroke-linecap="round" stroke-linejoin="round" d="m15 18-6-6 6-6" />
      </svg>
    </button>
    <button
      v-if="hovering && hasOverflow && canScrollRight"
      type="button"
      class="scroll-arrow scroll-arrow-right"
      aria-label="向右滚动"
      @click.stop="scrollBy(1)"
    >
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
        <path stroke-linecap="round" stroke-linejoin="round" d="m9 18 6-6-6-6" />
      </svg>
    </button>
  </div>
</template>

<style scoped>
.overlay-content {
  scrollbar-width: none;
}
.overlay-content::-webkit-scrollbar {
  display: none;
}
.scroll-arrow {
  position: absolute;
  top: 50%;
  z-index: 10;
  display: inline-flex;
  height: 20px;
  width: 20px;
  align-items: center;
  justify-content: center;
  border: 1px solid rgba(255, 255, 255, 0.5);
  border-radius: 999px;
  background: rgba(255, 255, 255, 0.52);
  color: rgba(71, 85, 105, 0.65);
  box-shadow: 0 2px 8px rgba(15, 23, 42, 0.06);
  backdrop-filter: blur(8px);
  transform: translateY(-50%);
  cursor: pointer;
  transition: background-color 0.15s ease, color 0.15s ease, opacity 0.15s ease;
}
.scroll-arrow:hover {
  background: rgba(255, 255, 255, 0.9);
  color: #0f172a;
}
.scroll-arrow svg {
  height: 12px;
  width: 12px;
}
.scroll-arrow-left {
  left: 0;
}
.scroll-arrow-right {
  right: 0;
}
</style>
