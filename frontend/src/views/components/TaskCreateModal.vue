<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import { api } from '../../api'
import BaseModal from '../../components/BaseModal.vue'
import EmptyState from '../../components/EmptyState.vue'
import ScheduleField from '../../components/ScheduleField.vue'
import type { BatchTask, Environment, TestCase } from '../../types'
import { errorMessage } from '../../utils/errors'
import { fetchAllPages } from '../../utils/pagination'
import { caseTypeLabel } from '../../utils/format'
import { matchesAnyKeyword } from '../../utils/search'
import {
  defaultSchedule,
  normalizeSchedule,
  schedulePayload,
  scheduleSummary,
  scheduleValidationError,
  toDatetimeLocal,
} from '../../utils/schedule'
import { useToastStore } from '../../stores/toast'
import SelectButton from '../../components/SelectButton.vue'
import { usePermissions } from '../../composables/usePermissions'

const props = defineProps<{
  modelValue: boolean
  /** 复制模式的源任务：界面与新建一致，所有配置从源任务带入 */
  copyFrom?: BatchTask | null
}>()
const emit = defineEmits<{
  (e: 'update:modelValue', value: boolean): void
  (e: 'created', task: BatchTask): void
}>()

const { canInProject } = usePermissions()
const toast = useToastStore()

const cases = ref<TestCase[]>([])
const environments = ref<Environment[]>([])
const loadingOptions = ref(false)
const creating = ref(false)
const caseKeyword = ref('')

const form = reactive({
  name: '',
  description: '',
  environment_id: null as number | null,
  concurrency: 3,
  qps_limit: 5,
  retry_on_error: true,
  max_error_retries: 2,
  retry_backoff_seconds: 3,
  enable_self_check: false,
  case_scope: 'SELECTED' as 'SELECTED' | 'ALL_ACTIVE',
  case_ids: [] as number[],
  auto_start: true,
  schedule: defaultSchedule(),
})

const activeCaseCount = computed(
  () => cases.value.filter((item) => item.status === 'ACTIVE').length,
)

const modalTitle = computed(() => (props.copyFrom ? '复制批量任务' : '新建批量任务'))
const modalSubtitle = computed(() =>
  props.copyFrom
    ? `基于「${props.copyFrom.name}」创建副本：用例范围与执行参数已带入，可按需调整`
    : '选择用例与执行方式（立即 / 指定时间 / 每天 / 每周），并设置并发、限速与失败重试策略',
)

const scopeCount = computed(() =>
  form.case_scope === 'ALL_ACTIVE' ? activeCaseCount.value : form.case_ids.length,
)

const filteredCases = computed(() =>
  cases.value.filter((item) =>
    matchesAnyKeyword(caseKeyword.value, [
      item.code,
      item.name,
      item.description,
      item.owner,
      ...(item.tags ?? []),
    ]),
  ),
)

const filteredActiveCount = computed(
  () => filteredCases.value.filter((item) => item.status === 'ACTIVE').length,
)

const selectedCaseIdSet = computed(() => new Set(form.case_ids))

async function loadAllCases(): Promise<TestCase[]> {
  return fetchAllPages((page) => api.cases.list({ page_size: 200, page }), 200)
}

let optionsSeq = 0

async function loadOptions(): Promise<void> {
  const seq = ++optionsSeq
  loadingOptions.value = true
  try {
    const [allCases, envPage] = await Promise.all([
      loadAllCases(),
      canInProject('environment:read')
        ? api.environments.list({ page_size: 200 }).catch(() => ({ items: [] as Environment[] }))
        : Promise.resolve({ items: [] as Environment[] }),
    ])
    if (seq !== optionsSeq) return
    cases.value = allCases
    const activeEnvs = envPage.items.filter((env) => env.is_active)
    environments.value = activeEnvs
    // 复制模式：源任务绑定的环境若已停用或删除，清空环境绑定避免 422
    if (
      form.environment_id !== null &&
      !activeEnvs.some((env) => env.id === form.environment_id)
    ) {
      form.environment_id = null
      toast.info('源任务绑定的环境已停用或删除，已恢复为「沿用各用例自身绑定」')
    }
    // 复制模式：源任务带入的用例可能已被停用或删除，
    // 选项加载完成后立即清理，避免提交时整单失败。
    if (props.copyFrom && form.case_scope === 'SELECTED') {
      const activeIds = new Set(
        cases.value.filter((item) => item.status === 'ACTIVE').map((item) => item.id),
      )
      const before = form.case_ids.length
      form.case_ids = form.case_ids.filter((id) => activeIds.has(id))
      const removed = before - form.case_ids.length
      if (removed > 0) {
        toast.info(`已自动移除 ${removed} 条停用或已删除的用例`)
      }
    }
  } catch (exc) {
    if (seq === optionsSeq) toast.error(errorMessage(exc))
  } finally {
    if (seq === optionsSeq) loadingOptions.value = false
  }
}

