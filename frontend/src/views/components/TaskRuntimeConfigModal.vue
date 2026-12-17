<script setup lang="ts">
import { reactive, ref, watch } from 'vue'
import BaseModal from '../../components/BaseModal.vue'
import { api } from '../../api'
import { errorMessage } from '../../utils/errors'
import { useToastStore } from '../../stores/toast'
import type { BatchTask } from '../../types'

const props = defineProps<{
  modelValue: boolean
  task: BatchTask | null
}>()

const emit = defineEmits<{
  (e: 'update:modelValue', value: boolean): void
  (e: 'updated', task: BatchTask): void
}>()

const toast = useToastStore()
const saving = ref(false)
const form = reactive({
  concurrency: 3,
  qps_limit: 5,
  retry_on_error: true,
  max_error_retries: 2,
  retry_backoff_seconds: 3,
  enable_self_check: false,
})

function reset(): void {
  const task = props.task
  form.concurrency = task?.concurrency ?? 3
  form.qps_limit = task?.qps_limit ?? 5
  form.retry_on_error = task?.retry_on_error ?? task?.retry_on_env_error ?? true
  form.max_error_retries = task?.max_error_retries ?? task?.max_env_retries ?? 2
  form.retry_backoff_seconds = task?.retry_backoff_seconds ?? 3
  form.enable_self_check = task?.enable_self_check ?? false
}

watch(
  () => [props.modelValue, props.task?.id],
  ([open]) => {
    if (open) reset()
  },
  { immediate: true },
)

async function save(): Promise<void> {
  if (!props.task) return
  const concurrency = Number(form.concurrency)
  const qps = Number(form.qps_limit)
  if (!Number.isInteger(concurrency) || concurrency < 1 || concurrency > 200) {
    toast.error('并发数需为 1–200 的整数')
    return
  }
  if (!Number.isFinite(qps) || qps < 0.1 || qps > 100) {
    toast.error('QPS 上限需在 0.1–100 之间')
    return
  }
  const payload: {
    concurrency: number
    qps_limit: number
    retry_on_error: boolean
    max_error_retries?: number
    retry_backoff_seconds?: number
    enable_self_check: boolean
  } = {
    concurrency,
    qps_limit: qps,
    retry_on_error: Boolean(form.retry_on_error),
    enable_self_check: Boolean(form.enable_self_check),
  }
  if (form.retry_on_error) {
    const retries = Number(form.max_error_retries)
    const backoff = Number(form.retry_backoff_seconds)
    if (!Number.isInteger(retries) || retries < 0 || retries > 10) {
      toast.error('最大重试次数需为 0–10 的整数')
      return
    }
    if (!Number.isFinite(backoff) || backoff < 0 || backoff > 60) {
      toast.error('基础退避时间需在 0–60 秒之间')
      return
    }
    payload.max_error_retries = retries
    payload.retry_backoff_seconds = backoff
  }
  saving.value = true
  try {
    const updated = await api.tasks.updateRuntime(props.task.id, payload)
    emit('updated', updated)
    emit('update:modelValue', false)
    toast.success('运行态配置已更新，下一轮/下一次尝试生效')
  } catch (error) {
    toast.error(errorMessage(error))
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <BaseModal
    :model-value="modelValue"
    title="运行态调整"
    :subtitle="task ? `${task.code} · ${task.name}` : ''"
    width="md"
    @update:model-value="emit('update:modelValue', $event)"
  >
    <div class="space-y-4">
      <p class="rounded-lg border border-sky-100 bg-sky-50 px-3 py-2 text-xs leading-5 text-sky-800">
        修改后由调度器在下次轮询自动读取：并发/QPS 对后续启动的用例生效，重试次数与自检开关对下一次尝试生效；正在执行的用例不会被中断。
      </p>

      <div class="grid gap-4 sm:grid-cols-2">
        <label class="block">
          <span class="label">并发数</span>
          <input v-model.number="form.concurrency" class="input" type="number" min="1" max="200" />
          <span class="mt-1 block text-[11px] text-slate-500">同时执行的用例数，1–200（实际受环境/项目并发兜底）</span>
          <span v-if="Number(form.concurrency) > 20" class="mt-1 block text-[11px] text-amber-600">
            已超过 20：请确认目标环境容量，受环境并发与项目并发约束。
          </span>
        </label>
        <label class="block">
          <span class="label">QPS 上限</span>
          <input v-model.number="form.qps_limit" class="input" type="number" min="0.1" max="100" step="0.5" />
          <span class="mt-1 block text-[11px] text-slate-500">任务整体请求速率，0.1–100</span>
        </label>
      </div>

      <div class="rounded-xl border border-slate-200 p-3">
        <label class="flex items-center justify-between gap-3">
          <span>
            <span class="text-sm font-medium text-slate-800">失败自动重试</span>
            <span class="mt-0.5 block text-[11px] text-slate-500">
              仅重试环境故障、模型调用/裁决异常；业务失败不重试
            </span>
          </span>
          <input v-model="form.retry_on_error" type="checkbox" class="h-4 w-4 accent-indigo-600" />
        </label>
        <div class="mt-3 grid gap-3 sm:grid-cols-2" :class="form.retry_on_error ? '' : 'pointer-events-none opacity-40'">
          <label class="block">
            <span class="label">最大重试次数</span>
            <input
              v-model.number="form.max_error_retries"
              class="input"
              type="number"
              min="0"
              max="10"
              :disabled="!form.retry_on_error"
            />
          </label>
          <label class="block">
            <span class="label">基础退避（秒）</span>
            <input
              v-model.number="form.retry_backoff_seconds"
              class="input"
              type="number"
              min="0"
              max="60"
              step="0.5"
              :disabled="!form.retry_on_error"
            />
          </label>
        </div>
      </div>

      <label class="flex items-center justify-between gap-3 rounded-xl border border-slate-200 px-3 py-3">
        <span>
          <span class="text-sm font-medium text-slate-800">失败追问自检</span>
          <span class="mt-0.5 block text-[11px] text-slate-500">
            LLM 裁决失败时在同一会话追问被测 Agent 自检
          </span>
        </span>
        <input v-model="form.enable_self_check" type="checkbox" class="h-4 w-4 accent-indigo-600" />
      </label>
    </div>

    <template #footer>
      <button class="btn-ghost" @click="emit('update:modelValue', false)">取消</button>
      <button class="btn-primary" :disabled="saving" @click="save">
        {{ saving ? '保存中…' : '保存并生效' }}
      </button>
    </template>
  </BaseModal>
</template>
