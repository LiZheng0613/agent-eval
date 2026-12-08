<script setup lang="ts">
import { computed, ref } from 'vue'
import TemplateVariableTips from '../../components/TemplateVariableTips.vue'
import type { ExtractRule, PreHookStep } from '../../types'
import {
  createPreHookStep,
  movePreHookStep,
  normalizePreHookSteps,
  preHookVariableKeys,
  togglePreHookStep,
} from '../../utils/authPipeline'
import { buildEnvTemplateGroups } from '../../utils/templateVariables'
import SelectButton from '../../components/SelectButton.vue'

const props = defineProps<{
  modelValue: PreHookStep[]
  envVarKeys?: string[]
  disabled?: boolean
}>()

const pipelineTipGroups = computed(() =>
  buildEnvTemplateGroups({
    mode: 'prehook',
    envVarKeys: props.envVarKeys ?? [],
    prehookVarKeys: preHookVariableKeys(props.modelValue),
  }),
)

const emit = defineEmits<{
  (e: 'update:modelValue', value: PreHookStep[]): void
}>()

const jsonDrafts = ref<Record<string, string>>({})
const jsonError = ref<Record<string, string>>({})

function pruneDrafts(steps: PreHookStep[]): void {
  const live = new Set(
    steps.map((step) => String(step.step_id ?? '').trim()).filter((stepId) => Boolean(stepId)),
  )
  const keep = (drafts: Record<string, string>): Record<string, string> => {
    const next: Record<string, string> = {}
    for (const [key, value] of Object.entries(drafts)) {
      const separator = key.lastIndexOf(':')
      const stepId = separator >= 0 ? key.slice(0, separator) : key
      if (live.has(stepId)) next[key] = value
    }
    return next
  }
  jsonDrafts.value = keep(jsonDrafts.value)
  jsonError.value = keep(jsonError.value)
}

function commit(steps: PreHookStep[]): void {
  const normalized = normalizePreHookSteps(steps)
  pruneDrafts(normalized)
  emit('update:modelValue', normalized)
}

function addStep(): void {
  commit([...props.modelValue, createPreHookStep(props.modelValue)])
}

function removeStep(index: number): void {
  commit(props.modelValue.filter((_, current) => current !== index))
}

function move(index: number, delta: number): void {
  commit(movePreHookStep(props.modelValue, index, delta))
}

function toggle(index: number): void {
  commit(togglePreHookStep(props.modelValue, index))
}

function update(index: number, patch: Partial<PreHookStep>): void {
  commit(props.modelValue.map((item, current) => (current === index ? { ...item, ...patch } : item)))
}

function draftKey(index: number, field: string): string {
  const stepId = props.modelValue[index]?.step_id || String(index)
  return `${stepId}:${field}`
}

function fieldJson(index: number, field: 'headers' | 'cookies' | 'body' | 'extract'): string {
  const key = draftKey(index, field)
  if (key in jsonDrafts.value) return jsonDrafts.value[key]
  return JSON.stringify(props.modelValue[index]?.[field] ?? {}, null, 2)
}

function onJsonInput(index: number, field: 'headers' | 'cookies' | 'body' | 'extract', text: string): void {
  const key = draftKey(index, field)
  jsonDrafts.value = { ...jsonDrafts.value, [key]: text }
  try {
    const parsed = JSON.parse(text)
    if (field !== 'body' && (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed))) {
      throw new Error('必须是 JSON 对象')
    }
    jsonError.value = { ...jsonError.value, [key]: '' }
    update(index, { [field]: parsed } as Partial<PreHookStep>)
  } catch {
    jsonError.value = { ...jsonError.value, [key]: 'JSON 格式不合法，暂未保存本次修改' }
  }
}

function extractSummary(value: string | ExtractRule): string {
  return typeof value === 'string' ? `body · ${value}` : `${value.source} · ${value.expr}`
}
</script>

