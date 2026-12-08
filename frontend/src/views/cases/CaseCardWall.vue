<script setup lang="ts">
import type { TestCase } from '../../types'

defineProps<{
  cases: TestCase[]
}>()

const emit = defineEmits<{
  (event: 'inspect', item: TestCase): void
  (event: 'open', item: TestCase): void
}>()

function statusClass(item: TestCase): string {
  if (!item.exec_stat?.last_execution_id) return 'is-never'
  if (item.exec_stat.flaky_score !== null && item.exec_stat.flaky_score !== undefined && item.exec_stat.flaky_score >= 0.3) {
    return 'is-flaky'
  }
  if (item.exec_stat.last_pass_flag === true) return 'is-pass'
  if (item.exec_stat.last_pass_flag === false) return 'is-fail'
  return 'is-never'
}

function statusLabel(item: TestCase): string {
  if (!item.exec_stat?.last_execution_id) return '未执行'
  if (item.exec_stat.last_pass_flag === true) return '通过'
  if (item.exec_stat.last_pass_flag === false) return '失败'
  return item.exec_stat.last_status || '未判定'
}
</script>

<template>
  <div class="case-card-wall">
    <button
      v-for="item in cases"
      :key="item.id"
      class="case-card"
      @click="emit('inspect', item)"
      @dblclick="emit('open', item)"
    >
      <div class="case-card__head">
        <span class="case-card__code">{{ item.code }}</span>
        <span class="case-exec-pill" :class="statusClass(item)">{{ statusLabel(item) }}</span>
      </div>
      <div class="case-card__name">{{ item.name }}</div>
      <div class="case-card__path">{{ item.category_path || '未分类' }}</div>
      <div class="case-card__meta">
        <span>{{ item.case_tier === 'QA_GOLDEN' ? '黄金集' : item.case_tier === 'QA_BASELINE' ? '基准集' : '开发中' }}</span>
        <span>{{ item.priority }}</span>
        <span v-if="item.exec_stat?.pass_rate_20 !== null && item.exec_stat?.pass_rate_20 !== undefined">
          通过率 {{ Math.round((item.exec_stat.pass_rate_20 ?? 0) * 100) }}%
        </span>
      </div>
      <div v-if="item.exec_stat?.trend?.length" class="case-trend-dots case-trend-dots--lg">
        <i v-for="(point, index) in item.exec_stat.trend" :key="index" :class="point === 'P' ? 'is-pass' : 'is-fail'" />
      </div>
    </button>
    <div v-if="!cases.length" class="case-workbench-empty">没有符合条件的用例</div>
  </div>
</template>