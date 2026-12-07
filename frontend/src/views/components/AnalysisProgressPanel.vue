<script setup lang="ts">
import { computed } from 'vue'
import type {
  IssueDistributionBucket,
  ProjectOwnerAnalysisProgress,
  TaskAnalysisProgress,
} from '../../types'
import { formatPercent } from '../../utils/format'
import OverlayScrollArea from './OverlayScrollArea.vue'

type Progress = TaskAnalysisProgress | ProjectOwnerAnalysisProgress

const props = withDefaults(
  defineProps<{
    progress: Progress | null
    title?: string
    showTitle?: boolean
  }>(),
  {
    title: '失败用例分析',
    showTitle: true,
  },
)

const ISSUE_META: Record<
  string,
  { label: string; bar: string; dot: string; text: string }
> = {
  CASE: { label: '用例', bar: 'bg-indigo-500', dot: 'bg-indigo-500', text: 'text-indigo-700' },
  SYSTEM: { label: '系统', bar: 'bg-rose-500', dot: 'bg-rose-500', text: 'text-rose-700' },
  ENVIRONMENT: { label: '环境', bar: 'bg-amber-500', dot: 'bg-amber-500', text: 'text-amber-700' },
  DATA: { label: '数据', bar: 'bg-sky-500', dot: 'bg-sky-500', text: 'text-sky-700' },
  PROMPT: { label: '提示词', bar: 'bg-violet-500', dot: 'bg-violet-500', text: 'text-violet-700' },
  UNKNOWN: { label: '待定', bar: 'bg-slate-400', dot: 'bg-slate-400', text: 'text-slate-600' },
  UNCLASSIFIED: { label: '未分类', bar: 'bg-slate-300', dot: 'bg-slate-300', text: 'text-slate-500' },
}

function issueMeta(issueType: string) {
  return (
    ISSUE_META[issueType] ?? {
      label: issueType || '未分类',
      bar: 'bg-slate-300',
      dot: 'bg-slate-300',
      text: 'text-slate-500',
    }
  )
}

const rateText = computed(() =>
  formatPercent(props.progress?.analyzed_rate ?? null, 1).replace('%', ''),
)
const issues = computed<IssueDistributionBucket[]>(() =>
  (props.progress?.issues ?? []).filter((item) => item.count > 0),
)
const owners = computed(() => props.progress?.owners ?? [])

function ringColor(bucket: { analyzed: number; analyzed_rate: number | null }) {
  if (bucket.analyzed <= 0) return '#94a3b8'
  const pct = bucket.analyzed_rate ?? 0
  if (pct >= 100) return '#059669'
  if (pct >= 75) return '#10b981'
  if (pct >= 50) return '#65a30d'
  if (pct >= 25) return '#d97706'
  return '#ea580c'
}

function ringStyle(bucket: { analyzed: number; analyzed_rate: number | null }) {
  const pct = Math.min(100, Math.max(0, bucket.analyzed_rate ?? 0))
  return {
    background: `conic-gradient(${ringColor(bucket)} ${pct}%, #eef2f7 0)`,
  }
}
</script>

<template>
  <div v-if="progress" class="space-y-2">
    <div class="flex flex-wrap items-center gap-x-3 gap-y-1.5">
      <span
        v-if="showTitle"
        class="flex-none whitespace-nowrap text-[11px] font-semibold text-slate-600"
      >
        {{ title }}
      </span>
      <span class="flex flex-none items-baseline">
        <span class="text-[16px] font-semibold leading-none tracking-[-0.02em] tabular-nums text-slate-900">
          {{ rateText }}
        </span>
        <span class="ml-0.5 text-[9px] font-semibold text-slate-500">%</span>
      </span>
      <span class="flex-none whitespace-nowrap text-[10.5px] text-slate-500">
        已分析
        <b class="font-semibold tabular-nums text-emerald-700">{{ progress.analyzed }}</b>
        / {{ progress.total }}
        <span class="mx-1.5 inline-block h-3 w-px bg-slate-200 align-[-1px]" />
        待分析
        <b class="font-semibold tabular-nums text-amber-700">{{ progress.pending }}</b>
      </span>
      <div
        v-if="issues.length"
        class="flex min-w-[280px] flex-1 items-center gap-2 border-l border-slate-200 pl-3"
      >
        <span class="flex-none whitespace-nowrap text-[10.5px] font-semibold text-slate-600">
          问题归属
        </span>
        <OverlayScrollArea
          class="min-w-0 flex-1"
          :refresh-key="issues.length"
          content-class="items-center gap-2 whitespace-nowrap text-[9.5px]"
        >
          <span
            v-for="issue in issues"
            :key="issue.issue_type"
            class="inline-flex flex-none items-center gap-1"
            :class="issueMeta(issue.issue_type).text"
          >
            <span class="h-1.5 w-1.5 rounded-full" :class="issueMeta(issue.issue_type).dot" />
            {{ issueMeta(issue.issue_type).label }}
            <b class="font-semibold tabular-nums">{{ issue.count }}</b>
          </span>
        </OverlayScrollArea>
      </div>
    </div>
    <div class="flex items-center gap-2.5 border-t border-slate-100 pt-2">
      <span class="w-[64px] flex-none text-[10.5px] font-semibold leading-tight text-slate-600">
        责任人 {{ owners.length }}
      </span>
      <div v-if="owners.length" class="relative min-w-0 flex-1">
        <OverlayScrollArea :refresh-key="owners.length" content-class="gap-2">
          <div
            v-for="bucket in owners"
            :key="bucket.owner"
            class="flex w-[154px] flex-none items-center gap-1.5 rounded-lg border border-slate-100 bg-white px-2 py-1"
            :title="`${bucket.owner}：${formatPercent(bucket.analyzed_rate, 1)}（已分析 ${bucket.analyzed} / ${bucket.total}）`"
          >
            <span class="relative h-[24px] w-[24px] flex-none rounded-full" :style="ringStyle(bucket)">
              <span class="absolute inset-[3px] rounded-full bg-white" />
            </span>
            <span class="min-w-0 flex-1 truncate text-[10px] font-semibold text-slate-700">
              {{ bucket.owner }}
            </span>
            <span class="flex-none text-[9px] tabular-nums">
              <span class="font-semibold" :style="{ color: ringColor(bucket) }">
                {{ bucket.analyzed }}
              </span>
              <span class="text-slate-400">/{{ bucket.total }}</span>
            </span>
          </div>
        </OverlayScrollArea>
        <div
          v-if="owners.length > 4"
          class="pointer-events-none absolute inset-y-0 right-0 w-10 bg-gradient-to-l from-white to-transparent"
        />
      </div>
      <span v-else class="text-[10px] text-slate-400">暂无失败用例</span>
    </div>
  </div>
</template>
