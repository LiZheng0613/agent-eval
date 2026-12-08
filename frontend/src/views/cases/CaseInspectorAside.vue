<script setup lang="ts">
import { computed } from 'vue'
import type { TestCase } from '../../types'

const props = defineProps<{
  item: TestCase | null
  environmentName?: string | null
}>()

const emit = defineEmits<{
  (event: 'close'): void
  (event: 'open', item: TestCase): void
  (event: 'debug', item: TestCase): void
  (event: 'copy', item: TestCase): void
  (event: 'review', item: TestCase): void
  (event: 'flow', item: TestCase): void
  (event: 'trace', executionId: number): void
}>()

const stat = computed(() => props.item?.exec_stat ?? null)
const gates = computed(() => stat.value?.last_gates_json ?? null)
const trend = computed(() => stat.value?.trend ?? [])

function rate(value?: number | null): string {
  return value === null || value === undefined ? '—' : `${Math.round(value * 100)}%`
}
</script>

<template>
  <aside class="case-inspector">
    <template v-if="item">
      <header class="case-inspector__head">
        <div>
          <div class="case-inspector__code">{{ item.code }}</div>
          <h3>{{ item.name }}</h3>
          <div class="case-inspector__path">{{ item.category_path || '未分类' }}</div>
        </div>
        <button class="case-icon-btn" title="关闭检视" @click="emit('close')">×</button>
      </header>

      <section class="case-inspector__section">
        <div class="case-inspector__section-title">执行画像</div>
        <div v-if="stat && stat.last_execution_id" class="case-inspector__grid">
          <div><span>最近状态</span><strong>{{ stat.last_status || '—' }}</strong></div>
          <div><span>通过率(20)</span><strong>{{ rate(stat.pass_rate_20) }}</strong></div>
          <div><span>通过率(50)</span><strong>{{ rate(stat.pass_rate_50) }}</strong></div>
          <div><span>连续失败</span><strong>{{ stat.fail_streak ?? 0 }}</strong></div>
          <div><span>波动分</span><strong>{{ stat.flaky_score ?? '—' }}</strong></div>
          <div><span>30 天覆盖</span><strong>{{ stat.coverage_30d ?? 0 }}</strong></div>
          <div><span>环境口径</span><strong>{{ stat.env_scope_key === 0 ? '全正式环境' : environmentName || stat.env_scope_key }}</strong></div>
          <div><span>最近耗时</span><strong>{{ stat.last_latency_ms !== null && stat.last_latency_ms !== undefined ? `${Math.round(stat.last_latency_ms)} ms` : '—' }}</strong></div>
        </div>
        <div v-else class="case-workbench-empty">暂无正式执行记录，执行后自动生成画像。</div>
        <div v-if="trend.length" class="case-trend-dots case-trend-dots--lg">
          <i v-for="(point, index) in trend" :key="index" :class="point === 'P' ? 'is-pass' : 'is-fail'" />
        </div>
        <div v-if="stat?.last_failure_root" class="case-inspector__failure">
          最近失败归因：{{ stat.last_failure_root }}
        </div>
      </section>

      <section class="case-inspector__section">
        <div class="case-inspector__section-title">契约四道闸门</div>
        <div v-if="gates" class="case-gates">
          <span v-for="(passed, key) in gates" :key="key" class="case-gate" :class="passed ? 'is-pass' : 'is-fail'">
            {{ key }}
          </span>
        </div>
        <div v-else class="case-workbench-empty">最近一次不是答案契约执行。</div>
      </section>

      <section class="case-inspector__section">
        <div class="case-inspector__section-title">快捷操作</div>
        <div class="case-inspector__actions">
          <button class="case-toolbar-btn" @click="emit('open', item)">打开详情</button>
          <button class="case-toolbar-btn" @click="emit('debug', item)">沙盒调试</button>
          <button class="case-toolbar-btn" @click="emit('copy', item)">复制用例</button>
          <button class="case-toolbar-btn" @click="emit('review', item)">评审</button>
          <button class="case-toolbar-btn" @click="emit('flow', item)">流转</button>
          <button
            v-if="stat?.last_execution_id"
            class="case-toolbar-btn"
            @click="emit('trace', stat.last_execution_id)"
          >
            查看最近 Trace
          </button>
        </div>
      </section>
    </template>
    <div v-else class="case-inspector__placeholder">选择一条用例查看执行画像与快捷操作</div>
  </aside>
</template>