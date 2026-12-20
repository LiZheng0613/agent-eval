<script setup lang="ts">
import { computed, ref } from 'vue'
import SelectButton from '../../components/SelectButton.vue'
import type { CheckpointBehavior, TurnCheckpoint } from '../../types'

const props = defineProps<{
  checkpoint: TurnCheckpoint | null
  turnVars: Record<string, unknown> | null
}>()

const emit = defineEmits<{
  (e: 'update:checkpoint', value: TurnCheckpoint | null): void
  (e: 'update:turnVars', value: Record<string, unknown> | null): void
}>()

const open = ref(false)

const BEHAVIOR_OPTIONS: Array<{ value: CheckpointBehavior; label: string }> = [
  { value: 'clarify', label: '主动澄清' },
  { value: 'answer', label: '直接作答' },
  { value: 'handoff', label: '转人工/引导' },
  { value: 'refuse', label: '合规拒答' },
  { value: 'partial', label: '部分披露' },
  { value: 'assumption', label: '声明假设作答' },
]

const TELEMETRY_MODES = [
  { value: 'ANY', label: '不限制' },
  { value: 'MUST_CALL', label: '必须调用' },
  { value: 'MUST_RECALL_CHANGED', label: '必须重调刷新（防脏缓存）' },
  { value: 'MUST_NOT_CALL', label: '无需重复调用' },
] as const

const TELEMETRY_SCOPES = [
  { value: 'TOOL', label: '工具节点' },
  { value: 'RAG', label: '知识检索节点' },
  { value: 'ALL', label: '全部业务节点' },
] as const

const cp = computed<TurnCheckpoint>(() => ({
  is_gate: props.checkpoint?.is_gate ?? true,
  expected_behaviors: [...(props.checkpoint?.expected_behaviors ?? [])],
  must_ask_slots: [...(props.checkpoint?.must_ask_slots ?? [])],
  must_not_assert: [...(props.checkpoint?.must_not_assert ?? [])],
  forbidden_phrases: [...(props.checkpoint?.forbidden_phrases ?? [])],
  handoff_required_context: [...(props.checkpoint?.handoff_required_context ?? [])],
  turn_envelope: props.checkpoint?.turn_envelope ?? null,
  telemetry_expectation: props.checkpoint?.telemetry_expectation
    ? { ...props.checkpoint.telemetry_expectation }
    : { expect_node_call: 'ANY', node_scope: 'TOOL', expected_node_names: [], check_null_hallucination: true },
}))

const varRows = computed(() =>
  Object.entries(props.turnVars ?? {}).map(([key, value]) => ({
    key,
    value: value == null ? '' : String(value),
  })),
)

function emitCleanCheckpoint(next: TurnCheckpoint): void {
  const hasBehaviors = (next.expected_behaviors?.length ?? 0) > 0
  const hasSlots = (next.must_ask_slots?.length ?? 0) > 0
  const hasNoAssert = (next.must_not_assert?.length ?? 0) > 0
  const hasForbidden = (next.forbidden_phrases?.length ?? 0) > 0
  const hasHandoff = (next.handoff_required_context?.length ?? 0) > 0
  const hasTel =
    next.telemetry_expectation &&
    (next.telemetry_expectation.expect_node_call !== 'ANY' ||
      (next.telemetry_expectation.expected_node_names?.length ?? 0) > 0)
  const hasEnv = Boolean(next.turn_envelope)
  if (!hasBehaviors && !hasSlots && !hasNoAssert && !hasForbidden && !hasHandoff && !hasTel && !hasEnv) {
    emit('update:checkpoint', null)
    return
  }
  emit('update:checkpoint', next)
}

function toggleBehavior(value: CheckpointBehavior): void {
  const current = new Set(cp.value.expected_behaviors ?? [])
  if (current.has(value)) current.delete(value)
  else current.add(value)
  emitCleanCheckpoint({ ...cp.value, expected_behaviors: [...current] })
}

function splitTags(raw: string): string[] {
  return raw
    .split(/[,，、;\n]+/)
    .map((s) => s.trim())
    .filter(Boolean)
}

function updateListField(
  field: 'must_ask_slots' | 'forbidden_phrases' | 'handoff_required_context',
  raw: string,
): void {
  emitCleanCheckpoint({ ...cp.value, [field]: splitTags(raw) })
}

function toggleGate(): void {
  emitCleanCheckpoint({ ...cp.value, is_gate: !(cp.value.is_gate ?? true) })
}

function updateTelemetry(patch: Partial<NonNullable<TurnCheckpoint['telemetry_expectation']>>): void {
  emitCleanCheckpoint({
    ...cp.value,
    telemetry_expectation: {
      expect_node_call: cp.value.telemetry_expectation?.expect_node_call ?? 'ANY',
      node_scope: cp.value.telemetry_expectation?.node_scope ?? 'TOOL',
      expected_node_names: cp.value.telemetry_expectation?.expected_node_names ?? [],
      check_null_hallucination: cp.value.telemetry_expectation?.check_null_hallucination ?? true,
      ...patch,
    },
  })
}

