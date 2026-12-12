<script setup lang="ts">
/**
 * 本批次结果队列抽屉。
 *
 * 这是一个独立的模态抽屉：拥有自己的遮罩、焦点闭环、Esc / 点击遮罩关闭和滚动锁定，
 * 不复用全局弹窗状态，也不影响页面上的其他抽屉。内部只负责展示当前冻结队列、
 * 范围切换、搜索与跳转，不做业务查询。
 */
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useBackdropDismiss } from '../composables/useBackdropDismiss'
import { isConfirmOpen } from '../composables/useConfirm'
import type { ExecutionQueueRow, TriageQueueQuery } from '../utils/executionQueue'
import { statusLabel } from '../utils/format'
import StatusPill from './StatusPill.vue'

const props = withDefaults(
  defineProps<{
    open: boolean
    rows: ExecutionQueueRow[]
    scope: 'all' | 'failed'
    currentId: number | null
    allTotal: number
    failedTotal: number | null
    loadedPages: number
    pageCount: number
    loadingMore?: boolean
    source?: 'executions' | 'triage'
    triageQuery?: TriageQueueQuery | null
  }>(),
  {
    failedTotal: null,
    loadingMore: false,
    source: 'executions',
    triageQuery: null,
  },
)

const emit = defineEmits<{
  (event: 'close'): void
  (event: 'select', id: number): void
  (event: 'scope', scope: 'all' | 'failed'): void
  (event: 'load-more'): void
}>()

const panelRef = ref<HTMLElement | null>(null)
const listRef = ref<HTMLElement | null>(null)
const search = ref('')
let previousFocus: HTMLElement | null = null
let previousBodyOverflow: string | null = null

const { onBackdropPointerDown, onBackdropClick } = useBackdropDismiss(
  () => emit('close'),
  () => props.open,
)

const normalizedKeyword = computed(() => search.value.trim().toLowerCase())
const visibleRows = computed(() => {
  const keyword = normalizedKeyword.value
  if (!keyword) return props.rows
  return props.rows.filter((row) =>
    `${row.case_code ?? ''} ${row.case_name ?? ''} ${row.owner ?? ''}`.toLowerCase().includes(keyword),
  )
})

const allLoaded = computed(() => props.loadedPages >= props.pageCount)
const isTriage = computed(() => props.source === 'triage')

const TRIAGE_STAGE_LABELS: Record<string, string> = {
  UNASSIGNED: '待分派',
  IN_PROGRESS: '处理中',
  PENDING_VERIFY: '待复核',
  DONE: '已关闭',
  IGNORED: '无需处理',
}

const triageFilterChips = computed<Array<{ label: string; tone: string }>>(() => {
  const query = props.triageQuery
  if (!query) return []
  const chips: Array<{ label: string; tone: string }> = []
  chips.push({
    label: query.scope === 'actionable' ? '全部处理记录' : '未关闭任务队列',
    tone: 'border-brand-edge bg-brand-soft text-brand-deep',
  })
  if (query.stage) {
    chips.push({
      label: TRIAGE_STAGE_LABELS[query.stage] ?? query.stage,
      tone: 'border-sky-200 bg-sky-50 text-sky-700',
    })
  }
  if (query.priority) {
    chips.push({
      label: `优先级 ${query.priority}`,
      tone: 'border-amber-200 bg-amber-50 text-amber-700',
    })
  }
  if (query.assignee) {
    chips.push({
      label: `处理人 ${query.assignee}`,
      tone: 'border-slate-200 bg-slate-50 text-slate-600',
    })
  } else if (query.mine) {
    chips.push({ label: '只看我的', tone: 'border-slate-200 bg-slate-50 text-slate-600' })
  }
  if (query.issue_type) {
    chips.push({
      label: `归属 ${query.issue_type}`,
      tone: 'border-slate-200 bg-slate-50 text-slate-600',
    })
  } else if (query.issue_type_unset) {
    chips.push({ label: '归属未填', tone: 'border-slate-200 bg-slate-50 text-slate-600' })
  }
  if (query.tag) {
    chips.push({ label: `#${query.tag}`, tone: 'border-slate-200 bg-slate-50 text-slate-600' })
  }
  if (query.keyword) {
    chips.push({ label: `搜索 ${query.keyword}`, tone: 'border-slate-200 bg-slate-50 text-slate-600' })
  }
  return chips
})

