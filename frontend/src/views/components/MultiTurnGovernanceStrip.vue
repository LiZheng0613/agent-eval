<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { caseWorkbenchApi } from '../../api/caseWorkbench'
import SelectButton from '../../components/SelectButton.vue'
import type { MultiTurnDomain, MultiTurnPreset, PairPolarity, SuiteTrack } from '../../types'

defineProps<{
  mtDomain: MultiTurnDomain | null
  suiteTrack: SuiteTrack | null
  pairGroupId: string
  pairPolarity: PairPolarity | null
}>()

const emit = defineEmits<{
  (e: 'update:mtDomain', value: MultiTurnDomain | null): void
  (e: 'update:suiteTrack', value: SuiteTrack | null): void
  (e: 'update:pairGroupId', value: string): void
  (e: 'update:pairPolarity', value: PairPolarity | null): void
  (e: 'apply-preset', preset: MultiTurnPreset): void
}>()

const DOMAIN_OPTIONS: Array<{ value: MultiTurnDomain; label: string }> = [
  { value: 'CONVERGENCE', label: '需求收敛与条件演进' },
  { value: 'CONTEXT_KNOWLEDGE', label: '上下文记忆与知识边界' },
  { value: 'STANCE_POLICY', label: '立场沟通与合规红线' },
  { value: 'TOOL_RETRIEVAL', label: '工具刷新与检索质量' },
]

const presetsOpen = ref(false)
const presets = ref<MultiTurnPreset[]>([])
const loadingPresets = ref(false)

async function loadPresets(): Promise<void> {
  if (presets.value.length || loadingPresets.value) return
  loadingPresets.value = true
  try {
    presets.value = await caseWorkbenchApi.multiTurnPresets()
  } catch {
    presets.value = []
  } finally {
    loadingPresets.value = false
  }
}

function togglePresets(): void {
  presetsOpen.value = !presetsOpen.value
  if (presetsOpen.value) void loadPresets()
}

function selectPreset(preset: MultiTurnPreset): void {
  emit('apply-preset', preset)
  presetsOpen.value = false
}

onMounted(() => {
  void loadPresets()
})
</script>

<template>
  <div class="rounded-2xl border border-brand-edge/80 bg-brand-soft/35 p-3.5">
    <div class="mb-2.5 flex flex-wrap items-center justify-between gap-2">
      <div class="flex items-center gap-2">
        <span class="h-1.5 w-1.5 rounded-full bg-brand" />
        <span class="text-xs font-semibold text-ink">多轮场景治理与防偏科配置</span>
        <span class="text-[11px] text-ink-muted">选填 · 用于双轨守门与成对平衡分析</span>
      </div>
      <button
        type="button"
        class="inline-flex items-center gap-1 rounded-lg border border-brand-edge bg-white px-2.5 py-1 text-[11px] font-medium text-brand-deep transition hover:bg-brand hover:text-white"
        @click="togglePresets"
      >
        {{ presetsOpen ? '收起客服模板' : '套用客服多轮模板' }}
      </button>
    </div>

    <!-- 客服多轮预设模板画廊 -->
    <div
      v-if="presetsOpen"
      class="mb-3 grid gap-2 rounded-xl border border-line bg-white p-2.5 sm:grid-cols-2"
    >
      <div v-if="loadingPresets" class="col-span-full py-4 text-center text-xs text-ink-faint">
        加载模板库…
      </div>
      <button
        v-for="preset in presets"
        :key="preset.id"
        type="button"
        class="group rounded-xl border border-line-soft bg-canvas/40 p-2.5 text-left transition hover:border-brand hover:bg-brand-soft/40"
        @click="selectPreset(preset)"
      >
        <div class="flex items-center justify-between gap-2">
          <span class="text-xs font-semibold text-ink group-hover:text-brand-deep">
            {{ preset.name }}
          </span>
          <span class="rounded-full bg-white px-2 py-0.5 font-mono text-[10px] text-ink-muted ring-1 ring-line">
            {{ preset.turns?.length ?? 0 }} 轮
          </span>
        </div>
        <p class="mt-1 line-clamp-2 text-[11px] leading-relaxed text-ink-muted">
          {{ preset.summary }}
        </p>
        <p v-if="preset.pair_hint" class="mt-1 text-[10px] text-brand-deep/80">
          {{ preset.pair_hint }}
        </p>
      </button>
    </div>

    <!-- 一行 3 格紧凑治理控件 -->
    <div class="grid gap-2.5 sm:grid-cols-3">
      <div>
        <label class="mb-1 block text-[11px] font-medium text-ink-muted">能力域</label>
        <select
          class="input !py-1.5 text-xs"
          :value="mtDomain ?? ''"
          @change="emit('update:mtDomain', (($event.target as HTMLSelectElement).value || null) as MultiTurnDomain | null)"
        >
          <SelectButton />
          <option value="">未分类</option>
          <option v-for="opt in DOMAIN_OPTIONS" :key="opt.value" :value="opt.value">
            {{ opt.label }}
          </option>
        </select>
      </div>

      <div>
        <label class="mb-1 block text-[11px] font-medium text-ink-muted">双轨套件定位</label>
        <div class="grid grid-cols-2 gap-1 rounded-xl border border-line bg-white p-0.5 text-[11px]">
          <button
            type="button"
            class="rounded-lg py-1 font-medium transition"
            :class="
              suiteTrack === 'REGRESSION'
                ? 'bg-brand text-white'
                : 'text-ink-muted hover:text-ink'
            "
            @click="emit('update:suiteTrack', suiteTrack === 'REGRESSION' ? null : 'REGRESSION')"
          >
            回归守门
          </button>
          <button
            type="button"
            class="rounded-lg py-1 font-medium transition"
            :class="
              suiteTrack === 'CAPABILITY'
                ? 'bg-brand text-white'
                : 'text-ink-muted hover:text-ink'
            "
            @click="emit('update:suiteTrack', suiteTrack === 'CAPABILITY' ? null : 'CAPABILITY')"
          >
            能力爬坡
          </button>
        </div>
      </div>

      <div>
        <label class="mb-1 block text-[11px] font-medium text-ink-muted">成对设防（组号 + 极性）</label>
        <div class="flex items-center gap-1.5">
          <input
            type="text"
            class="input min-w-0 flex-1 !py-1.5 font-mono text-xs"
            :value="pairGroupId"
            placeholder="如 PAIR-01"
            @input="emit('update:pairGroupId', ($event.target as HTMLInputElement).value)"
          />
          <select
            class="input w-20 shrink-0 !py-1.5 text-xs"
            :value="pairPolarity ?? ''"
            @change="emit('update:pairPolarity', (($event.target as HTMLSelectElement).value || null) as PairPolarity | null)"
          >
            <SelectButton />
            <option value="">极性</option>
            <option value="POSITIVE">正向</option>
            <option value="NEGATIVE">反向</option>
          </select>
        </div>
      </div>
    </div>
  </div>
</template>
