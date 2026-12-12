<script setup lang="ts">
import type { CaseColumnDescriptor, TestCase } from '../../types'
import { formatCustomFieldValue } from '../../utils/caseWorkbench'

const props = defineProps<{
  cases: TestCase[]
  columns: CaseColumnDescriptor[]
}>()

const emit = defineEmits<{
  (event: 'open', item: TestCase): void
}>()

function execMeta(item: TestCase): { label: string; className: string } {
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

function passRate(item: TestCase): string {
  const value = item.exec_stat?.pass_rate_20
  return value === null || value === undefined ? '—' : `${Math.round(value * 100)}%`
}

function customText(item: TestCase, key: string): string {
  const value = item.custom_fields?.[key.slice(7)]
  const column = props.columns.find((entry) => entry.key === key)
  return formatCustomFieldValue(value, column?.options, { separator: ', ' })
}

/** 只展示当前视图启用列中的前 4 个摘要字段，避免卡片堆叠长段落。 */
function summaryFields(item: TestCase): Array<{ label: string; value: string }> {
  const rows: Array<{ label: string; value: string }> = []
  for (const column of props.columns) {
    if (rows.length >= 4) break
    if (['code', 'name', 'exec_status', 'tags'].includes(column.key)) continue
    let value = '—'
    if (column.key.startsWith('custom:')) value = customText(item, column.key)
    else if (column.key === 'pass_rate') value = passRate(item)
    else if (column.key === 'fail_streak') value = String(item.exec_stat?.fail_streak ?? 0)
    else if (column.key === 'case_tier') value = tierLabel(item.case_tier)
    else if (column.key === 'priority') value = item.priority
    else if (column.key === 'owner') value = item.owner || '—'
    else if (column.key === 'case_type') value = item.case_type
    else if (column.key === 'status') value = item.status
    else if (column.key === 'last_finished_at') {
      value = item.exec_stat?.last_finished_at
        ? new Date(item.exec_stat.last_finished_at).toLocaleDateString()
        : '—'
    }
    rows.push({ label: column.label, value })
  }
  return rows
}
</script>

<template>
  <div class="case-card-wall">
    <button
      v-for="item in cases"
      :key="item.id"
      type="button"
      class="case-card"
      @click="emit('open', item)"
    >
      <div class="case-card__head">
        <span class="case-code-mono">{{ item.code }}</span>
        <span class="case-exec-pill" :class="execMeta(item).className">
          {{ execMeta(item).label }}
        </span>
      </div>
      <div class="case-card__title">{{ item.name }}</div>
      <div class="case-card__fields">
        <div v-for="field in summaryFields(item)" :key="field.label" class="case-card__field">
          <span>{{ field.label }}</span>
          <strong :title="field.value">{{ field.value }}</strong>
        </div>
      </div>
      <div v-if="item.tags?.length" class="case-card__tags">
        <span v-for="tag in item.tags.slice(0, 3)" :key="tag" class="case-tag-chip">#{{ tag }}</span>
      </div>
      <div v-if="item.exec_stat?.trend?.length" class="case-trend-dots case-trend-dots--lg">
        <i
          v-for="(point, index) in item.exec_stat.trend"
          :key="index"
          :class="point === 'P' ? 'is-pass' : 'is-fail'"
        />
      </div>
    </button>
    <div v-if="!cases.length" class="case-workbench-empty">没有符合当前条件的用例</div>
  </div>
</template>
