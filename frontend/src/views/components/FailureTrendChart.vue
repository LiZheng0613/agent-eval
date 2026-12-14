<script setup lang="ts">
import { computed, ref } from 'vue'
import type { BatchFailureTrendPoint } from '../../types'
import { failureIssueMeta } from '../../utils/failureCategories'

const props = defineProps<{
  points: BatchFailureTrendPoint[]
  visibleIssues: string[]
  metric: 'count' | 'rate'
}>()

const WIDTH = 900
const HEIGHT = 190
const LEFT = 38
const RIGHT = 888
const TOP = 12
const BOTTOM = 164

const hovered = ref<number | null>(null)

const countScale = computed(() => {
  const totals = props.points.map((point) =>
    props.visibleIssues.reduce((sum, key) => sum + (point.by_issue[key] || 0), 0),
  )
  return niceScale(Math.max(1, ...totals), 1)
})

const rateScale = computed(() => {
  const rates = props.points.map((point) => point.failure_rate)
  return niceScale(Math.max(1, ...rates), 1)
})

/** 生成 4 等分刻度：放大到能覆盖峰值，并把刻度收敛到 1 / 2 / 2.5 / 5 × 10^n。 */
function niceScale(peak: number, minStep: number): { max: number; step: number } {
  const rough = Math.max(peak, minStep * 4) / 4
  const magnitude = 10 ** Math.floor(Math.log10(rough))
  const normalized = rough / magnitude
  const nice =
    normalized <= 1 ? 1 : normalized <= 2 ? 2 : normalized <= 2.5 ? 2.5 : normalized <= 5 ? 5 : 10
  const step = Math.max(minStep, nice * magnitude)
  return { max: step * 4, step }
}

const scale = computed(() => (props.metric === 'count' ? countScale.value : rateScale.value))

const step = computed(() =>
  props.points.length > 1 ? (RIGHT - LEFT) / (props.points.length - 1) : 0,
)

const labelStep = computed(() => Math.max(1, Math.ceil(props.points.length / 10)))

const barWidth = computed(() => Math.min(26, Math.max(6, step.value * 0.52)))

const gridValues = computed(() =>
  [0, 1, 2, 3, 4].map((index) => Number((scale.value.step * index).toFixed(2))),
)

function axisText(value: number): string {
  return Number.isInteger(value) ? String(value) : value.toFixed(1)
}

function yForRate(rate: number): number {
  return BOTTOM - (rate / scale.value.max) * (BOTTOM - TOP)
}

/** 首尾数据点向绘图区内收约半个横轴标签宽度，避免与端部标签的视觉中心错位 / 被裁切。 */
const EDGE_INSET = 13

function pointX(index: number): number {
  const center = LEFT + step.value * index
  return Math.min(RIGHT - EDGE_INSET, Math.max(LEFT + EDGE_INSET, center))
}

const linePoints = computed(() =>
  props.points
    .map((point, index) => {
      const x = pointX(index)
      const y = yForRate(point.failure_rate)
      return `${x.toFixed(1)},${y.toFixed(1)}`
    })
    .join(' '),
)

const areaPath = computed(() => {
  if (!props.points.length) return ''
  const firstX = pointX(0)
  const lastX = pointX(props.points.length - 1)
  return `M${firstX.toFixed(1)},${BOTTOM} L${linePoints.value.replaceAll(' ', ' L')} L${lastX.toFixed(1)},${BOTTOM} L${firstX.toFixed(1)},${BOTTOM} Z`
})

const active = computed(() => {
  if (hovered.value === null) return null
  const point = props.points[hovered.value]
  if (!point) return null
  return { point, x: pointX(hovered.value) }
})

const tooltipX = computed(() => {
  if (!active.value) return LEFT
  return Math.min(RIGHT - 150, Math.max(LEFT, active.value.x - 70))
})

function rateLabel(value: number): string {
  return `${value.toFixed(1)}%`
}
</script>

