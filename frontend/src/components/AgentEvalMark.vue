<script setup lang="ts">
import { computed, useId } from 'vue'

/**
 * Agent 评测 · 折光之翼 Prism Wing
 *
 * 两片流体翼从同一顶点展开：白翼在前、玻璃翼在后，中央悬浮一枚折光心核。
 * 几何沿用原设计稿，未改动任何控制点；< 48px 自动切「收缩版」：
 *   1. 前翼加 0.9 描边把细笔画撑实
 *   2. 后翼透明度 .34 → .58
 *   3. 去掉 feDropShadow（缩小后只会糊成灰边）
 */
const props = withDefaults(
  defineProps<{
    /** 渲染尺寸（px）：侧栏 / 顶栏 32，登录页 44，标签页 16 */
    size?: number
    /** color 彩色（靛蓝底 + 心核）/ inverse 深底反白 / mono-ink 单色墨 / mono-inverse 单色反白 */
    tone?: 'color' | 'inverse' | 'mono-ink' | 'mono-inverse'
    /** 心核色：indigo（默认，与 --color-brand 同源）/ cyan（原稿青色，对比更强） */
    core?: 'indigo' | 'cyan'
    /** 覆盖收缩版判定；默认 size < 48 时自动启用 */
    small?: boolean
    /** 与品牌文字并排时为 true，避免读屏重复朗读品牌名 */
    decorative?: boolean
    label?: string
  }>(),
  {
    size: 32,
    tone: 'color',
    core: 'indigo',
    small: undefined,
    decorative: true,
    label: 'Agent 评测',
  },
)

const uid = useId()
const rid = (name: string) => `ae-${name}-${uid}`

const mono = computed(() => props.tone.startsWith('mono'))
const inverse = computed(() => props.tone === 'inverse' || props.tone === 'mono-inverse')
const isSmall = computed(() => props.small ?? props.size < 48)

/** 心核渐变（其余部分两套完全一致） */
const coreStops = computed(() =>
  props.core === 'cyan'
    ? ['#FFFFFF', '#67E8F9', '#38BDF8']
    : ['#FFFFFF', '#A5B4FC', '#4338CA'],
)

// —— 原稿几何 ——
const WING_GLASS =
  'M32.4 13.6C35.8 13.6 38.6 15.8 40.3 19.4L49.4 39.2C51.4 43.5 48.2 48.4 43.4 48.4C40.1 48.4 37.3 46.5 36.1 43.4L30.8 29.8C29.4 26.2 29.8 13.6 32.4 13.6Z'
const CORE =
  'M26.2 38.8C29.5 35.6 34.4 35.4 38.5 38.0C41.0 39.6 42.9 42.1 43.8 44.8C40.4 47.0 36.2 47.8 32.0 46.9C28.8 46.2 26.2 44.3 24.8 41.8C24.5 40.8 25.2 39.7 26.2 38.8Z'
const WING_FRONT =
  'M16.2 48.4C13.6 48.4 12.1 45.6 13.4 43.1L27.2 17.0C29.3 13.0 34.7 13.0 36.8 17.0C34.2 16.0 31.3 17.4 29.9 20.2L23.8 33.4C22.4 36.4 23.6 40.0 26.5 41.6C28.5 42.7 31.0 43.1 33.6 42.7C29.8 46.4 23.4 48.4 16.2 48.4Z'
</script>