const selectedMultiTurnCount = computed(() => {
  if (form.case_scope === 'ALL_ACTIVE') {
    return cases.value.filter(
      (item) => item.status === 'ACTIVE' && item.case_type !== 'SINGLE',
    ).length
  }
  const picked = new Set(form.case_ids)
  return cases.value.filter(
    (item) => picked.has(item.id) && item.case_type !== 'SINGLE',
  ).length
})

function suggestCopyName(name: string): string {
  const suffix = '-副本'
  const base = (name || '').trim() || '批量任务'
  return base.length + suffix.length > 200 ? `${base.slice(0, 200 - suffix.length)}${suffix}` : `${base}${suffix}`
}

function resetForm(): void {
  const source = props.copyFrom
  if (source) {
    // 复制：名称默认加 -副本，其余配置与源任务完全一致。
    form.name = suggestCopyName(source.name)
    form.description = source.description ?? ''
    form.environment_id = source.environment_id ?? null
    form.concurrency = source.concurrency ?? 3
    form.qps_limit = source.qps_limit ?? 5
    form.retry_on_error = source.retry_on_error ?? source.retry_on_env_error ?? true
    form.max_error_retries = source.max_error_retries ?? source.max_env_retries ?? 2
    form.retry_backoff_seconds = source.retry_backoff_seconds ?? 3
    form.enable_self_check = source.enable_self_check ?? false
    form.case_scope = 'SELECTED'
    form.case_ids = Array.isArray(source.case_ids) ? [...source.case_ids] : []
    form.auto_start = true
    const sourceType =
      source.task_role === 'RUN' && source.schedule_type !== 'IMMEDIATE'
        ? 'IMMEDIATE'
        : (source.schedule_type ?? 'IMMEDIATE')
    const copiedMoment = source.scheduled_at ? new Date(source.scheduled_at) : null
    const copiedAt =
      copiedMoment &&
      !Number.isNaN(copiedMoment.getTime()) &&
      copiedMoment.getTime() > Date.now()
        ? toDatetimeLocal(copiedMoment)
        : defaultSchedule().scheduledAt
    form.schedule = normalizeSchedule({
      type: sourceType,
      scheduledAt: copiedAt,
      time: source.schedule_time || '09:00',
      weekdays: (source.schedule_weekdays ?? []).slice(),
      repeatRounds: source.repeat_rounds ?? 1,
    })
    caseKeyword.value = ''
    return
  }
  const stamp = new Date()
  form.name = `回归任务 ${stamp.getMonth() + 1}/${stamp.getDate()} ${String(stamp.getHours()).padStart(2, '0')}:${String(stamp.getMinutes()).padStart(2, '0')}`
  form.description = ''
  form.environment_id = null
  form.concurrency = 3
  form.qps_limit = 5
  form.retry_on_error = true
  form.max_error_retries = 2
  form.retry_backoff_seconds = 3
  form.enable_self_check = false
  form.case_scope = 'SELECTED'
  form.case_ids = []
  form.auto_start = true
  form.schedule = defaultSchedule()
  caseKeyword.value = ''
}

function close(): void {
  emit('update:modelValue', false)
}