<template>
  <svg
    class="block h-full w-full"
    :viewBox="`0 0 ${WIDTH} ${HEIGHT}`"
    role="img"
    :aria-label="`失败趋势图，共 ${points.length} 个时间点`"
  >
    <defs>
      <linearGradient id="failure-rate-area" x1="0" y1="0" x2="0" y2="1">
        <stop offset="0%" stop-color="#4f46e5" stop-opacity=".18" />
        <stop offset="100%" stop-color="#4f46e5" stop-opacity="0" />
      </linearGradient>
    </defs>

    <g v-for="(label, index) in gridValues" :key="`grid-${index}`">
      <line
        :x1="LEFT"
        :y1="BOTTOM - (index / 4) * (BOTTOM - TOP)"
        :x2="RIGHT"
        :y2="BOTTOM - (index / 4) * (BOTTOM - TOP)"
        :stroke="index === 0 ? '#e8e8ed' : '#f0f0f4'"
      />
      <text
        :x="LEFT - 8"
        :y="BOTTOM - (index / 4) * (BOTTOM - TOP) + 3"
        text-anchor="end"
        font-size="9"
        fill="#64748b"
      >
        {{ axisText(label) }}{{ metric === 'rate' ? '%' : '' }}
      </text>
    </g>

    <template v-if="metric === 'count'">
      <g v-for="(point, index) in points" :key="`bar-${point.bucket}`" class="cursor-crosshair">
        <g v-for="key in visibleIssues" :key="`${point.bucket}-${key}`">
          <rect
            v-if="(point.by_issue[key] || 0) > 0"
            :x="pointX(index) - barWidth / 2"
            :y="
              BOTTOM -
              ((visibleIssues.slice(0, visibleIssues.indexOf(key)).reduce((sum, item) => sum + (point.by_issue[item] || 0), 0) +
                (point.by_issue[key] || 0)) /
                scale.max) *
                (BOTTOM - TOP)
            "
            :width="barWidth"
            :height="((point.by_issue[key] || 0) / scale.max) * (BOTTOM - TOP)"
            rx="2"
            :fill="failureIssueMeta(key).color"
          />
        </g>
        <rect
          :x="pointX(index) - step / 2"
          :y="TOP"
          :width="Math.max(step, 1)"
          :height="BOTTOM - TOP"
          fill="transparent"
          @mouseenter="hovered = index"
          @mouseleave="hovered = null"
        />
      </g>
    </template>

    <template v-else>
      <path v-if="areaPath" :d="areaPath" fill="url(#failure-rate-area)" />
      <polyline
        :points="linePoints"
        fill="none"
        stroke="#4f46e5"
        stroke-width="2"
        stroke-linejoin="round"
        stroke-linecap="round"
      />
      <g fill="#fff" stroke="#4f46e5" stroke-width="1.8">
        <circle
          v-for="(point, index) in points"
          :key="`dot-${point.bucket}`"
          :cx="pointX(index)"
          :cy="yForRate(point.failure_rate)"
          r="3"
        />
      </g>
      <rect
        v-for="(point, index) in points"
        :key="`rate-hit-${point.bucket}`"
        :x="pointX(index) - step / 2"
        :y="TOP"
        :width="Math.max(step, 1)"
        :height="BOTTOM - TOP"
        fill="transparent"
        @mouseenter="hovered = index"
        @mouseleave="hovered = null"
      />
    </template>

    <g v-if="active">
      <rect :x="tooltipX" y="8" width="150" height="40" rx="7" fill="#111827" opacity=".94" />
      <text :x="tooltipX + 9" y="22" font-size="9.5" fill="#fff">
        {{ active.point.label }} · {{ active.point.failures }} 次失败
      </text>
      <text :x="tooltipX + 9" y="36" font-size="9" fill="#cbd5e1">
        执行 {{ active.point.executions }} 次 · 失败率 {{ rateLabel(active.point.failure_rate) }}
      </text>
    </g>

    <g font-size="9" fill="#64748b" text-anchor="middle">
      <text
        v-for="(point, index) in points"
        v-show="index % labelStep === 0 || index === points.length - 1"
        :key="`label-${point.bucket}`"
        :x="LEFT + step * index"
        :y="BOTTOM + 17"
        :text-anchor="index === 0 ? 'start' : index === points.length - 1 ? 'end' : 'middle'"
      >
        {{ point.label }}
      </text>
    </g>
  </svg>
</template>