<template>
  <div class="pipeline">
    <div class="pipeline-head">
      <div>
        <p class="pipeline-title">多步前置鉴权链</p>
        <p class="pipeline-hint">
          按顺序执行登录、建会话与主对话，单次执行内自动复用 Cookie。
        </p>
      </div>
      <div class="flex items-center gap-2">
        <TemplateVariableTips
          :groups="pipelineTipGroups"
          title="鉴权流水线可用变量与表达式"
          subtitle="可用于各步骤的 path / headers / cookies / body / skip_if，后续步骤可引用前序步骤 extract 提取的变量"
        />
        <button type="button" class="btn-ghost" :disabled="disabled" @click="addStep">+ 添加步骤</button>
      </div>
    </div>

    <div v-if="!modelValue.length" class="pipeline-empty">
      尚未配置多步鉴权链；如只需单步换 Token，可使用上方的单步前置接口。
    </div>

    <div v-for="(step, index) in modelValue" :key="step.step_id || index" class="pipeline-step">
      <div class="step-head">
        <span class="step-no">#{{ index + 1 }}</span>
        <input
          class="input step-id"
          :value="step.step_id"
          placeholder="step_id（唯一）"
          :disabled="disabled"
          @input="update(index, { step_id: ($event.target as HTMLInputElement).value })"
        />
        <input
          class="input step-name"
          :value="step.name"
          placeholder="步骤名称（如 ToC 登录）"
          :disabled="disabled"
          @input="update(index, { name: ($event.target as HTMLInputElement).value })"
        />
        <label class="step-enable">
          <input
            type="checkbox"
            :checked="step.enabled !== false"
            :disabled="disabled"
            @change="toggle(index)"
          />
          启用
        </label>
        <span class="sp" />
        <button type="button" class="mini" :disabled="disabled || index === 0" @click="move(index, -1)">上移</button>
        <button
          type="button"
          class="mini"
          :disabled="disabled || index === modelValue.length - 1"
          @click="move(index, 1)"
        >
          下移
        </button>
        <button type="button" class="mini danger" :disabled="disabled" @click="removeStep(index)">删除</button>
      </div>

      <div class="step-grid">
        <label class="fld">
          <span>方法</span>
          <select
            class="input"
            :value="step.method"
            :disabled="disabled"
            @change="update(index, { method: ($event.target as HTMLSelectElement).value as PreHookStep['method'] })"
          >
            <SelectButton />
            <option v-for="method in ['GET', 'POST', 'PUT', 'PATCH', 'DELETE']" :key="method" :value="method">
              {{ method }}
            </option>
          </select>
        </label>
        <label class="fld">
          <span>独立 base_url（可选）</span>
          <input
            class="input"
            :value="step.base_url ?? ''"
            placeholder="https://sso.internal.example（留空用环境地址）"
            :disabled="disabled"
            @input="update(index, { base_url: ($event.target as HTMLInputElement).value || null })"
          />
        </label>
        <label class="fld wide">
          <span>请求路径（支持 &#123;&#123;var&#125;&#125; 模板）</span>
          <input
            class="input"
            :value="step.path"
            placeholder="/api/toc/login"
            :disabled="disabled"
            @input="update(index, { path: ($event.target as HTMLInputElement).value })"
          />
        </label>
        <label class="fld wide">
          <span>skip_if（Jinja2 布尔表达式）</span>
          <input
            class="input"
            :value="step.skip_if ?? ''"
            placeholder="auth_token is defined and auth_token"
            :disabled="disabled"
            @input="update(index, { skip_if: ($event.target as HTMLInputElement).value || null })"
          />
        </label>
        <label class="fld">
          <span>跨主机 Cookie 桥接</span>
          <select
            class="input"
            :value="step.forward_cookies_across_hosts === false ? 'off' : 'on'"
            :disabled="disabled"
            @change="update(index, { forward_cookies_across_hosts: ($event.target as HTMLSelectElement).value === 'on' })"
          >
            <SelectButton />
            <option value="on">开启（默认）</option>
            <option value="off">关闭</option>
          </select>
        </label>
      </div>

      <div class="step-json-grid">
        <label class="fld">
          <span>headers（JSON 对象）</span>
          <textarea
            class="input mono"
            rows="3"
            :value="fieldJson(index, 'headers')"
            :disabled="disabled"
            @input="onJsonInput(index, 'headers', ($event.target as HTMLTextAreaElement).value)"
          />
          <span v-if="jsonError[draftKey(index, 'headers')]" class="err">{{ jsonError[draftKey(index, 'headers')] }}</span>
        </label>
        <label class="fld">
          <span>cookies（JSON 对象）</span>
          <textarea
            class="input mono"
            rows="3"
            :value="fieldJson(index, 'cookies')"
            :disabled="disabled"
            @input="onJsonInput(index, 'cookies', ($event.target as HTMLTextAreaElement).value)"
          />
          <span v-if="jsonError[draftKey(index, 'cookies')]" class="err">{{ jsonError[draftKey(index, 'cookies')] }}</span>
        </label>
        <label class="fld">
          <span>body（JSON，支持模板）</span>
          <textarea
            class="input mono"
            rows="3"
            :value="fieldJson(index, 'body')"
            :disabled="disabled"
            @input="onJsonInput(index, 'body', ($event.target as HTMLTextAreaElement).value)"
          />
          <span v-if="jsonError[draftKey(index, 'body')]" class="err">{{ jsonError[draftKey(index, 'body')] }}</span>
        </label>
        <label class="fld">
          <span>extract（变量 → JSONPath / 三元规则）</span>
          <textarea
            class="input mono"
            rows="3"
            :value="fieldJson(index, 'extract')"
            :disabled="disabled"
            @input="onJsonInput(index, 'extract', ($event.target as HTMLTextAreaElement).value)"
          />
          <span v-if="jsonError[draftKey(index, 'extract')]" class="err">{{ jsonError[draftKey(index, 'extract')] }}</span>
          <span class="extract-hint">
            <template v-for="(rule, name) in step.extract" :key="name">
              <code>{{ name }}</code> {{ extractSummary(rule) }}；
            </template>
            <span v-if="!Object.keys(step.extract ?? {}).length">例：{"auth_token": {"source":"body","expr":"$.data.token"}}</span>
          </span>
        </label>
      </div>
    </div>
  </div>
