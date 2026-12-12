<script setup lang="ts">
/**
 * 单笔执行详情上一条 / 下一条切换条。
 *
 * 顶部与底部复用同一个组件，位置计数与加载态完全由父级传入，
 * 组件本身不发请求，只负责渲染和发出切换意图。
 */
import { computed } from 'vue'

const props = withDefaults(
  defineProps<{
    position: number
    total: number
    atStart?: boolean
    atEnd?: boolean
    loading?: 'prev' | 'next' | null
    locating?: boolean
    unlocated?: boolean
    compact?: boolean
  }>(),
  {
    atStart: false,
    atEnd: false,
    loading: null,
    locating: false,
    unlocated: false,
    compact: false,
  },
)

const emit = defineEmits<{
  (event: 'prev'): void
  (event: 'next'): void
  (event: 'retry'): void
}>()

const prevDisabled = computed(
  () => props.atStart || props.locating || props.unlocated || props.loading !== null || props.total <= 0,
)
const nextDisabled = computed(
  () => props.atEnd || props.locating || props.unlocated || props.loading !== null || props.total <= 0,
)
</script>

<template>
  <div
    class="inline-flex min-h-8 flex-none items-center gap-0.5 rounded-full border border-line bg-white p-1 shadow-[0_1px_2px_rgba(17,24,39,0.04)]"
    role="group"
    aria-label="用例执行记录切换"
  >
    <span v-if="!compact" class="px-2 text-[9px] font-semibold uppercase tracking-[0.08em] text-slate-400">用例</span>

    <template v-if="locating">
      <span class="inline-flex items-center gap-1.5 px-2 text-[11px] text-slate-500">
        <span class="h-3 w-3 animate-spin rounded-full border-[1.5px] border-indigo-200 border-t-indigo-600" />
        正在定位…
      </span>
    </template>

    <template v-else-if="unlocated">
      <span class="inline-flex items-center gap-1.5 px-2 text-[10.5px] text-amber-700">
        <svg class="h-3.5 w-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
          <path d="M12 3.8 21 20H3Z" />
          <path d="M12 9v5M12 17.2v.2" />
        </svg>
        未定位到翻看队列
        <button
          type="button"
          class="rounded px-1 text-[10.5px] font-semibold text-indigo-700 underline decoration-dotted underline-offset-2 hover:bg-indigo-50"
          @click="emit('retry')"
        >
          按全部记录重试
        </button>
      </span>
    </template>

    <template v-else>
      <button
        type="button"
        class="inline-flex h-6 items-center gap-0.5 rounded-full px-2 text-[11px] font-medium text-slate-700 transition hover:bg-slate-100 hover:text-slate-900 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-indigo-200 disabled:cursor-not-allowed disabled:opacity-35"
        :disabled="prevDisabled"
        aria-keyshortcuts="J"
        :aria-label="`上一条执行记录（快捷键 J），当前第 ${position} 条，共 ${total} 条`"
        title="上一条（J）"
        @click="emit('prev')"
      >
        <span
          v-if="loading === 'prev'"
          class="mr-0.5 h-3 w-3 animate-spin rounded-full border-[1.5px] border-indigo-200 border-t-indigo-600"
        />
        <svg v-else class="h-3.5 w-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <path d="M12 19V5M6 11l6-6 6 6" />
        </svg>
        <span v-if="!compact && loading !== 'prev'" class="hidden sm:inline">上一条</span>
        <span v-else-if="!compact" class="hidden sm:inline">加载中</span>
      </button>

      <span
        class="inline-flex min-w-[62px] items-center justify-center gap-1 px-1 text-[11px] tabular-nums text-slate-500"
        aria-live="polite"
        title="按进入详情时的筛选与顺序"
      >
        <b class="text-[12px] font-bold text-ink">{{ Math.max(0, position) }}</b>
        <span>/</span>
        <span>{{ total }}</span>
      </span>

      <button
        type="button"
        class="inline-flex h-6 items-center gap-0.5 rounded-full px-2 text-[11px] font-medium text-slate-700 transition hover:bg-slate-100 hover:text-slate-900 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-indigo-200 disabled:cursor-not-allowed disabled:opacity-35"
        :disabled="nextDisabled"
        aria-keyshortcuts="K"
        :aria-label="`下一条执行记录（快捷键 K），当前第 ${position} 条，共 ${total} 条`"
        title="下一条（K）"
        @click="emit('next')"
      >
        <span v-if="loading === 'next'" class="mr-0.5 h-3 w-3 animate-spin rounded-full border-[1.5px] border-indigo-200 border-t-indigo-600" />
        <span v-if="!compact && loading !== 'next'" class="hidden sm:inline">下一条</span>
        <span v-else-if="!compact" class="hidden sm:inline">加载中</span>
        <svg class="h-3.5 w-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <path d="M12 5v14M18 13l-6 6-6-6" />
        </svg>
      </button>

      <span v-if="!compact" class="ml-0.5 hidden items-center gap-1 border-l border-line pl-1.5 md:inline-flex" title="快捷键：J 上一条 / K 下一条">
        <kbd class="inline-flex h-4 min-w-[15px] items-center justify-center rounded border border-slate-300 border-b-slate-400 bg-white px-1 font-mono text-[8px] leading-none text-slate-500 shadow-[0_1px_0_#e5e7eb]">J</kbd>
        <kbd class="inline-flex h-4 min-w-[15px] items-center justify-center rounded border border-slate-300 border-b-slate-400 bg-white px-1 font-mono text-[8px] leading-none text-slate-500 shadow-[0_1px_0_#e5e7eb]">K</kbd>
      </span>
    </template>
  </div>
</template>