function toggleCase(item: TestCase): void {
  if (item.status !== 'ACTIVE') return
  const index = form.case_ids.indexOf(item.id)
  if (index >= 0) form.case_ids.splice(index, 1)
  else form.case_ids.push(item.id)
}

function selectAllFiltered(): void {
  const ids = filteredCases.value
    .filter((item) => item.status === 'ACTIVE')
    .map((item) => item.id)
  form.case_ids = Array.from(new Set([...form.case_ids, ...ids]))
}

function clearSelected(): void {
  form.case_ids = []
}

async function submitCreate(): Promise<void> {
  if (!form.name.trim()) {
    toast.error('请填写任务名称')
    return
  }
  if (form.case_scope === 'SELECTED' && form.case_ids.length === 0) {
    toast.error('请至少选择一个用例，或切换为「全部启用用例」')
    return
  }
  if (form.case_scope === 'ALL_ACTIVE' && activeCaseCount.value === 0) {
    toast.error('用例库中没有启用用例，无法批量执行')
    return
  }
  const scheduleError = scheduleValidationError(form.schedule)
  if (scheduleError) {
    toast.error(scheduleError)
    return
  }
  creating.value = true
  try {
    const schedule = normalizeSchedule(form.schedule)
    const created = await api.tasks.create({
      name: form.name.trim(),
      description: form.description.trim() || null,
      environment_id: form.environment_id,
      case_scope: form.case_scope,
      case_ids: form.case_scope === 'SELECTED' ? [...form.case_ids] : [],
      concurrency: form.concurrency,
      qps_limit: form.qps_limit,
      retry_on_env_error: form.retry_on_error,
      max_env_retries: form.max_error_retries,
      retry_on_error: form.retry_on_error,
      max_error_retries: form.max_error_retries,
      retry_backoff_seconds: form.retry_backoff_seconds,
      enable_self_check: form.enable_self_check,
      ...schedulePayload(schedule),
      repeat_rounds: schedule.repeatRounds,
      auto_start: form.schedule.type === 'IMMEDIATE' && form.auto_start,
    })
    const scheduled = created.schedule_type !== 'IMMEDIATE'
    const rounds = created.repeat_rounds > 1 ? ` · 连续 ${created.repeat_rounds} 轮` : ''
    toast.success(
      scheduled
        ? `定时任务 ${created.code} 已登记：${scheduleSummary(schedule)}`
        : `任务 ${created.code} 已创建，共 ${created.total_cases} 条用例${rounds}`,
    )
    close()
    emit('created', created)
  } catch (exc) {
    toast.error(errorMessage(exc))
  } finally {
    creating.value = false
  }
}

watch(
  () => props.modelValue,
  (open) => {
    if (!open) return
    resetForm()
    void loadOptions()
  },
)
</script>

