<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import type { CaseColumnDescriptor, CaseDensity, TestCase } from '../../types'
import { formatCustomFieldValue } from '../../utils/caseWorkbench'

const props = withDefaults(
  defineProps<{
    cases: TestCase[]
    columns: CaseColumnDescriptor[]
    density: CaseDensity
    groupBy: string
    selectedIds: number[]
    allFilteredSelected?: boolean
    selectingAll?: boolean
    loading?: boolean
    skeletonRows?: number
    showActions?: boolean
  }>(),
  {
    allFilteredSelected: false,
    selectingAll: false,
    loading: false,
    skeletonRows: 8,
    showActions: true,
  },
)

const emit = defineEmits<{
  (event: 'open', item: TestCase): void
  (event: 'select-change', ids: number[]): void
  (event: 'select-all', checked: boolean): void
  (event: 'filter-tag', tag: string): void
}>()

defineSlots<{
  'row-actions'?: (scope: { item: TestCase }) => unknown
}>()

const CHECK_COLUMN_WIDTH = 36
const ACTIONS_COLUMN_WIDTH = 144
const CODE_COLUMN_MIN_WIDTH = 180
const CODE_CHAR_WIDTH = 7.5
const CODE_COLUMN_PADDING = 56

const wrapRef = ref<HTMLElement | null>(null)
const containerWidth = ref(0)
let resizeObserver: ResizeObserver | null = null

function measureContainer(): void {
  const el = wrapRef.value
  if (!el) return
  const width = el.clientWidth || el.getBoundingClientRect().width
  if (width > 0) containerWidth.value = width
}

onMounted(() => {
  measureContainer()
  if (typeof ResizeObserver !== 'undefined' && wrapRef.value) {
    resizeObserver = new ResizeObserver((entries) => {
      const width = entries[0]?.contentRect.width ?? wrapRef.value?.clientWidth ?? 0
      if (width > 0) containerWidth.value = width
    })
    resizeObserver.observe(wrapRef.value)
  }
})

onBeforeUnmount(() => {
  resizeObserver?.disconnect()
  resizeObserver = null
})

const orderedColumns = computed(() => [
  ...props.columns.filter((column) => column.pinned),
  ...props.columns.filter((column) => !column.pinned),
])

const widestCodeLength = computed(() =>
  props.cases.reduce((max, item) => Math.max(max, (item.code || '').length), 0),
)

function columnWeight(column: CaseColumnDescriptor): number {
  if (column.key === 'code') {
    const contentWidth = Math.ceil(widestCodeLength.value * CODE_CHAR_WIDTH) + CODE_COLUMN_PADDING
    return Math.max(column.width || CODE_COLUMN_MIN_WIDTH, contentWidth)
  }
  return Math.max(40, column.width || 120)
}

const baseTableWidth = computed(() => {
  const columnsWeight = orderedColumns.value.reduce((sum, column) => sum + columnWeight(column), 0)
  return CHECK_COLUMN_WIDTH + columnsWeight + (props.showActions ? ACTIONS_COLUMN_WIDTH : 0)
})

/**
 * 列宽按权重比例分配：
 * - 容器比基准宽度更宽时，整体等比放大铺满容器；
 * - 列多或容器较窄时，保持基准列宽并交给表格容器横向滚动，避免把固定列和操作列压扁。
 */
const layoutScale = computed(() =>
  containerWidth.value > 0 ? Math.max(1, containerWidth.value / baseTableWidth.value) : 1,
)

function actualWidth(weight: number): number {
  return weight * layoutScale.value
}

function widthStyle(weight: number): Record<string, string> {
  return { width: `${actualWidth(weight).toFixed(2)}px` }
}

const tableWidth = computed(() => baseTableWidth.value * layoutScale.value)
const tableStyle = computed(() => ({ width: `${tableWidth.value.toFixed(2)}px` }))

function columnWidthStyle(column: CaseColumnDescriptor): Record<string, string> {
  return widthStyle(columnWeight(column))
}

const checkColumnStyle = computed(() => widthStyle(CHECK_COLUMN_WIDTH))
const actionsColumnStyle = computed(() => widthStyle(ACTIONS_COLUMN_WIDTH))

function pinStyle(column: CaseColumnDescriptor, index: number): Record<string, string> | undefined {
  if (!column.pinned) return undefined
  let width = CHECK_COLUMN_WIDTH
  for (let cursor = 0; cursor < index; cursor += 1) {
    const previous = orderedColumns.value[cursor]
    if (previous?.pinned) width += columnWeight(previous)
  }
  return { left: `${actualWidth(width).toFixed(2)}px` }
}