</template>

<style scoped>
.pipeline { border: 1px solid #e5e7eb; border-radius: 12px; padding: 12px; background: #fbfbfd; }
.pipeline-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; margin-bottom: 10px; }
.pipeline-title { font-size: 13px; font-weight: 600; color: #111827; }
.pipeline-hint { margin-top: 2px; font-size: 10.5px; color: #6b7280; line-height: 1.5; }
.pipeline-empty { font-size: 11px; color: #9ca3af; padding: 8px 0; }
.pipeline-step { border: 1px solid #e8eaf0; border-radius: 10px; background: #fff; padding: 10px; margin-top: 10px; }
.step-head { display: flex; align-items: center; gap: 7px; flex-wrap: wrap; }
.step-no { font-family: Consolas, monospace; font-size: 10px; color: #4f46e5; background: #eef2ff; border-radius: 5px; padding: 1px 6px; }
.step-id { max-width: 150px; }
.step-name { max-width: 220px; }
.step-enable { display: inline-flex; align-items: center; gap: 4px; font-size: 11px; color: #374151; }
.sp { flex: 1; }
.mini { border: 1px solid #e5e7eb; background: #fff; border-radius: 6px; padding: 1px 7px; font-size: 10px; color: #6b7280; cursor: pointer; }
.mini:hover { color: #4f46e5; border-color: #c7d2fe; }
.mini.danger:hover { color: #be123c; border-color: #fecdd3; }
.mini:disabled { opacity: 0.45; cursor: default; }
.step-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; margin-top: 9px; }
.step-json-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; margin-top: 8px; }
.fld { display: flex; flex-direction: column; gap: 3px; font-size: 10.5px; color: #4b5563; }
.fld.wide { grid-column: span 2; }
.mono { font-family: Consolas, monospace; font-size: 10.5px; }
.err { color: #be123c; font-size: 10px; }
.extract-hint { color: #6b7280; font-size: 9.5px; line-height: 1.5; }
.extract-hint code { background: #f1f5f9; border-radius: 4px; padding: 0 4px; }
@media (max-width: 860px) {
  .step-grid, .step-json-grid { grid-template-columns: 1fr; }
  .fld.wide { grid-column: span 1; }
}
</style>
