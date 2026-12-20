<script setup lang="ts">
import { computed, ref } from 'vue'
import type { TaskMultiTurnAnalytics } from '../../types'

const props = defineProps<{
  analytics: TaskMultiTurnAnalytics
}>()

const emit = defineEmits<{
  (e: 'focus-execution', executionId: number): void
}>()

const collapsed = ref(false)

const regressionRate = computed(() => props.analytics.tracks.REGRESSION?.pass_rate ?? null)
const capabilityRate = computed(() => props.analytics.tracks.CAPABILITY?.pass_rate ?? null)
const stability = computed(() => props.analytics.stability)

const maxFirstErrCount = computed(() =>
  Math.max(1, ...props.analytics.first_error_turns.map((item) => item.count)),
)

function fmtRate(rate: number | null | undefined): string {
  if (rate === null || rate === undefined) return '—'
  return `${rate.toFixed(1)}%`
}

function rateTone(rate: number | null | undefined): string {
  if (rate === null || rate === undefined) return 'text-ink-faint'
  if (rate >= 90) return 'text-emerald-600'
  if (rate >= 70) return 'text-amber-600'
  return 'text-rose-600'
}
</script>

<template>
  <section
    v-if="analytics.has_multi_turn"
    class="overflow-hidden rounded-[20px] border border-line bg-white shadow-tile"
  >
    <!-- 卡片页头 -->
    <div class="flex flex-wrap items-center justify-between gap-2 border-b border-line-soft px-5 py-3.5">
      <div class="flex flex-wrap items-center gap-2.5">
        <span class="inline-flex h-2 w-2 rounded-full bg-brand" />
        <h3 class="text-sm font-semibold text-ink">多轮对话质量与防偏科分析</h3>
        <span class="rounded-full bg-brand-soft px-2.5 py-0.5 text-[11px] font-medium text-brand-deep">
          多轮用例 {{ analytics.multi_turn_case_count }} / {{ analytics.total_case_count }}
        </span>
        <span
          v-if="analytics.imbalanced_pair_count > 0"
          class="rounded-full border border-amber-200 bg-amber-50 px-2.5 py-0.5 text-[11px] font-medium text-amber-700"
        >
          {{ analytics.imbalanced_pair_count }} 组成对失衡预警
        </span>
        <span
          v-if="analytics.trajectory_flags.length > 0"
          class="rounded-full border border-rose-200 bg-rose-50 px-2.5 py-0.5 text-[11px] font-medium text-rose-700"
        >
          冷盘检出 {{ analytics.trajectory_flags.reduce((acc, f) => acc + f.count, 0) }} 条风险信号
        </span>
      </div>

      <button
        type="button"
        class="rounded-lg border border-line bg-white px-2.5 py-1 text-[11px] font-medium text-ink-muted transition hover:border-line-strong hover:text-ink"
        @click="collapsed = !collapsed"
      >
        {{ collapsed ? '展开分析' : '收起' }}
      </button>
    </div>

    <div v-show="!collapsed" class="space-y-5 p-5">
      <!-- 顶部 4 格核心 KPI -->
      <div class="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
        <div class="rounded-2xl border border-line-soft bg-canvas/50 p-3.5">
          <div class="flex items-center justify-between">
            <span class="text-[11px] font-medium text-ink-muted">回归守门（REGRESSION）</span>
            <span class="font-mono text-[10px] text-ink-faint">
              {{ analytics.tracks.REGRESSION.passed }}/{{ analytics.tracks.REGRESSION.measured }}
            </span>
          </div>
          <p class="mt-1.5 font-mono text-2xl font-semibold tracking-tight" :class="rateTone(regressionRate)">
            {{ fmtRate(regressionRate) }}
          </p>
          <p class="mt-1 text-[11px] text-ink-faint">发版守门基线，目标接近 100%</p>
        </div>

        <div class="rounded-2xl border border-line-soft bg-canvas/50 p-3.5">
          <div class="flex items-center justify-between">
            <span class="text-[11px] font-medium text-ink-muted">能力爬坡（CAPABILITY）</span>
            <span class="font-mono text-[10px] text-ink-faint">
              {{ analytics.tracks.CAPABILITY.passed }}/{{ analytics.tracks.CAPABILITY.measured }}
            </span>
          </div>
          <p class="mt-1.5 font-mono text-2xl font-semibold tracking-tight" :class="rateTone(capabilityRate)">
            {{ fmtRate(capabilityRate) }}
          </p>
          <p class="mt-1 text-[11px] text-ink-faint">高难盲区追踪，用于牵引迭代</p>
        </div>

        <div class="rounded-2xl border border-line-soft bg-canvas/50 p-3.5">
          <div class="flex items-center justify-between">
            <span class="text-[11px] font-medium text-ink-muted">能力上限（pass@{{ stability.k }}）</span>
            <span class="font-mono text-[10px] text-ink-faint">
              {{ stability.pass_at_k_count }}/{{ stability.measured_cases }}
            </span>
          </div>
          <p class="mt-1.5 font-mono text-2xl font-semibold tracking-tight" :class="rateTone(stability.pass_at_k)">
            {{ fmtRate(stability.pass_at_k) }}
          </p>
          <p class="mt-1 text-[11px] text-ink-faint">
            {{ stability.k > 1 ? `连续 ${stability.k} 轮至少通过 1 次` : '单次运行 · 开启多轮采样见上限' }}
          </p>
        </div>

        <div class="rounded-2xl border border-line-soft bg-canvas/50 p-3.5">
          <div class="flex items-center justify-between">
            <span class="text-[11px] font-medium text-ink-muted">上线可靠性（pass^{{ stability.k }}）</span>
            <span class="font-mono text-[10px] text-ink-faint">
              {{ stability.pass_pow_k_count }}/{{ stability.measured_cases }}
            </span>
          </div>
          <p class="mt-1.5 font-mono text-2xl font-semibold tracking-tight" :class="rateTone(stability.pass_pow_k)">
            {{ fmtRate(stability.pass_pow_k) }}
          </p>
          <p class="mt-1 text-[11px] text-ink-faint">
            <template v-if="stability.k > 1">
              连续 {{ stability.k }} 轮全过 · 波动 {{ stability.flaky_cases }} 条
            </template>
            <template v-else>开启 repeat_rounds ≥ 3 评估稳定性</template>
          </p>
        </div>
      </div>

      <!-- 4 大能力域通过率胶囊条 -->
      <div v-if="analytics.domains.length" class="flex flex-wrap items-center gap-2">
        <span class="text-[11px] font-medium text-ink-muted">能力域分布：</span>
        <div
          v-for="item in analytics.domains"
          :key="item.domain"
          class="inline-flex items-center gap-1.5 rounded-full border border-line bg-slate-50/70 px-3 py-1 text-xs"
        >
          <span class="font-medium text-ink-soft">{{ item.label }}</span>
          <span class="font-mono font-semibold" :class="rateTone(item.pass_rate)">
            {{ fmtRate(item.pass_rate) }}
          </span>
          <span class="font-mono text-[10px] text-ink-faint">({{ item.passed }}/{{ item.measured }})</span>
        </div>
      </div>

      <!-- 下半区双栏：左=防偏科成对矩阵+二元断言；右=首次失守轮次+冷盘异步风险标 -->
      <div class="grid grid-cols-1 gap-4 lg:grid-cols-2">
        <!-- 左栏：成对防偏科平衡矩阵 + 客服二元断言 -->
        <div class="space-y-4">
          <div class="rounded-2xl border border-line-soft p-4">
            <div class="mb-3 flex items-center justify-between">
              <h4 class="text-xs font-semibold text-ink">成对防偏科平衡矩阵</h4>
              <span class="text-[11px] text-ink-faint">正向（该做）vs 反向（不该做）</span>
            </div>

            <div v-if="!analytics.pair_balance.length" class="py-4 text-center text-xs text-ink-faint">
              本批次暂未配置成对设防用例（填写相同「成对组号」与正/反极性后自动生成）
            </div>
            <div v-else class="space-y-3">
              <div
                v-for="pair in analytics.pair_balance"
                :key="pair.pair_group_id"
                class="rounded-xl border px-3 py-2.5"
                :class="
                  pair.imbalanced
                    ? 'border-amber-200 bg-amber-50/40'
                    : 'border-line-soft bg-slate-50/40'
                "
              >
                <div class="mb-2 flex flex-wrap items-center justify-between gap-2">
                  <div class="flex items-center gap-2">
                    <span class="font-mono text-xs font-semibold text-ink">{{ pair.pair_group_id }}</span>
                    <span class="rounded bg-white px-1.5 py-0.5 text-[10px] text-ink-muted ring-1 ring-line-soft">
                      {{ pair.domain_label }}
                    </span>
                  </div>
                  <span
                    class="rounded-full px-2 py-0.5 text-[10px] font-medium"
                    :class="
                      pair.imbalanced
                        ? 'bg-amber-100 text-amber-800'
                        : 'bg-emerald-50 text-emerald-700'
                    "
                  >
                    {{ pair.hint }}
                  </span>
                </div>

                <div class="grid grid-cols-2 gap-3 text-[11px]">
                  <div>
                    <div class="mb-1 flex justify-between text-ink-muted">
                      <span>正向（POSITIVE）</span>
                      <span class="font-mono font-semibold text-ink">{{ fmtRate(pair.positive_rate) }}</span>
                    </div>
                    <div class="h-1.5 overflow-hidden rounded-full bg-slate-200/80">
                      <div
                        class="h-full rounded-full bg-brand transition-all"
                        :style="{ width: `${pair.positive_rate ?? 0}%` }"
                      />
                    </div>
                  </div>
                  <div>
                    <div class="mb-1 flex justify-between text-ink-muted">
                      <span>反向（NEGATIVE）</span>
                      <span class="font-mono font-semibold text-ink">{{ fmtRate(pair.negative_rate) }}</span>
                    </div>
                    <div class="h-1.5 overflow-hidden rounded-full bg-slate-200/80">
                      <div
                        class="h-full rounded-full bg-emerald-500 transition-all"
                        :style="{ width: `${pair.negative_rate ?? 0}%` }"
                      />
                    </div>
                  </div>
                </div>
              </div>
            </div>
          </div>

          <!-- 客服二元维度断言汇总 -->
          <div v-if="analytics.aspect_critics.length" class="rounded-2xl border border-line-soft p-4">
            <h4 class="mb-3 text-xs font-semibold text-ink">会话二元断言达标率（Binary Critics）</h4>
            <div class="space-y-2.5">
              <div v-for="aspect in analytics.aspect_critics" :key="aspect.key" class="space-y-1">
                <div class="flex items-center justify-between text-xs">
                  <span class="text-ink-soft">{{ aspect.label }}</span>
                  <span class="font-mono text-[11px] font-semibold" :class="rateTone(aspect.pass_rate)">
                    {{ fmtRate(aspect.pass_rate) }}
                    <span class="font-normal text-ink-faint">({{ aspect.passed }}/{{ aspect.total }})</span>
                  </span>
                </div>
                <div class="h-1.5 overflow-hidden rounded-full bg-slate-100">
                  <div
                    class="h-full rounded-full bg-brand/85 transition-all"
                    :style="{ width: `${aspect.pass_rate ?? 0}%` }"
                  />
                </div>
              </div>
            </div>
          </div>
        </div>

        <!-- 右栏：首次失守轮次分布 + 冷盘异步轨迹风险标 -->
        <div class="space-y-4">
          <div class="rounded-2xl border border-line-soft p-4">
            <div class="mb-3 flex items-center justify-between">
              <h4 class="text-xs font-semibold text-ink">首次失守轮次分布</h4>
              <span class="text-[11px] text-ink-faint">定位对话衰减拐点</span>
            </div>

            <div v-if="!analytics.first_error_turns.length" class="py-4 text-center text-xs text-ink-faint">
              暂无失败轮次定位记录
            </div>
            <div v-else class="space-y-2">
              <div
                v-for="bucket in analytics.first_error_turns"
                :key="bucket.turn"
                class="flex items-center gap-3 text-xs"
              >
                <span class="w-14 shrink-0 whitespace-nowrap font-mono text-[11px] font-semibold text-ink-soft">
                  第 {{ bucket.turn }} 轮
                </span>
                <div class="h-2 flex-1 overflow-hidden rounded-full bg-slate-100">
                  <div
                    class="h-full rounded-full bg-rose-400 transition-all"
                    :style="{ width: `${Math.max(8, (bucket.count / maxFirstErrCount) * 100)}%` }"
                  />
                </div>
                <span class="w-12 shrink-0 text-right font-mono text-[11px] font-semibold text-rose-600">
                  {{ bucket.count }} 条
                </span>
              </div>
            </div>
          </div>

          <div class="rounded-2xl border border-line-soft p-4">
            <div class="mb-3 flex items-center justify-between">
              <h4 class="text-xs font-semibold text-ink">冷盘异步轨迹风险标（nodes[] 审计）</h4>
              <span class="text-[11px] text-ink-faint">纯诊断 · 不覆写主判分</span>
            </div>

            <div v-if="!analytics.trajectory_flags.length" class="py-4 text-center text-xs text-ink-faint">
              已回填冷盘轨迹暂未检出脏缓存、空值幻觉或幸运通过风险
            </div>
            <div v-else class="flex flex-wrap gap-2">
              <button
                v-for="item in analytics.trajectory_flags"
                :key="item.flag"
                type="button"
                class="inline-flex items-center gap-1.5 rounded-xl border border-amber-200 bg-amber-50/80 px-3 py-1.5 text-xs font-medium text-amber-800 transition hover:bg-amber-100"
                :title="`点击定位首条命中记录 #${item.execution_ids[0] ?? ''}`"
                @click="item.execution_ids[0] && emit('focus-execution', item.execution_ids[0])"
              >
                <span>{{ item.label }}</span>
                <span class="rounded-full bg-amber-200/80 px-1.5 py-0.5 font-mono text-[10px] font-bold text-amber-900">
                  {{ item.count }}
                </span>
              </button>
            </div>
          </div>
        </div>
      </div>
    </div>
  </section>
</template>
