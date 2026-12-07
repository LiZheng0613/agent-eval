<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { api } from '../../api'
import EmptyState from '../../components/EmptyState.vue'
import PaginationBar from '../../components/PaginationBar.vue'
import SelectButton from '../../components/SelectButton.vue'
import type { ApprovalItem } from '../../types'
import {
  APPROVAL_BOXES,
  APPROVAL_KIND_OPTIONS,
  APPROVAL_STATUS_OPTIONS,
  approvalKindLabel,
  approvalScopeLabel,
} from '../../utils/approval'
import type { ApprovalBox } from '../../utils/approval'
import { errorMessage } from '../../utils/errors'
import { formatDateTime } from '../../utils/format'
import { readPageSize, savePageSize } from '../../utils/pagination'
import { isAbortError, useLatestRequest } from '../../composables/useLatestRequest'
import { useToastStore } from '../../stores/toast'
import ApprovalStatusPill from './ApprovalStatusPill.vue'

const props = withDefaults(
  defineProps<{
    category?: 'ASSET' | 'CASE' | 'ACCESS'
    projectId?: number | null
    box?: ApprovalBox
    initialBox?: ApprovalBox
  }>(),
  { category: undefined, projectId: null, box: undefined, initialBox: 'incoming' },
)
const emit = defineEmits<{
  open: [id: number]
}>()
const toast = useToastStore()

const PAGE_SIZE_OPTIONS = [20, 50, 100]

const status = ref('')
const kind = ref('')
const keyword = ref('')
const page = ref(1)
const pageSize = ref(readPageSize('approvals.pageSize', 20, PAGE_SIZE_OPTIONS))
const total = ref(0)
const rows = ref<ApprovalItem[]>([])
const loading = ref(false)
const latest = useLatestRequest()
let keywordTimer: number | null = null

const box = computed<ApprovalBox>(() => props.box ?? props.initialBox ?? 'incoming')
const boxMeta = computed(() => APPROVAL_BOXES[box.value])
const hasFilter = computed(
  () => Boolean(keyword.value.trim() || status.value || kind.value),
)

async function load(): Promise<void> {
  const run = latest.begin()
  loading.value = true
  try {
    const data = await api.approvals.list(
      {
        box: box.value,
        category: props.category ?? null,
        kind: kind.value || null,
        status: status.value || null,
        project_id: props.projectId ?? null,
        keyword: keyword.value.trim() || null,
        page: page.value,
        page_size: pageSize.value,
      },
      run.signal,
    )
    if (!run.isLatest()) return
    rows.value = data.items
    total.value = data.total
    if (page.value > 1 && data.items.length === 0 && data.total > 0) {
      page.value = Math.max(1, Math.ceil(data.total / pageSize.value))
      return await load()
    }
  } catch (exc) {
    if (run.isLatest() && !isAbortError(exc)) {
      rows.value = []
      total.value = 0
      toast.error(errorMessage(exc, '加载审批单失败'))
    }
  } finally {
    if (run.isLatest()) loading.value = false
  }
}

function clearKeywordTimer(): void {
  if (keywordTimer !== null) {
    window.clearTimeout(keywordTimer)
    keywordTimer = null
  }
}

function applyFilters(): void {
  clearKeywordTimer()
  page.value = 1
  void load()
}

/** 搜索输入即搜：350ms 防抖，避免每个字符都打一次列表接口。 */
function onKeywordInput(): void {
  clearKeywordTimer()
  keywordTimer = window.setTimeout(() => {
    clearKeywordTimer()
    page.value = 1
    void load()
  }, 350)
}

function resetFilters(): void {
  clearKeywordTimer()
  status.value = ''
  kind.value = ''
  keyword.value = ''
  page.value = 1
  void load()
}

function goPage(next: number): void {
  if (next < 1 || next === page.value) return
  page.value = next
  void load()
}

function changePageSize(size: number): void {
  pageSize.value = size
  savePageSize('approvals.pageSize', size)
  page.value = 1
  void load()
}

watch([status, kind], () => {
  page.value = 1
  void load()
})

// 「待我审批」箱后端只返回 PENDING，保留状态筛选会产生必然为空的假选项。
watch(
  () => props.box ?? props.initialBox,
  (next) => {
    if (next === 'incoming' && status.value) status.value = ''
  },
)

watch(
  () => [props.box, props.initialBox, props.category, props.projectId],
  () => {
    page.value = 1
    void load()
  },
)

onMounted(() => void load())
onBeforeUnmount(clearKeywordTimer)

defineExpose({ reload: load })
</script>