const groups = computed(() => {
  if (!props.groupBy) return [{ key: '', label: '', rows: props.cases }]
  const buckets = new Map<string, TestCase[]>()
  for (const item of props.cases) {
    const key = groupKey(item)
    const bucket = buckets.get(key) ?? []
    bucket.push(item)
    buckets.set(key, bucket)
  }
  return [...buckets.entries()].map(([key, rows]) => ({
    key,
    label: groupLabel(key),
    rows,
  }))
})

function groupKey(item: TestCase): string {
  if (props.groupBy === 'exec_status') return execStatus(item).label
  if (props.groupBy === 'case_tier') return tierLabel(item.case_tier)
  if (props.groupBy.startsWith('custom:')) {
    const value = item.custom_fields?.[props.groupBy.slice(7)]
    return Array.isArray(value) ? value.join(', ') : String(value ?? '未设置')
  }
  const value = (item as unknown as Record<string, unknown>)[props.groupBy]
  return String(value ?? '未设置')
}

function groupLabel(key: string): string {
  if (!props.groupBy) return ''
  if (!key || key === '未设置') return '未设置'
  if (!props.groupBy.startsWith('custom:')) return key
  // 自定义单选/多选字段按字段定义的 options 展示 label；分组键本身保持原始值。
  const column = props.columns.find((item) => item.key === props.groupBy)
  return formatCustomFieldValue(key.split(', '), column?.options, { separator: ', ' })
}

function execStatus(item: TestCase): { label: string; className: string } {
  const stat = item.exec_stat
  if (!stat || !stat.last_execution_id) return { label: '未执行', className: 'is-never' }
  if (stat.flaky_score !== null && stat.flaky_score !== undefined && stat.flaky_score >= 0.3) {
    return { label: '波动', className: 'is-flaky' }
  }
  if (stat.last_pass_flag === true) return { label: '通过', className: 'is-pass' }
  if (stat.last_pass_flag === false) return { label: '失败', className: 'is-fail' }
  return { label: stat.last_status || '未判定', className: 'is-never' }
}

function tierLabel(tier?: string | null): string {
  if (tier === 'QA_GOLDEN') return '黄金集'
  if (tier === 'QA_BASELINE') return '基准集'
  return '开发稿'
}

function trend(item: TestCase): string[] {
  return item.exec_stat?.trend ?? []
}

function passRate(item: TestCase): string {
  const value = item.exec_stat?.pass_rate_20
  return value === null || value === undefined ? '—' : `${Math.round(value * 100)}%`
}

function dateText(value?: string | null): string {
  if (!value) return '—'
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? '—' : date.toLocaleString()
}

function cellText(item: TestCase, key: string): string {
  if (key.startsWith('custom:')) {
    const value = item.custom_fields?.[key.slice(7)]
    const column = props.columns.find((entry) => entry.key === key)
    return formatCustomFieldValue(value, column?.options, { separator: ', ' })
  }
  switch (key) {
    case 'code':
      return item.code
    case 'name':
      return item.name
    case 'case_tier':
      return tierLabel(item.case_tier)
    case 'status':
      return item.status === 'ACTIVE' ? '启用' : item.status === 'DRAFT' ? '草稿' : item.status
    case 'priority':
      return item.priority
    case 'case_type':
      return item.case_type
    case 'risk_level':
      return item.risk_level === 'HIGH' ? '高风险' : '低风险'
    case 'pass_rate':
      return passRate(item)
    case 'fail_streak':
      return String(item.exec_stat?.fail_streak ?? 0)
    case 'last_finished_at':
      return dateText(item.exec_stat?.last_finished_at)
    case 'owner':
      return item.owner || '—'
    case 'updated_at':
      return dateText(item.updated_at)
    default:
      return '—'
  }
}

const selectedSet = computed(() => new Set(props.selectedIds))

function isSelected(id: number): boolean {
  return selectedSet.value.has(id)
}

function toggleRow(id: number): void {
  const next = isSelected(id)
    ? props.selectedIds.filter((item) => item !== id)
    : [...props.selectedIds, id]
  emit('select-change', next)
}

function allChecked(rows: TestCase[]): boolean {
  if (props.allFilteredSelected) return true
  return rows.length > 0 && rows.every((row) => isSelected(row.id))
}
</script>

