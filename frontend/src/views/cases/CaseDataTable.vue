<script setup lang="ts">
import { computed } from 'vue'
import type { CaseColumnConfig, CaseDensity, TestCase } from '../../types'

const props = defineProps<{
  cases: TestCase[]
  columns: CaseColumnConfig[]
  density: CaseDensity
  groupBy: string
  selectedIds: number[]
}>()

const emit = defineEmits<{
  (event: 'inspect', item: TestCase): void
  (event: 'open', item: TestCase): void
  (event: 'select-change', ids: number[]): void
}>()

const visibleColumns = computed(() => {
  const visible = props.columns.filter((column) => column.visible)
  return [...visible.filter((column) => column.pinned), ...visible.filter((column) => !column.pinned)]
})

const groups = computed(() => {
  if (!props.groupBy) return [{ key: '', label: '', rows: props.cases }]
  const buckets = new Map<string, TestCase[]>()
  for (const item of props.cases) {
    const key = groupKey(item)
    const bucket = buckets.get(key) ?? []
    bucket.push(item)
    buckets.set(key, bucket)
  }
  return [...buckets.entries()].map(([key, rows]) => ({ key, label: key || '未分组', rows }))
})

function groupKey(item: TestCase): string {
  if (props.groupBy === 'exec_status') return String(item.exec_stat?.last_status ?? 'NEVER')
  if (props.groupBy === 'category_path') return item.category_path || '未分类'
  return String((item as unknown as Record<string, unknown>)[props.groupBy] ?? '')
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

function passRate(item: TestCase): string {
  const value = item.exec_stat?.pass_rate_20
  return value === null || value === undefined ? '—' : `${Math.round(value * 100)}%`
}

function trend(item: TestCase): string[] {
  return item.exec_stat?.trend ?? []
}

function cellText(item: TestCase, key: string): string {
  if (key.startsWith('custom:')) {
    const value = item.custom_fields?.[key.slice('custom:'.length)]
    if (Array.isArray(value)) return value.join(', ')
    return value === null || value === undefined ? '—' : String(value)
  }
  switch (key) {
    case 'code':
      return item.code
    case 'name':
      return item.name
    case 'category_path':
      return item.category_path || '未分类'
    case 'case_tier':
      return item.case_tier === 'QA_GOLDEN' ? '黄金集' : item.case_tier === 'QA_BASELINE' ? '基准集' : '开发中'
    case 'status':
      return item.status
    case 'priority':
      return item.priority
    case 'pass_rate':
      return passRate(item)
    case 'fail_streak':
      return String(item.exec_stat?.fail_streak ?? 0)
    case 'last_finished_at':
      return item.exec_stat?.last_finished_at ? new Date(item.exec_stat.last_finished_at).toLocaleString() : '—'
    case 'owner':
      return item.owner || '—'
    case 'tags':
      return (item.tags ?? []).join(', ') || '—'
    case 'updated_at':
      return new Date(item.updated_at).toLocaleString()
    default:
      return '—'
  }
}

function isSelected(id: number): boolean {
  return props.selectedIds.includes(id)
}

function toggleRow(id: number): void {
  const next = isSelected(id)
    ? props.selectedIds.filter((item) => item !== id)
    : [...props.selectedIds, id]
  emit('select-change', next)
}

function toggleAll(rows: TestCase[], checked: boolean): void {
  const ids = new Set(props.selectedIds)
  for (const row of rows) {
    if (checked) ids.add(row.id)
    else ids.delete(row.id)
  }
  emit('select-change', [...ids])
}

function allChecked(rows: TestCase[]): boolean {
  return rows.length > 0 && rows.every((row) => isSelected(row.id))
}
</script>

<template>
  <div class="case-table-wrap" :class="`is-${density.toLowerCase()}`">
    <table class="case-data-table">
      <thead>
        <tr>
          <th class="case-col-check">
            <input
              type="checkbox"
              :checked="allChecked(cases)"
              aria-label="全选当前页"
              @change="toggleAll(cases, ($event.target as HTMLInputElement).checked)"
            />
          </th>
          <th v-for="column in visibleColumns" :key="column.key" :class="{ 'is-pinned': column.pinned }">
            {{ column.label }}
          </th>
        </tr>
      </thead>
      <tbody v-for="group in groups" :key="group.key || 'all'">
        <tr v-if="group.label" class="case-group-row">
          <td :colspan="visibleColumns.length + 1">{{ group.label }} · {{ group.rows.length }}</td>
        </tr>
        <tr
          v-for="item in group.rows"
          :key="item.id"
          :class="{ 'is-selected': isSelected(item.id) }"
          @click="emit('inspect', item)"
          @dblclick="emit('open', item)"
        >
          <td class="case-col-check" @click.stop>
            <input
              type="checkbox"
              :checked="isSelected(item.id)"
              :aria-label="`选择 ${item.code}`"
              @change="toggleRow(item.id)"
            />
          </td>
          <td v-for="column in visibleColumns" :key="column.key" :class="{ 'is-pinned': column.pinned }">
            <template v-if="column.key === 'exec_status'">
              <span class="case-exec-pill" :class="execStatus(item).className">{{ execStatus(item).label }}</span>
              <span v-if="trend(item).length" class="case-trend-dots">
                <i v-for="(point, index) in trend(item)" :key="index" :class="point === 'P' ? 'is-pass' : 'is-fail'" />
              </span>
            </template>
            <template v-else-if="column.key === 'name'">
              <button class="case-name-link" @click.stop="emit('open', item)">{{ item.name }}</button>
            </template>
            <template v-else>{{ cellText(item, column.key) }}</template>
          </td>
        </tr>
      </tbody>
    </table>
    <div v-if="!cases.length" class="case-workbench-empty">没有符合条件的用例</div>
  </div>
</template>