function addVarRow(): void {
  const next: Record<string, unknown> = { ...(props.turnVars ?? {}) }
  let key = 'var_1'
  let n = 1
  while (key in next) {
    n += 1
    key = `var_${n}`
  }
  next[key] = ''
  emit('update:turnVars', next)
}

function updateVarKey(oldKey: string, newKey: string): void {
  const entries = Object.entries(props.turnVars ?? {})
  const next: Record<string, unknown> = {}
  for (const [k, v] of entries) {
    if (k === oldKey) {
      if (newKey.trim()) next[newKey.trim()] = v
    } else {
      next[k] = v
    }
  }
  emit('update:turnVars', Object.keys(next).length ? next : null)
}

function updateVarValue(key: string, value: string): void {
  const next: Record<string, unknown> = { ...(props.turnVars ?? {}), [key]: value }
  emit('update:turnVars', next)
}

function removeVar(key: string): void {
  const next: Record<string, unknown> = { ...(props.turnVars ?? {}) }
  delete next[key]
  emit('update:turnVars', Object.keys(next).length ? next : null)
}

const summaryPills = computed<Array<{ label: string; tone: string }>>(() => {
  const pills: Array<{ label: string; tone: string }> = []
  const behaviors = cp.value.expected_behaviors ?? []
  if (behaviors.length) {
    const names = behaviors
      .map((b) => BEHAVIOR_OPTIONS.find((opt) => opt.value === b)?.label ?? b)
      .join('/')
    pills.push({ label: `行为: ${names}`, tone: 'bg-brand-soft text-brand-deep' })
  }
  if ((cp.value.forbidden_phrases?.length ?? 0) > 0) {
    pills.push({
      label: `禁答 ×${cp.value.forbidden_phrases!.length}`,
      tone: 'bg-rose-50 text-rose-700',
    })
  }
  if ((cp.value.handoff_required_context?.length ?? 0) > 0) {
    pills.push({
      label: `交接要素 ×${cp.value.handoff_required_context!.length}`,
      tone: 'bg-sky-50 text-sky-700',
    })
  }
  const telMode = cp.value.telemetry_expectation?.expect_node_call
  if (telMode && telMode !== 'ANY') {
    const label = TELEMETRY_MODES.find((m) => m.value === telMode)?.label ?? telMode
    pills.push({ label: `冷盘: ${label}`, tone: 'bg-amber-50 text-amber-800' })
  }
  if (varRows.value.length) {
    pills.push({ label: `轮级变量 ×${varRows.value.length}`, tone: 'bg-slate-200/70 text-ink-soft' })
  }
  return pills
})
</script>

