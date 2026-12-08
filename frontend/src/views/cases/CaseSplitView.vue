<script setup lang="ts">
import { computed } from 'vue'
import type { CaseColumnDescriptor, CaseDensity, TestCase } from '../../types'

const props = withDefaults(
  defineProps<{
    cases: TestCase[]
    columns: CaseColumnDescriptor[]
    selectedId: number | null
    density?: CaseDensity
  }>(),
  { density: 'COMFORTABLE' },
)

const emit = defineEmits<{
  (event: 'select', id: number): void
  (event: 'open', item: TestCase): void
}>()

const active = computed<TestCase | null>(() => {
  if (!props.cases.length) return null
  return props.cases.find((item) => item.id === props.selectedId) ?? props.cases[0]
})

const visibleColumns = computed(() => props.columns.filter((column) => column.visible))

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

function passRate(item?: TestCase | null): string {
  const value = item?.exec_stat?.pass_rate_20
  return value === null || value === undefined ? '—' : `${Math.round(value * 100)}%`
}

function latency(item?: TestCase | null): string {
  const value = item?.exec_stat?.last_latency_ms ?? item?.exec_stat?.avg_latency_ms
  return value === null || value === undefined ? '—' : `${Math.round(value)} ms`
}

function finished(item?: TestCase | null): string {
  if (!item?.exec_stat?.last_finished_at) return '—'
  const date = new Date(item.exec_stat.last_finished_at)
  return Number.isNaN(date.getTime()) ? '—' : date.toLocaleString()
}

function customValue(item: TestCase, key: string): string {
  const value = item.custom_fields?.[key]
  if (Array.isArray(value)) return value.join('、') || '—'
  if (typeof value === 'boolean') return value ? '是' : '否'
  return value === null || value === undefined || value === '' ? '—' : String(value)
}

const customColumns = computed(() =>
  visibleColumns.value.filter((column) => column.key.startsWith('custom:')).slice(0, 4),
)

const gates = computed(() => {
  const raw = active.value?.exec_stat?.last_gates_json
  if (!raw) return []
  return Object.entries(raw).map(([key, passed]) => ({ key, passed: Boolean(passed) }))
})

function leftSubtitle(item: TestCase): string {
  const tier = tierLabel(item.case_tier)
  return `${tier} · 通过率 ${passRate(item)}`
}
</script>

<template>
  <div class="case-split-layout" :class="`is-${density.toLowerCase()}`">
    <div class="case-split-list">
      <button
        v-for="item in cases"
        :key="item.id"
        type="button"
        class="case-split-item"
        :class="{ 'is-active': active?.id === item.id }"
        @click="emit('select', item.id)"
      >
        <div class="case-split-item__top">
          <span class="case-code-mono">{{ item.code }}</span>
          <span class="case-exec-pill" :class="execMeta(item).className">
            {{ execMeta(item).label }}
          </span>
        </div>
        <div class="case-split-item__name">{{ item.name }}</div>
        <div class="case-split-item__meta">{{ leftSubtitle(item) }}</div>
      </button>
      <div v-if="!cases.length" class="case-workbench-empty">没有符合当前条件的用例</div>
    </div>

    <div v-if="active" class="case-split-detail">
      <div>
        <div class="case-split-detail__meta">
          {{ tierLabel(active.case_tier) }} · 负责人 {{ active.owner || '—' }}
        </div>
        <h3 class="case-split-detail__title">{{ active.name }}</h3>
        <div class="case-split-detail__badges">
          <span class="case-code-mono">{{ active.code }}</span>
          <span class="case-exec-pill" :class="execMeta(active).className">
            {{ execMeta(active).label }}
          </span>
          <span class="case-pill is-neutral">{{ active.priority }}</span>
          <span v-for="tag in active.tags ?? []" :key="tag" class="case-tag-chip">#{{ tag }}</span>
        </div>
      </div>

      <div class="case-insp-grid">
        <div class="case-insp-kv">
          <span>近 20 次通过率</span>
          <strong>{{ passRate(active) }}</strong>
        </div>
        <div class="case-insp-kv">
          <span>连续失败次数</span>
          <strong>{{ active.exec_stat?.fail_streak ?? 0 }} 次</strong>
        </div>
        <div class="case-insp-kv">
          <span>最近耗时</span>
          <strong>{{ latency(active) }}</strong>
        </div>
        <div class="case-insp-kv">
          <span>最近执行</span>
          <strong>{{ finished(active) }}</strong>
        </div>
        <div v-for="column in customColumns" :key="column.key" class="case-insp-kv">
          <span>{{ column.label }}</span>
          <strong>{{ customValue(active, column.key.slice(7)) }}</strong>
        </div>
      </div>

      <div v-if="active.exec_stat?.last_failure_root" class="case-insp-failure">
        <strong>最近失败归因：</strong>{{ active.exec_stat.last_failure_root }}
      </div>

      <div>
        <div class="case-insp-section-title">契约四道闸门</div>
        <div v-if="gates.length" class="case-gates">
          <span
            v-for="gate in gates"
            :key="gate.key"
            class="case-gate"
            :class="gate.passed ? 'is-pass' : 'is-fail'"
          >
            <svg v-if="gate.passed" class="h-3 w-3" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
              <path d="m5 12 4 4L19 6" />
            </svg>
            <svg v-else class="h-3 w-3" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" aria-hidden="true">
              <path d="M6 6l12 12M18 6 6 18" />
            </svg>
            {{ gate.key }}
          </span>
        </div>
        <div v-else class="case-insp-empty">暂无答案契约闸门记录</div>
      </div>

      <div class="case-split-detail__actions">
        <button type="button" class="case-toolbar-btn case-toolbar-btn--primary" @click="emit('open', active)">
          打开完整详情 →
        </button>
        <span class="case-insp-hint">右侧为执行画像与闸门速览，完整版本 / Diff / 回滚请进入详情页。</span>
      </div>
    </div>
    <div v-else class="case-split-detail case-split-detail--empty">
      选择左侧用例查看执行画像与操作
    </div>
  </div>
</template>