<template>
  <div class="space-y-3">
    <!-- 筛选条：沿用任务列表的卡片 + 标签 + 输入控件组合 -->
    <div class="card flex flex-wrap items-end gap-3 px-4 py-3">
      <div class="min-w-[240px] flex-1">
        <label class="label" for="approval-keyword">搜索</label>
        <div class="relative">
          <svg
            class="pointer-events-none absolute left-3 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-slate-400"
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            stroke-width="1.8"
            aria-hidden="true"
          >
            <circle cx="11" cy="11" r="7" />
            <path stroke-linecap="round" d="m20 20-3.5-3.5" />
          </svg>
          <input
            id="approval-keyword"
            v-model="keyword"
            class="input !pl-9"
            type="search"
            placeholder="搜索标题 / 编码 / 申请人"
            @input="onKeywordInput"
            @keyup.enter="applyFilters"
          />
        </div>
      </div>
      <div v-if="box !== 'incoming'" class="w-36">
        <label class="label" for="approval-status">审批状态</label>
        <select id="approval-status" v-model="status" class="input">
          <SelectButton />
          <option value="">全部状态</option>
          <option v-for="item in APPROVAL_STATUS_OPTIONS" :key="item.value" :value="item.value">
            {{ item.label }}
          </option>
        </select>
      </div>
      <div v-else class="w-36">
        <span class="label">审批状态</span>
        <div
          class="flex h-[38px] cursor-default items-center gap-1.5 rounded-xl border border-line bg-slate-50 px-3 text-sm text-slate-600"
          title="「待我审批」箱固定只展示尚未处理的待审批单据"
        >
          <span class="h-1.5 w-1.5 rounded-full bg-amber-500" aria-hidden="true" />
          待审批
        </div>
      </div>
      <div class="w-40">
        <label class="label" for="approval-kind">审批类型</label>
        <select id="approval-kind" v-model="kind" class="input">
          <SelectButton />
          <option value="">全部类型</option>
          <option v-for="item in APPROVAL_KIND_OPTIONS" :key="item.value" :value="item.value">
            {{ item.label }}
          </option>
        </select>
      </div>
      <button class="btn-ghost" :disabled="!hasFilter" @click="resetFilters">重置</button>
    </div>

    <section class="card overflow-hidden">
      <header class="flex flex-wrap items-center justify-between gap-2 border-b border-line px-4 py-3">
        <div class="flex min-w-0 flex-wrap items-center gap-2">
          <h2 class="panel-title">{{ boxMeta.title }}</h2>
          <span class="tag tabular-nums">共 {{ total }} 条</span>
          <span class="text-[11px] text-slate-500">{{ boxMeta.hint }}</span>
        </div>
        <span v-if="loading && rows.length" class="inline-flex items-center gap-1.5 text-[11px] text-slate-400">
          <span
            class="h-3 w-3 animate-spin rounded-full border-2 border-brand-edge border-t-brand"
            aria-hidden="true"
          />
          正在刷新
        </span>
      </header>

      <div class="overflow-x-auto">
        <table class="table-shell min-w-[760px]">
          <thead>
            <tr>
              <th class="th">审批单</th>
              <th class="th">申请人</th>
              <th class="th">状态</th>
              <th class="th">提交时间</th>
              <th class="th text-right">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr
              v-for="row in rows"
              :key="row.id"
              class="cursor-pointer"
              @click="emit('open', row.id)"
            >
              <td class="td">
                <div class="flex flex-wrap items-center gap-1.5">
                  <span class="tag">{{ approvalKindLabel(row.kind) }}</span>
                  <span class="text-[10px] text-slate-500">
                    {{ approvalScopeLabel(row.target_scope) }}
                  </span>
                </div>
                <p class="mt-1 max-w-[340px] truncate text-sm font-medium text-slate-800">
                  {{ row.title }}
                </p>
                <p class="mt-0.5 max-w-[340px] truncate font-mono text-[10.5px] text-slate-500">
                  {{ row.resource_code || '—' }}
                </p>
              </td>
              <td class="td">
                <p class="text-xs text-slate-700">{{ row.requested_by_name || '—' }}</p>
                <p v-if="row.reviewer_name" class="mt-0.5 text-[10px] text-slate-500">
                  审批人 {{ row.reviewer_name }}
                </p>
              </td>
              <td class="td">
                <ApprovalStatusPill :status="row.status" size="sm" />
                <p
                  v-if="row.last_error"
                  class="mt-1 max-w-[180px] truncate text-[10px] text-rose-600"
                  :title="row.last_error"
                >
                  {{ row.last_error }}
                </p>
              </td>
              <td class="td whitespace-nowrap text-[11px] tabular-nums text-slate-500">
                {{ formatDateTime(row.created_at) }}
                <p v-if="row.expires_at" class="mt-0.5 text-[10px]">
                  过期 {{ formatDateTime(row.expires_at) }}
                </p>
              </td>
              <td class="td whitespace-nowrap text-right" @click.stop>
                <button class="btn-ghost btn-xs" @click="emit('open', row.id)">
                  查看详情
                </button>
              </td>
            </tr>
          </tbody>
        </table>
      </div>

      <EmptyState
        v-if="!rows.length && !loading"
        compact
        :title="hasFilter ? '没有匹配的审批单' : boxMeta.emptyTitle"
        :description="
          hasFilter
            ? '试试更换关键词、状态或类型；也可以重置筛选查看全部单据。'
            : boxMeta.emptyDescription
        "
      />
      <div
        v-if="loading && !rows.length"
        class="px-4 py-10 text-center text-xs text-slate-500"
      >
        正在加载审批单…
      </div>

      <PaginationBar
        :total="total"
        :page="page"
        :page-size="pageSize"
        :page-size-options="PAGE_SIZE_OPTIONS"
        :loading="loading"
        unit="条审批"
        @update:page="goPage"
        @update:page-size="changePageSize"
      />
    </section>
  </div>
</template>