function isCurrent(row: ExecutionQueueRow): boolean {
  return row.id === props.currentId
}

function scoreTone(row: ExecutionQueueRow): string {
  if (row.total_score === null || row.total_score === undefined) return 'text-slate-400'
  if (row.status === 'FAIL') return 'text-rose-600'
  if (row.total_score < 80) return 'text-amber-600'
  return 'text-slate-800'
}

function scrollCurrentIntoView(): void {
  void nextTick(() => {
    const container = listRef.value
    if (!container) return
    const current = container.querySelector<HTMLElement>('[data-current="true"]')
    current?.scrollIntoView?.({ block: 'nearest' })
  })
}

function onPanelKeydown(event: KeyboardEvent): void {
  if (event.key !== 'Tab') return
  const panel = panelRef.value
  if (!panel) return
  const focusable = Array.from(
    panel.querySelectorAll<HTMLElement>(
      'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), summary, [tabindex]:not([tabindex="-1"])',
    ),
  ).filter((element) => element.getClientRects().length > 0)
  if (!focusable.length) return
  const first = focusable[0]
  const last = focusable[focusable.length - 1]
  const active = document.activeElement
  if (event.shiftKey && (active === first || active === panel)) {
    event.preventDefault()
    last.focus()
  } else if (!event.shiftKey && active === last) {
    event.preventDefault()
    first.focus()
  }
}

function hasNestedDialog(): boolean {
  const panel = panelRef.value
  if (!panel) return false
  return [...document.querySelectorAll<HTMLElement>('[role="dialog"]')].some(
    (element) =>
      element !== panel &&
      !panel.contains(element) &&
      element.getAttribute('aria-hidden') !== 'true' &&
      element.getBoundingClientRect().width > 0,
  )
}

function onWindowKeydown(event: KeyboardEvent): void {
  if (!props.open || event.key !== 'Escape') return
  // 确认弹窗或上层弹层优先处理 Esc；本抽屉只关闭自己。
  if (isConfirmOpen() || hasNestedDialog()) return
  event.preventDefault()
  emit('close')
}

function lockBody(): void {
  if (previousBodyOverflow !== null) return
  previousBodyOverflow = document.body.style.overflow
  document.body.style.overflow = 'hidden'
}

function unlockBody(): void {
  if (previousBodyOverflow === null) return
  document.body.style.overflow = previousBodyOverflow
  previousBodyOverflow = null
}

function restoreFocusAfterClose(): void {
  unlockBody()
  const target =
    previousFocus ??
    document.querySelector<HTMLElement>('[aria-controls="execution-queue"]')
  previousFocus = null
  target?.focus({ preventScroll: true })
}

watch(
  () => props.open,
  async (open, wasOpen) => {
    if (open) {
      const active = document.activeElement
      previousFocus =
        active instanceof HTMLElement && active !== document.body && !active.closest('[role="dialog"]')
          ? active
          : document.querySelector<HTMLElement>('[aria-controls="execution-queue"]')
      lockBody()
      await nextTick()
      panelRef.value?.focus({ preventScroll: true })
      scrollCurrentIntoView()
      return
    }
    search.value = ''
    // 等离场动画结束、被遮罩覆盖的页面重新可见后再恢复焦点与滚动。
    if (wasOpen && !document.querySelector('.exec-queue-overlay')) {
      restoreFocusAfterClose()
    }
  },
  { immediate: true },
)

function onAfterLeave(): void {
  if (props.open) return
  restoreFocusAfterClose()
}

watch(
  () => [props.currentId, props.rows.length, props.scope],
  () => {
    if (props.open) scrollCurrentIntoView()
  },
)

onMounted(() => window.addEventListener('keydown', onWindowKeydown))

onBeforeUnmount(() => {
  window.removeEventListener('keydown', onWindowKeydown)
  unlockBody()
})
</script>

