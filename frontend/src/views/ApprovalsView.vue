<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import PageHeader from '../components/PageHeader.vue'
import { api } from '../api'
import type { ApprovalCategory, ApprovalSummary } from '../types'
import { APPROVAL_CATEGORIES, approvalCategoryLabel } from '../utils/approval'
import type { ApprovalBox } from '../utils/approval'
import ApprovalBoard from './components/ApprovalBoard.vue'
import ApprovalDetailDrawer from './components/ApprovalDetailDrawer.vue'

const route = useRoute()
const router = useRouter()

type ApprovalCategoryFilter = ApprovalCategory | 'ALL'
const VALID_CATEGORIES = new Set<ApprovalCategoryFilter>(['ALL', 'ASSET', 'CASE', 'ACCESS'])
const VALID_BOXES = new Set<ApprovalBox>(['incoming', 'outgoing', 'history'])

function parseCategory(raw: unknown): ApprovalCategoryFilter {
  const val = String(Array.isArray(raw) ? raw[0] : raw ?? '').toUpperCase() as ApprovalCategoryFilter
  return VALID_CATEGORIES.has(val) ? val : 'ALL'
}

function parseBox(raw: unknown): ApprovalBox {
  const val = String(Array.isArray(raw) ? raw[0] : raw ?? '').toLowerCase() as ApprovalBox
  return VALID_BOXES.has(val) ? val : 'incoming'
}

const category = ref<ApprovalCategoryFilter>(parseCategory(route.query.category))
const box = ref<ApprovalBox>(parseBox(route.query.box))
const board = ref<InstanceType<typeof ApprovalBoard> | null>(null)
const activeId = ref<number | null>(null)
const drawerOpen = ref(false)

const summary = ref<ApprovalSummary | null>(null)
const summaryLoading = ref(false)
const refreshing = ref(false)

const categoryCounts = computed<Record<string, number>>(() => {
  const byCategory = summary.value?.by_category ?? {}
  const counts: Record<string, number> = { ALL: summary.value?.incoming_total ?? 0 }
  for (const item of APPROVAL_CATEGORIES) {
    if (item.value !== 'ALL') counts[item.value] = byCategory[item.value] ?? 0
  }
  return counts
})
const showCategoryCounts = computed(() => box.value === 'incoming' && Boolean(summary.value))
const activeCategoryHint = computed(
  () =>
    APPROVAL_CATEGORIES.find((item) => item.value === category.value)?.description ??
    '全部审批类型',
)
const hasSummary = computed(() => Boolean(summary.value))

function selectCategory(next: ApprovalCategoryFilter): void {
  if (next === category.value) return
  category.value = next
  const query = { ...route.query }
  if (next === 'ALL') delete query.category
  else query.category = next
  void router.replace({ query })
}

function goBox(next: ApprovalBox): void {
  if (next === box.value) return
  box.value = next
  const query = { ...route.query }
  if (next === 'incoming') delete query.box
  else query.box = next
  void router.replace({ query })
}

watch(
  () => route.query.category,
  (val) => {
    const parsed = parseCategory(val)
    if (parsed !== category.value) category.value = parsed
  },
)

watch(
  () => route.query.box,
  (val) => {
    const parsed = parseBox(val)
    if (parsed !== box.value) box.value = parsed
  },
)

function parseId(): number | null {
  const raw = route.query.id
  const value = Array.isArray(raw) ? raw[0] : raw
  const id = Number(value)
  return Number.isFinite(id) && id > 0 ? id : null
}

function openDetail(id: number): void {
  activeId.value = id
  drawerOpen.value = true
  void router.replace({ query: { ...route.query, id: String(id) } })
}

function closeDetail(): void {
  drawerOpen.value = false
  const query = { ...route.query }
  delete query.id
  void router.replace({ query })
}

watch(
  () => route.query.id,
  () => {
    const id = parseId()
    if (id) {
      if (id !== activeId.value || !drawerOpen.value) {
        activeId.value = id
        drawerOpen.value = true
      }
    } else if (drawerOpen.value) {
      // 浏览器后退移除 id 时同步收起抽屉，避免 URL 与界面状态不一致。
      drawerOpen.value = false
    }
  },
  { immediate: true },
)

async function loadSummary(): Promise<void> {
  summaryLoading.value = true
  try {
    summary.value = await api.approvals.summary()
  } catch {
    // 概览属于辅助信息，失败时静默保留上一次结果，不阻塞列表。
  } finally {
    summaryLoading.value = false
  }
}

function changed(): void {
  board.value?.reload()
  void loadSummary()
}

async function refreshAll(): Promise<void> {
  if (refreshing.value) return
  refreshing.value = true
  try {
    await Promise.all([board.value?.reload(), loadSummary()])
  } finally {
    refreshing.value = false
  }
}

onMounted(loadSummary)
</script>