<template>
  <svg
    :width="size"
    :height="size"
    viewBox="0 0 64 64"
    fill="none"
    xmlns="http://www.w3.org/2000/svg"
    :role="decorative ? undefined : 'img'"
    :aria-hidden="decorative ? 'true' : undefined"
    :aria-label="decorative ? undefined : label"
  >
    <defs>
      <linearGradient :id="rid('bg')" x1="4" y1="2" x2="60" y2="62" gradientUnits="userSpaceOnUse">
        <stop offset="0" stop-color="#7C7CF8" />
        <stop offset=".5" stop-color="#5347EE" />
        <stop offset="1" stop-color="#3A2CC4" />
      </linearGradient>
      <radialGradient :id="rid('glow')" cx="24%" cy="6%" r="72%">
        <stop offset="0" stop-color="#FFFFFF" stop-opacity=".34" />
        <stop offset="1" stop-color="#FFFFFF" stop-opacity="0" />
      </radialGradient>
      <radialGradient :id="rid('aura')" cx="86%" cy="96%" r="70%">
        <stop offset="0" stop-color="#8B7DFF" stop-opacity=".5" />
        <stop offset="1" stop-color="#8B7DFF" stop-opacity="0" />
      </radialGradient>
      <linearGradient :id="rid('wl')" x1="14" y1="14" x2="46" y2="50" gradientUnits="userSpaceOnUse">
        <stop offset="0" stop-color="#FFFFFF" />
        <stop offset="1" stop-color="#E2E7FF" />
      </linearGradient>
      <linearGradient :id="rid('wg')" x1="28" y1="14" x2="50" y2="48" gradientUnits="userSpaceOnUse">
        <stop offset="0" stop-color="#FFFFFF" :stop-opacity="isSmall ? 0.86 : 0.72" />
        <stop offset="1" stop-color="#C7D2FE" :stop-opacity="isSmall ? 0.58 : 0.34" />
      </linearGradient>
      <linearGradient :id="rid('ac')" x1="22" y1="26" x2="46" y2="48" gradientUnits="userSpaceOnUse">
        <stop offset="0" :stop-color="coreStops[0]" />
        <stop offset=".48" :stop-color="coreStops[1]" />
        <stop offset="1" :stop-color="coreStops[2]" />
      </linearGradient>
      <linearGradient :id="rid('rim')" x1="32" y1="4" x2="32" y2="60" gradientUnits="userSpaceOnUse">
        <stop offset="0" stop-color="#FFFFFF" stop-opacity=".52" />
        <stop offset=".5" stop-color="#FFFFFF" stop-opacity=".06" />
        <stop offset="1" stop-color="#FFFFFF" stop-opacity=".24" />
      </linearGradient>
      <filter :id="rid('shd')" x="-20%" y="-20%" width="140%" height="146%">
        <feDropShadow
          dx="0"
          dy="2.4"
          stdDeviation="2.4"
          flood-color="#1B1560"
          :flood-opacity="isSmall ? 0 : 0.5"
        />
      </filter>
      <clipPath :id="rid('tile')">
        <rect x="4" y="4" width="56" height="56" rx="16" />
      </clipPath>
    </defs>

    <template v-if="!mono">
      <rect
        v-if="inverse"
        x="4"
        y="4"
        width="56"
        height="56"
        rx="16"
        fill="#FFFFFF"
        fill-opacity=".08"
      />
      <template v-else>
        <g :clip-path="`url(#${rid('tile')})`">
          <rect x="4" y="4" width="56" height="56" rx="16" :fill="`url(#${rid('bg')})`" />
          <rect x="4" y="4" width="56" height="56" rx="16" :fill="`url(#${rid('glow')})`" />
          <rect x="4" y="4" width="56" height="56" rx="16" :fill="`url(#${rid('aura')})`" />
        </g>
      </template>
      <rect
        x="4.5"
        y="4.5"
        width="55"
        height="55"
        rx="15.5"
        fill="none"
        :stroke="inverse ? '#FFFFFF' : `url(#${rid('rim')})`"
        :stroke-opacity="inverse ? 0.22 : 1"
        stroke-width="1"
      />
    </template>

    <g :filter="mono || isSmall ? undefined : `url(#${rid('shd')})`">
      <path
        :d="WING_GLASS"
        :fill="mono ? 'currentColor' : `url(#${rid('wg')})`"
        :fill-opacity="mono ? 0.5 : 1"
        stroke="#FFFFFF"
        :stroke-opacity="isSmall && !mono ? 0.22 : 0"
        stroke-width=".7"
      />
      <path
        :d="CORE"
        :fill="mono ? 'currentColor' : `url(#${rid('ac')})`"
        :fill-opacity="mono ? 0.32 : 1"
      />
      <path
        :d="WING_FRONT"
        :fill="mono ? 'currentColor' : `url(#${rid('wl')})`"
        :stroke="isSmall && !mono ? '#FFFFFF' : undefined"
        :stroke-width="isSmall && !mono ? 0.9 : undefined"
      />
    </g>
  </svg>
</template>