<template>
  <Teleport to="body">
    <Transition name="exec-queue" @after-leave="onAfterLeave">
      <div
        v-if="open"
        class="exec-queue-overlay fixed inset-0 z-50 bg-slate-950/25 backdrop-blur-[2px]"
        @pointerdown="onBackdropPointerDown"
        @click="onBackdropClick"
      >
        <aside
          id="execution-queue"
          ref="panelRef"
          tabindex="-1"
          role="dialog"
          aria-modal="true"
          :aria-label="isTriage ? '任务队列' : '本批次结果队列'"
          class="exec-queue-panel absolute right-0 top-0 flex h-full w-full max-w-[430px] flex-col overflow-hidden rounded-l-tile border-l border-line bg-canvas shadow-tile-lift outline-none"
          @keydown="onPanelKeydown"
        >
          <header class="flex-none border-b border-line bg-white px-5 pb-4 pt-4">
            <div class="flex items-start justify-between gap-3">
              <div class="min-w-0">
                <p class="exec-queue-eyebrow">{{ isTriage ? 'Triage queue' : 'Execution queue' }}</p>
                <h2 class="mt-1 text-lg font-semibold tracking-[-0.02em] text-ink">{{ isTriage ? '任务队列' : '本批次结果' }}</h2>
                <p class="mt-1 text-xs text-slate-500">
                  {{ isTriage ? '按任务视图当前筛选与顺序 · 队列已冻结' : '按进入详情时的筛选与顺序 · 队列已冻结' }}
                </p>
              </div>
              <button
                type="button"
                class="grid h-8 w-8 flex-none place-items-center rounded-xl border border-line bg-white text-slate-400 transition hover:border-slate-300 hover:bg-slate-50 hover:text-slate-700"
                aria-label="关闭结果队列"
                title="关闭（Esc）"
                @click="emit('close')"
              >
                <svg class="h-3.5 w-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round">
                  <path d="M6 6l12 12M18 6 6 18" />
                </svg>
              </button>
            </div>
          </header>

          <div class="flex-none space-y-2.5 border-b border-line bg-white px-4 py-3">
            <div v-if="!isTriage" class="grid grid-cols-2 gap-2" role="group" aria-label="队列范围">
              <button
                type="button"
                class="group rounded-xl border px-3 py-2 text-left transition"
                :class="
                  scope === 'all'
                    ? 'border-brand-edge bg-brand-soft/70 shadow-[inset_0_0_0_1px_rgba(224,231,255,0.9)]'
                    : 'border-line bg-white hover:border-slate-300 hover:bg-slate-50'
                "
                :aria-pressed="scope === 'all'"
                @click="emit('scope', 'all')"
              >
                <span class="flex items-center justify-between gap-2">
                  <span class="text-[10px] font-semibold uppercase tracking-[0.08em] text-slate-500">全部</span>
                  <span
                    class="h-1.5 w-1.5 rounded-full transition"
                    :class="scope === 'all' ? 'bg-brand' : 'bg-slate-300'"
                  />
                </span>
                <span class="mt-0.5 block text-lg font-semibold tabular-nums text-ink">{{ allTotal }}</span>
                <span class="text-[9.5px] text-slate-400">本批次执行</span>
              </button>
              <button
                type="button"
                class="group rounded-xl border px-3 py-2 text-left transition"
                :class="
                  scope === 'failed'
                    ? 'border-rose-200 bg-rose-50/80 shadow-[inset_0_0_0_1px_rgba(254,205,211,0.9)]'
                    : 'border-line bg-white hover:border-slate-300 hover:bg-slate-50'
                "
                :aria-pressed="scope === 'failed'"
                @click="emit('scope', 'failed')"
              >
                <span class="flex items-center justify-between gap-2">
                  <span class="text-[10px] font-semibold uppercase tracking-[0.08em] text-slate-500">未通过</span>
                  <span
                    class="h-1.5 w-1.5 rounded-full transition"
                    :class="scope === 'failed' ? 'bg-rose-500' : 'bg-slate-300'"
                  />
                </span>
                <span class="mt-0.5 block text-lg font-semibold tabular-nums" :class="scope === 'failed' ? 'text-rose-700' : 'text-ink'">
                  {{ failedTotal ?? '—' }}
                </span>
                <span class="text-[9.5px] text-slate-400">失败 · 异常 · 轮次超限</span>
              </button>
            </div>

            <div v-else class="rounded-xl border border-line bg-white p-3">
              <div class="flex items-start justify-between gap-3">
                <div class="min-w-0">
                  <p class="text-[10px] font-semibold uppercase tracking-[0.08em] text-slate-500">当前任务队列</p>
                  <p class="mt-1 text-[10px] leading-4 text-slate-500">筛选继承任务视图，翻页按当前队列顺序</p>
                </div>
                <span class="text-2xl font-semibold tabular-nums text-ink">{{ allTotal }}</span>
              </div>
              <div v-if="triageFilterChips.length" class="mt-2 flex flex-wrap gap-1.5">
                <span
                  v-for="chip in triageFilterChips"
                  :key="chip.label"
                  class="rounded-md border px-1.5 py-0.5 text-[9px] font-medium"
                  :class="chip.tone"
                >
                  {{ chip.label }}
                </span>
              </div>
            </div>

            <label class="relative block">
              <svg class="pointer-events-none absolute left-3 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-slate-400" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round">
                <circle cx="11" cy="11" r="7" />
                <path d="m20.5 20.5-4-4" />
              </svg>
              <input
                v-model="search"
                type="search"
                class="h-9 w-full rounded-xl border border-line bg-white pl-9 pr-3 text-xs text-ink outline-none transition placeholder:text-slate-400 focus:border-brand focus:ring-2 focus:ring-brand/10"
                placeholder="搜索用例编号 / 名称 / 负责人"
                autocomplete="off"
                aria-label="搜索本批次执行记录"
              />
            </label>
          </div>

          <div ref="listRef" class="min-h-0 flex-1 overflow-y-auto px-3 py-3" role="list">
            <div class="space-y-1.5">
              <button
                v-for="(row, index) in visibleRows"
                :key="row.id"
                type="button"
                role="listitem"
                class="group flex w-full items-center gap-3 rounded-xl border px-3 py-2.5 text-left transition"
                :class="
                  isCurrent(row)
                    ? 'border-brand-edge bg-brand-soft/70 shadow-[inset_3px_0_0_0_var(--color-brand)]'
                    : 'border-transparent hover:border-line hover:bg-white'
                "
                :data-current="isCurrent(row) ? 'true' : 'false'"
                :data-execution-id="row.id"
                :aria-current="isCurrent(row) ? 'true' : 'false'"
                :aria-label="`${row.case_code ?? row.id}，${row.case_name ?? ''}，${statusLabel(row.status)}，${row.total_score ?? '—'} 分`"
                :title="`${row.case_code ?? row.id} · ${row.case_name ?? ''} · ${statusLabel(row.status)} · ${row.total_score ?? '—'} 分`"
                @click="emit('select', row.id)"
              >
                <span
                  class="grid h-7 w-7 flex-none place-items-center rounded-lg text-[10px] font-semibold tabular-nums"
                  :class="isCurrent(row) ? 'bg-white text-brand-deep' : 'bg-slate-100 text-slate-500'"
                >
                  {{ String(index + 1).padStart(2, '0') }}
                </span>

                <span class="min-w-0 flex-1">
                  <span class="flex min-w-0 flex-wrap items-center gap-1.5">
                    <span class="font-mono text-[10px] font-medium text-slate-500">{{ row.case_code ?? `#${row.id}` }}</span>
                    <StatusPill :status="row.status" size="sm" />
                    <span
                      v-if="isTriage && row.triage_stage"
                      class="rounded-md border border-slate-200 bg-slate-50 px-1.5 py-0.5 text-[8.5px] font-medium text-slate-600"
                    >
                      {{ TRIAGE_STAGE_LABELS[row.triage_stage] ?? row.triage_stage }}
                    </span>
                    <span
                      v-if="isTriage && row.triage_priority"
                      class="rounded-md border border-amber-200 bg-amber-50 px-1.5 py-0.5 text-[8.5px] font-semibold text-amber-700"
                    >
                      {{ row.triage_priority }}
                    </span>
                    <span v-if="row.attempt_no > 1" class="rounded-md bg-amber-50 px-1.5 py-0.5 text-[9px] font-medium text-amber-700">
                      第 {{ row.attempt_no }} 次
                    </span>
                    <span
                      v-if="row.marked_at || row.manual_issue_type || row.manual_root_cause"
                      class="rounded-md bg-brand-soft px-1.5 py-0.5 text-[8.5px] font-medium text-brand-deep"
                      title="已人工标记"
                    >
                      已标记
                    </span>
                    <span v-if="isCurrent(row)" class="rounded-md bg-brand px-1.5 py-0.5 text-[8px] font-semibold text-white">当前</span>
                  </span>
                  <span class="mt-1 block truncate text-xs font-medium text-slate-800">{{ row.case_name ?? '—' }}</span>
                  <span class="mt-0.5 block truncate text-[10px] text-slate-400">
                    <template v-if="isTriage && row.triage_assignee">处理人 {{ row.triage_assignee }}</template>
                    <template v-else>{{ row.owner ?? '未指定负责人' }}</template>
                    <template v-if="row.case_id"> · 用例 #{{ row.case_id }}</template>
                  </span>
                </span>

                <span class="flex-none text-right">
                  <span class="block text-base font-semibold tabular-nums" :class="scoreTone(row)">{{ row.total_score ?? '—' }}</span>
                  <span class="text-[9px] text-slate-400">得分</span>
                </span>
              </button>
            </div>

            <div v-if="!visibleRows.length" class="flex flex-col items-center justify-center px-6 py-14 text-center">
              <span class="grid h-11 w-11 place-items-center rounded-2xl bg-slate-100 text-slate-400">
                <svg class="h-5 w-5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">
                  <path d="M4 7h16M4 12h10M4 17h13" />
                </svg>
              </span>
              <p class="mt-3 text-xs font-medium text-slate-700">没有匹配的执行记录</p>
              <p class="mt-1 text-[10.5px] leading-4 text-slate-500">
                {{ search ? '清空搜索或切回「全部」再试。' : '当前范围下暂无可加载的执行记录。' }}
              </p>
            </div>

            <div v-if="!allLoaded && !normalizedKeyword" class="px-1 pb-1 pt-3">
              <button
                type="button"
                class="btn-ghost btn-xs w-full"
                :disabled="loadingMore"
                @click="emit('load-more')"
              >
                <span v-if="loadingMore" class="h-3 w-3 animate-spin rounded-full border-2 border-brand-edge border-t-brand" />
                {{ loadingMore ? '加载中…' : `加载更多（已加载 ${loadedPages} / ${pageCount} 页）` }}
              </button>
            </div>
          </div>

          <footer class="flex flex-none items-center justify-between gap-3 border-t border-line bg-white px-4 py-2.5">
            <p class="flex items-center gap-1.5 text-[10px] text-slate-400">
              <svg class="h-3 w-3 flex-none" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round">
                <circle cx="12" cy="12" r="8.5" />
                <path d="M12 11v5M12 7.8v.4" />
              </svg>
              {{ isTriage ? '跳转后返回任务视图并保留筛选' : '搜索只过滤当前列表，不改写上一条 / 下一条' }}
            </p>
            <span class="flex-none text-[10px] tabular-nums text-slate-400">
              已加载 {{ loadedPages }} / {{ pageCount }} 页
            </span>
          </footer>
        </aside>
      </div>
    </Transition>
  </Teleport>
</template>

<style scoped>
.exec-queue-eyebrow {
  display: flex;
  align-items: center;
  gap: 6px;
  margin: 0;
  font-size: 9px;
  font-weight: 700;
  letter-spacing: 0.16em;
  text-transform: uppercase;
  color: var(--color-brand);
}

.exec-queue-eyebrow::before {
  content: '';
  width: 4px;
  height: 4px;
  border-radius: 999px;
  background: var(--color-brand);
}

.exec-queue-overlay,
.exec-queue-panel {
  transition:
    opacity 0.18s ease,
    transform 0.22s cubic-bezier(0.22, 1, 0.36, 1);
}

.exec-queue-enter-from .exec-queue-overlay,
.exec-queue-leave-to .exec-queue-overlay {
  opacity: 0;
}

.exec-queue-enter-from .exec-queue-panel,
.exec-queue-leave-to .exec-queue-panel {
  transform: translateX(28px);
}

.exec-queue-enter-active,
.exec-queue-leave-active {
  transition: opacity 0.18s ease;
}

@media (prefers-reduced-motion: reduce) {
  .exec-queue-overlay,
  .exec-queue-panel,
  .exec-queue-enter-active,
  .exec-queue-leave-active {
    transition: none !important;
  }
}
</style>