<template>
  <div ref="wrapRef" class="case-table-wrap" :class="`is-${density.toLowerCase()}`">
    <table class="case-data-table" :style="tableStyle">
      <colgroup>
        <col :style="checkColumnStyle" />
        <col v-for="column in orderedColumns" :key="column.key" :style="columnWidthStyle(column)" />
        <col v-if="showActions" :style="actionsColumnStyle" />
      </colgroup>
      <thead>
        <tr>
          <th class="case-col-check is-check-pinned">
            <input
              type="checkbox"
              :checked="allChecked(cases)"
              :disabled="selectingAll || !cases.length"
              :title="allFilteredSelected ? '取消全选' : '全选当前筛选结果'"
              aria-label="全选当前筛选结果"
              @change="emit('select-all', ($event.target as HTMLInputElement).checked)"
            />
          </th>
          <th
            v-for="(column, index) in orderedColumns"
            :key="column.key"
            :class="{ 'is-pinned': column.pinned }"
            :style="pinStyle(column, index)"
          >
            {{ column.label }}
            <span v-if="column.pinned" class="case-pin-mark" aria-hidden="true">
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round">
                <path d="M12 17v5M9 3h6l-1 6 3.5 3.5H6.5L10 9 9 3Z" />
              </svg>
            </span>
          </th>
          <th v-if="showActions" class="case-col-actions">操作</th>
        </tr>
      </thead>
      <tbody v-if="loading && !cases.length">
        <tr v-for="row in skeletonRows" :key="`skeleton-${row}`" class="case-skeleton-row">
          <td class="case-col-check is-check-pinned"><span class="case-skeleton-bar" /></td>
          <td
            v-for="(column, index) in orderedColumns"
            :key="column.key"
            :class="{ 'is-pinned': column.pinned }"
            :style="pinStyle(column, index)"
          >
            <span class="case-skeleton-bar" />
          </td>
          <td v-if="showActions" class="case-col-actions"><span class="case-skeleton-bar" /></td>
        </tr>
      </tbody>
      <template v-else>
        <tbody v-for="group in groups" :key="group.key || 'all'">
          <tr v-if="group.label" class="case-group-row">
            <td :colspan="orderedColumns.length + (showActions ? 2 : 1)">
              {{ group.label }} · {{ group.rows.length }} 条
            </td>
          </tr>
          <tr
            v-for="item in group.rows"
            :key="item.id"
            :class="{ 'is-selected': isSelected(item.id) }"
            @click="emit('open', item)"
          >
            <td class="case-col-check is-check-pinned" @click.stop>
              <input
                type="checkbox"
                :checked="isSelected(item.id)"
                :aria-label="`选择 ${item.code}`"
                @change="toggleRow(item.id)"
              />
            </td>
            <td
              v-for="(column, index) in orderedColumns"
              :key="column.key"
              :class="{ 'is-pinned': column.pinned }"
              :style="pinStyle(column, index)"
            >
              <template v-if="column.key === 'exec_status'">
                <span class="case-exec-pill" :class="execStatus(item).className">
                  {{ execStatus(item).label }}
                </span>
                <span v-if="trend(item).length" class="case-trend-dots">
                  <i
                    v-for="(point, index) in trend(item)"
                    :key="index"
                    :class="point === 'P' ? 'is-pass' : 'is-fail'"
                  />
                </span>
              </template>
              <template v-else-if="column.key === 'code'">
                <span class="case-code-mono" :title="item.code">{{ item.code }}</span>
              </template>
              <template v-else-if="column.key === 'name'">
                <span class="case-name-text" :title="item.name">{{ item.name }}</span>
              </template>
              <template v-else-if="column.key === 'tags'">
                <span v-if="!(item.tags ?? []).length">—</span>
                <span v-else class="case-tag-list">
                  <button
                    v-for="tag in item.tags ?? []"
                    :key="tag"
                    type="button"
                    class="case-tag-chip"
                    :title="`按标签「${tag}」筛选`"
                    @click.stop="emit('filter-tag', tag)"
                  >
                    #{{ tag }}
                  </button>
                </span>
              </template>
              <template v-else-if="column.key === 'case_tier'">
                <span class="case-pill" :class="item.case_tier === 'QA_GOLDEN' ? 'is-golden' : item.case_tier === 'QA_BASELINE' ? 'is-baseline' : 'is-neutral'">
                  {{ tierLabel(item.case_tier) }}
                </span>
              </template>
              <template v-else>{{ cellText(item, column.key) }}</template>
            </td>
            <td v-if="showActions" class="case-col-actions" @click.stop>
              <slot name="row-actions" :item="item" />
            </td>
          </tr>
        </tbody>
      </template>
    </table>
    <div v-if="!loading && !cases.length" class="case-workbench-empty">
      没有符合当前分类、标签或视图条件的用例
    </div>
  </div>
</template>