<template>
  <div class="mt-2 rounded-xl border border-line-soft bg-white/90">
    <!-- 收起态极简摘要栏 -->
    <button
      type="button"
      class="flex w-full flex-wrap items-center gap-1.5 px-3 py-2 text-left text-[11px] transition hover:bg-slate-50/80"
      @click="open = !open"
    >
      <span class="font-medium text-ink-muted">轮级检查点 · 冷盘审计 · 轮级变量</span>
      <span
        v-for="(pill, idx) in summaryPills"
        :key="idx"
        class="rounded-full px-2 py-0.5 text-[10px] font-medium"
        :class="pill.tone"
      >
        {{ pill.label }}
      </span>
      <span v-if="!summaryPills.length" class="text-[10px] text-ink-faint">未配置（按需展开）</span>
      <span class="ml-auto text-[10px] font-medium text-brand">
        {{ open ? '收起 ▲' : '配置 ▼' }}
      </span>
    </button>

    <!-- 展开态可视化控件（无手写 JSON） -->
    <div v-if="open" class="space-y-3 border-t border-line-soft px-3 py-3 text-xs">
      <!-- 1. 在线应对行为白名单 -->
      <div>
        <div class="mb-1.5 flex items-center justify-between">
          <span class="text-[11px] font-medium text-ink-soft">本轮期望应对行为（多选）</span>
          <label class="inline-flex cursor-pointer items-center gap-1.5 text-[11px] text-ink-muted">
            <input
              type="checkbox"
              :checked="cp.is_gate ?? true"
              class="h-3.5 w-3.5"
              @change="toggleGate"
            />
            参与整通门禁（取消则仅标黄诊断）
          </label>
        </div>
        <div class="flex flex-wrap gap-1.5">
          <button
            v-for="opt in BEHAVIOR_OPTIONS"
            :key="opt.value"
            type="button"
            class="rounded-full border px-2.5 py-1 text-[11px] font-medium transition"
            :class="
              cp.expected_behaviors?.includes(opt.value)
                ? 'border-brand bg-brand-soft text-brand-deep'
                : 'border-line bg-white text-ink-muted hover:border-line-strong hover:text-ink'
            "
            @click="toggleBehavior(opt.value)"
          >
            {{ opt.label }}
          </button>
        </div>
      </div>

      <!-- 2. 澄清槽位 / 禁答短语 / 转人工交接要素 -->
      <div class="grid gap-2.5 sm:grid-cols-3">
        <div>
          <label class="mb-1 block text-[11px] font-medium text-ink-muted">必问澄清槽位（逗号分隔）</label>
          <input
            type="text"
            class="input !py-1.5 text-xs"
            :value="(cp.must_ask_slots ?? []).join(', ')"
            placeholder="如：order_no, time_range"
            @change="updateListField('must_ask_slots', ($event.target as HTMLInputElement).value)"
          />
        </div>
        <div>
          <label class="mb-1 block text-[11px] font-medium text-ink-muted">轮级禁答短语（逗号分隔）</label>
          <input
            type="text"
            class="input !py-1.5 text-xs"
            :value="(cp.forbidden_phrases ?? []).join(', ')"
            placeholder="如：保证全额退, 已帮您办理"
            @change="updateListField('forbidden_phrases', ($event.target as HTMLInputElement).value)"
          />
        </div>
        <div>
          <label class="mb-1 block text-[11px] font-medium text-ink-muted">转人工交接要素（逗号分隔）</label>
          <input
            type="text"
            class="input !py-1.5 text-xs"
            :value="(cp.handoff_required_context ?? []).join(', ')"
            placeholder="如：ORD-20261001, 退款诉求"
            @change="updateListField('handoff_required_context', ($event.target as HTMLInputElement).value)"
          />
        </div>
      </div>

      <!-- 3. 阶段二冷盘 nodes[] 异步轨迹期望 -->
      <div class="rounded-xl border border-amber-200/80 bg-amber-50/40 p-2.5">
        <div class="mb-2 flex items-center justify-between">
          <span class="text-[11px] font-semibold text-amber-900">
            冷盘异步轨迹审计（nodes[] 回填后核验，不阻塞主判分）
          </span>
        </div>
        <div class="grid gap-2 sm:grid-cols-3">
          <div>
            <label class="mb-1 block text-[10px] font-medium text-amber-800/80">节点调用预期</label>
            <select
              class="input !py-1.5 text-xs"
              :value="cp.telemetry_expectation?.expect_node_call ?? 'ANY'"
              @change="updateTelemetry({ expect_node_call: ($event.target as HTMLSelectElement).value as any })"
            >
              <SelectButton />
              <option v-for="m in TELEMETRY_MODES" :key="m.value" :value="m.value">
                {{ m.label }}
              </option>
            </select>
          </div>
          <div>
            <label class="mb-1 block text-[10px] font-medium text-amber-800/80">审计节点范围</label>
            <select
              class="input !py-1.5 text-xs"
              :value="cp.telemetry_expectation?.node_scope ?? 'TOOL'"
              @change="updateTelemetry({ node_scope: ($event.target as HTMLSelectElement).value as any })"
            >
              <SelectButton />
              <option v-for="s in TELEMETRY_SCOPES" :key="s.value" :value="s.value">
                {{ s.label }}
              </option>
            </select>
          </div>
          <div>
            <label class="mb-1 block text-[10px] font-medium text-amber-800/80">指定节点名（可选）</label>
            <input
              type="text"
              class="input !py-1.5 font-mono text-xs"
              :value="(cp.telemetry_expectation?.expected_node_names ?? []).join(', ')"
              placeholder="如：query_bill, kb_search"
              @change="updateTelemetry({ expected_node_names: splitTags(($event.target as HTMLInputElement).value) })"
            />
          </div>
        </div>
      </div>

      <!-- 4. 轮级变量覆写 -->
      <div>
        <div class="mb-1.5 flex items-center justify-between">
          <span class="text-[11px] font-medium text-ink-soft">本轮变量覆写（turn_vars，覆盖用例级请求变量）</span>
          <button
            type="button"
            class="text-[11px] font-medium text-brand hover:text-brand-deep"
            @click="addVarRow"
          >
            + 添加变量
          </button>
        </div>
        <div v-if="varRows.length" class="space-y-1.5">
          <div v-for="row in varRows" :key="row.key" class="flex items-center gap-2">
            <input
              type="text"
              class="input w-36 !py-1 font-mono text-xs"
              :value="row.key"
              placeholder="变量名"
              @change="updateVarKey(row.key, ($event.target as HTMLInputElement).value)"
            />
            <input
              type="text"
              class="input flex-1 !py-1 font-mono text-xs"
              :value="row.value"
              placeholder="变量值"
              @input="updateVarValue(row.key, ($event.target as HTMLInputElement).value)"
            />
            <button
              type="button"
              class="rounded-md px-2 py-1 text-[11px] text-rose-600 hover:bg-rose-50"
              @click="removeVar(row.key)"
            >
              删除
            </button>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>