<template>
  <BaseModal
    :model-value="modelValue"
    :title="modalTitle"
    :subtitle="modalSubtitle"
    width="xl"
    @update:model-value="emit('update:modelValue', $event)"
  >
    <div class="grid gap-5 lg:grid-cols-[minmax(0,1fr)_clamp(260px,30%,340px)]">
      <div class="space-y-4">
        <div class="grid gap-3 sm:grid-cols-2">
          <div>
            <label class="label">任务名称</label>
            <input v-model="form.name" class="input" placeholder="例如：账单回归 2026-11" />
          </div>
          <div>
            <label class="label">执行环境</label>
            <select v-model="form.environment_id" class="input">
              <SelectButton />
              <option :value="null">不绑定环境（使用用例配置）</option>
              <option v-for="env in environments" :key="env.id" :value="env.id">
                {{ env.name }}（{{ env.code }}）
              </option>
            </select>
          </div>
        </div>
        <div>
          <label class="label">任务描述</label>
          <textarea v-model="form.description" class="input" rows="2" placeholder="可选，用于标记本次回归目的" />
        </div>
        <ScheduleField v-model="form.schedule" :disabled="creating" />
        <div
          v-if="selectedMultiTurnCount > 0 && (form.schedule.repeatRounds ?? 1) === 1"
          class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-brand-edge bg-brand-soft/65 px-3 py-2 text-[11px] text-brand-deep"
        >
          <span>
            已包含 <b>{{ selectedMultiTurnCount }}</b> 条多轮用例：多轮对话波动较高，建议开启 3 轮采样以评估
            <code class="font-mono font-semibold">pass^3</code> 上线稳定性。
          </span>
          <button
            type="button"
            class="shrink-0 rounded-lg bg-brand px-2.5 py-1 text-[11px] font-medium text-white transition hover:bg-brand-deep"
            @click="form.schedule = { ...form.schedule, repeatRounds: 3 }"
          >
            一键设为 3 轮
          </button>
        </div>
        <div class="grid gap-3 sm:grid-cols-2">
          <div>
            <label class="label">并发数</label>
            <input v-model.number="form.concurrency" class="input" type="number" min="1" max="200" />
            <p v-if="Number(form.concurrency) > 20" class="mt-1 text-[11px] text-amber-600">
              已超过 20：实际并发仍受目标环境并发与项目并发约束，请确认对端系统容量。
            </p>
          </div>
          <div>
            <label class="label">QPS 上限</label>
            <input v-model.number="form.qps_limit" class="input" type="number" min="0.1" max="100" step="0.5" />
          </div>
        </div>
        <div class="space-y-3 rounded-xl border border-slate-200 bg-slate-50 p-3">
          <label class="flex items-start gap-2 text-sm text-slate-700">
            <input
              v-model="form.retry_on_error"
              type="checkbox"
              class="mt-0.5 h-4 w-4 rounded-sm border-slate-300 bg-white"
            />
            <span>
              异常失败自动重试
              <span class="block text-[11px] text-slate-500">
                仅重试环境故障、模型调用/裁决异常等执行异常；规则判定失败、轮次超限、配置或模板错误不会重试。
              </span>
            </span>
          </label>
          <div
            class="grid gap-3 sm:grid-cols-2"
            :class="form.retry_on_error ? '' : 'pointer-events-none opacity-40'"
          >
            <div>
              <label class="label">最大重试次数</label>
              <input
                v-model.number="form.max_error_retries"
                class="input"
                type="number"
                min="0"
                max="10"
                :disabled="!form.retry_on_error"
              />
            </div>
            <div>
              <label class="label">基础退避（秒）</label>
              <input
                v-model.number="form.retry_backoff_seconds"
                class="input"
                type="number"
                min="0"
                max="60"
                step="0.5"
                :disabled="!form.retry_on_error"
              />
            </div>
          </div>
          <p class="text-[11px] text-slate-500">
            第 n 次重试前等待 = 基础退避 × 2^(n-1)，重试同样受并发数与 QPS 限制，终止会立即生效。
          </p>
        </div>
        <label class="flex items-start gap-2 text-sm text-slate-700">
          <input
            v-model="form.enable_self_check"
            type="checkbox"
            class="mt-0.5 h-4 w-4 rounded-sm border-slate-300 bg-white"
          />
          <span>
            失败追问自检
            <span class="block text-[11px] text-slate-500">
              LLM 裁决判失败的用例，会在同一会话内追加一轮追问，让 Agent
              自查错误原因并留存自检结论；通过、异常与被终止的用例不受影响。
            </span>
          </span>
        </label>
        <label
          v-if="form.schedule.type === 'IMMEDIATE'"
          class="flex items-center gap-2 text-sm text-slate-700"
        >
          <input v-model="form.auto_start" type="checkbox" class="h-4 w-4 rounded-sm border-slate-300 bg-white" />
          创建后立即启动
        </label>
      </div>

      <div class="flex min-h-0 flex-col overflow-hidden rounded-xl border border-slate-200 bg-slate-50/80">
        <div class="space-y-2 border-b border-slate-200 p-3">
          <div class="flex items-center justify-between">
            <span class="text-xs font-medium text-slate-700">执行范围</span>
            <span class="text-[11px] text-slate-500">
              本次 {{ scopeCount }} 条 / 库内启用 {{ activeCaseCount }} 条
            </span>
          </div>
          <label
            class="flex cursor-pointer items-start gap-2 rounded-lg border p-2 transition"
            :class="
              form.case_scope === 'SELECTED'
                ? 'border-indigo-200 bg-indigo-50'
                : 'border-slate-200 hover:bg-slate-100/70'
            "
          >
            <input
              v-model="form.case_scope"
              type="radio"
              value="SELECTED"
              class="mt-0.5 h-4 w-4 border-slate-300 bg-white"
            />
            <span class="min-w-0 text-xs text-slate-800">
              已选用例（{{ form.case_ids.length }} 条）
              <span class="block text-[10px] text-slate-600">下方逐条勾选后执行。</span>
            </span>
          </label>
          <label
            class="flex cursor-pointer items-start gap-2 rounded-lg border p-2 transition"
            :class="
              form.case_scope === 'ALL_ACTIVE'
                ? 'border-indigo-200 bg-indigo-50'
                : 'border-slate-200 hover:bg-slate-100/70'
            "
          >
            <input
              v-model="form.case_scope"
              type="radio"
              value="ALL_ACTIVE"
              class="mt-0.5 h-4 w-4 border-slate-300 bg-white"
            />
            <span class="min-w-0 text-xs text-slate-800">
              全部启用用例（{{ activeCaseCount }} 条，跨分页）
              <span class="block text-[10px] text-slate-600">
                自动执行用例库全部启用用例，不受勾选与分页限制。
              </span>
            </span>
          </label>
          <template v-if="form.case_scope === 'SELECTED'">
            <input v-model="caseKeyword" class="input !py-1.5 text-xs" placeholder="搜索编号 / 名称 / 描述 / 标签 / 责任人（分号分隔多词）" />
            <div class="flex gap-2">
              <button class="btn-ghost btn-xs" @click="selectAllFiltered">
                全选筛选结果（{{ filteredActiveCount }}）
              </button>
              <button class="btn-ghost btn-xs" @click="clearSelected">清空</button>
            </div>
          </template>
        </div>
        <div class="relative min-h-0 lg:flex-1">
          <div
            class="max-h-[320px] overflow-y-auto p-2 lg:absolute lg:inset-0 lg:max-h-none"
            :class="form.case_scope === 'ALL_ACTIVE' ? 'pointer-events-none opacity-40' : ''"
          >
            <div v-if="loadingOptions" class="px-3 py-6 text-center text-xs text-slate-500">
              正在加载用例…
            </div>
            <label
              v-for="item in filteredCases"
              :key="item.id"
              class="flex cursor-pointer items-start gap-2 rounded-lg px-2 py-2 transition hover:bg-slate-100"
            >
              <input
                type="checkbox"
                class="mt-0.5 h-4 w-4 rounded-sm border-slate-300 bg-white"
                :checked="selectedCaseIdSet.has(item.id)"
                :disabled="item.status !== 'ACTIVE'"
                :title="item.status === 'ACTIVE' ? '选择该用例' : '仅启用用例可批量执行'"
                @change="toggleCase(item)"
              />
              <span class="min-w-0">
                <span class="block truncate font-mono text-[11px] text-slate-700">{{ item.code }}</span>
                <span class="block truncate text-[11px] text-slate-600">{{ item.name }}</span>
                <span class="mt-0.5 inline-flex items-center gap-1 text-[10px] text-slate-500">
                  {{ caseTypeLabel(item.case_type) }} · v{{ item.current_version }}
                </span>
              </span>
            </label>
            <EmptyState v-if="!loadingOptions && filteredCases.length === 0" compact title="没有匹配的用例" />
          </div>
        </div>
      </div>
    </div>

    <template #footer>
      <button class="btn-ghost" @click="close">取消</button>
      <button class="btn-primary" :disabled="creating || loadingOptions" @click="submitCreate">
        {{
          creating
            ? '创建中…'
            : loadingOptions
              ? '加载选项中…'
              : form.schedule.type === 'IMMEDIATE'
                ? form.auto_start
                  ? `创建并执行（${scopeCount} 条）`
                  : `创建任务（${scopeCount} 条）`
                : `创建定时任务（${scopeCount} 条）`
        }}
      </button>
    </template>
  </BaseModal>
</template>