<template>
  <div class="space-y-4">
    <PageHeader
      eyebrow="Governance · 统一审批"
      title="审批中心"
      description="全平台唯一审批入口：资产发布、用例流转、成员与账号治理在此统一受理、执行与留痕。"
    >
      <template #actions>
        <button class="btn-ghost" :disabled="refreshing" @click="refreshAll">
          {{ refreshing ? '刷新中…' : '刷新' }}
        </button>
      </template>
    </PageHeader>

    <!-- 审批箱：先选“看哪一箱”，再看箱内分类 -->
    <section
      class="grid gap-3 sm:grid-cols-3"
      aria-label="审批箱"
      :aria-busy="summaryLoading || undefined"
    >
      <button
        type="button"
        class="card min-h-[82px] px-4 py-3 text-left transition duration-200 hover:shadow-tile-lift"
        :class="box === 'incoming' ? 'border-brand bg-brand-soft/40 ring-1 ring-brand/15' : ''"
        :aria-pressed="box === 'incoming'"
        @click="goBox('incoming')"
      >
        <div class="flex items-start justify-between gap-2">
          <span class="eyebrow">待我审批</span>
          <span
            class="text-[24px] font-semibold leading-none tracking-[-0.02em] tabular-nums"
            :class="box === 'incoming' ? 'text-brand' : hasSummary ? 'text-ink' : 'text-slate-400'"
          >
            {{ summary ? summary.incoming_total : '—' }}
          </span>
        </div>
        <p class="mt-2 text-[11px] leading-relaxed text-slate-500">
          需要我处理、且尚未结束的审批单
        </p>
      </button>

      <button
        type="button"
        class="card min-h-[82px] px-4 py-3 text-left transition duration-200 hover:shadow-tile-lift"
        :class="box === 'outgoing' ? 'border-brand bg-brand-soft/40 ring-1 ring-brand/15' : ''"
        :aria-pressed="box === 'outgoing'"
        @click="goBox('outgoing')"
      >
        <div class="flex items-start justify-between gap-2">
          <span class="eyebrow">我发起的</span>
          <span
            class="text-[24px] font-semibold leading-none tracking-[-0.02em] tabular-nums"
            :class="box === 'outgoing' ? 'text-brand' : hasSummary ? 'text-ink' : 'text-slate-400'"
          >
            {{ summary ? summary.outgoing_pending : '—' }}
          </span>
        </div>
        <p class="mt-2 text-[11px] leading-relaxed text-slate-500">
          我提交的申请，含在途与已结束单据
        </p>
      </button>

      <button
        type="button"
        class="card min-h-[82px] px-4 py-3 text-left transition duration-200 hover:shadow-tile-lift"
        :class="box === 'history' ? 'border-brand bg-brand-soft/40 ring-1 ring-brand/15' : ''"
        :aria-pressed="box === 'history'"
        @click="goBox('history')"
      >
        <div class="flex items-start justify-between gap-2">
          <span class="eyebrow">历史记录</span>
          <span
            class="flex h-6 w-6 items-center justify-center rounded-full border"
            :class="box === 'history' ? 'border-brand/30 bg-white text-brand' : 'border-line bg-white text-slate-400'"
            aria-hidden="true"
          >
            <svg class="h-3.5 w-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
              <path stroke-linecap="round" stroke-linejoin="round" d="m9 6 6 6-6 6" />
            </svg>
          </span>
        </div>
        <p class="mt-2 text-[11px] leading-relaxed text-slate-500">
          已通过、已拒绝、已撤回与已过期的归档留痕
        </p>
      </button>
    </section>

    <!-- 分类筛选：与大盘的页签保持同一套 tab 视觉 -->
    <div class="flex flex-wrap items-center gap-1 rounded-tile border border-line bg-slate-100/70 p-1">
      <button
        v-for="item in APPROVAL_CATEGORIES"
        :key="item.value"
        type="button"
        class="tab-btn inline-flex items-center gap-1.5"
        :class="category === item.value ? 'tab-btn-active' : ''"
        :aria-pressed="category === item.value"
        :title="item.description"
        @click="selectCategory(item.value)"
      >
        {{ item.label }}
        <span
          v-if="showCategoryCounts"
          class="rounded-full px-1.5 py-px text-[10px] font-semibold tabular-nums"
          :class="category === item.value ? 'bg-white/80 text-brand' : 'bg-white text-slate-500'"
        >
          {{ categoryCounts[item.value] ?? 0 }}
        </span>
      </button>
      <span class="ml-auto hidden px-2 text-[11px] text-slate-500 sm:inline">
        {{ approvalCategoryLabel(category) }} · {{ activeCategoryHint }}
      </span>
    </div>

    <ApprovalBoard
      ref="board"
      :category="category === 'ALL' ? undefined : category"
      :box="box"
      @open="openDetail"
    />

    <ApprovalDetailDrawer
      :approval-id="activeId"
      :open="drawerOpen"
      @close="closeDetail"
      @changed="changed"
    />
  </div>
</template>
