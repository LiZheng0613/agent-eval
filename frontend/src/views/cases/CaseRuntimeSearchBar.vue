<script setup lang="ts">
import type { CaseFilterDescriptor, CaseRuntimeFilters } from '../../types'
import SelectButton from '../../components/SelectButton.vue'

const props = defineProps<{
  filters: CaseRuntimeFilters
  descriptors: CaseFilterDescriptor[]
  presetRules: Array<{ label: string; value: string }>
  activeTag: string
  hasRuntimeInput: boolean
}>()

const emit = defineEmits<{
  (event: 'update-field', key: string, value: string | string[]): void
  (event: 'clear-runtime'): void
  (event: 'clear-tag'): void
}>()

function valueOf(key: string): string {
  if (key === 'keyword') return props.filters.keyword
  if (key === 'exec_env_id') return props.filters.execEnvId ? String(props.filters.execEnvId) : ''
  if (key === 'exec_status') return props.filters.execStatus
  if (key === 'case_tier') return props.filters.caseTier
  if (key === 'priority') return props.filters.priority
  if (key === 'status') return props.filters.status
  if (key === 'owner') return props.filters.owner
  if (key === 'risk_level') return props.filters.riskLevel
  if (key === 'tag') return props.filters.tag
  if (key === 'case_type') {
    const value = props.filters.customFilters.case_type
    return typeof value === 'string' ? value : ''
  }
  if (key.startsWith('custom:')) {
    const value = props.filters.customFilters[key.slice(7)]
    return value === null || value === undefined || Array.isArray(value)
      ? ''
      : String(value)
  }
  return ''
}

function valuesOf(key: string): string[] {
  const value = props.filters.customFilters[key.slice(7)]
  if (Array.isArray(value)) return value.map((item) => String(item))
  return value === null || value === undefined || value === '' ? [] : [String(value)]
}

function onMultiChange(key: string, event: Event): void {
  const selected = Array.from(
    (event.target as HTMLSelectElement).selectedOptions,
    (option) => option.value,
  ).filter((value) => value !== '')
  emit('update-field', key, selected)
}
</script>

<template>
  <div
    v-if="descriptors.length || presetRules.length || activeTag"
    class="case-runtime-bar"
  >
    <template v-for="descriptor in descriptors" :key="descriptor.key">
      <div v-if="descriptor.control === 'text' && descriptor.key === 'keyword'" class="case-search-box">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
          <circle cx="11" cy="11" r="7" />
          <path d="m20 20-3.2-3.2" />
        </svg>
        <input
          :value="valueOf(descriptor.key)"
          :placeholder="descriptor.placeholder || '搜索…'"
          @input="emit('update-field', descriptor.key, ($event.target as HTMLInputElement).value)"
        />
      </div>
      <input
        v-else-if="descriptor.control === 'text'"
        class="input case-slim-input"
        :value="valueOf(descriptor.key)"
        :placeholder="descriptor.placeholder || `输入${descriptor.label}…`"
        @input="emit('update-field', descriptor.key, ($event.target as HTMLInputElement).value)"
      />
      <select
        v-else-if="descriptor.control === 'multi'"
        multiple
        class="input case-slim-select"
        @change="onMultiChange(descriptor.key, $event)"
      >
        <option
          v-for="option in descriptor.options ?? []"
          :key="option.value"
          :value="option.value"
          :selected="valuesOf(descriptor.key).includes(option.value)"
        >
          {{ option.label }}
        </option>
      </select>
      <select
        v-else
        class="input case-slim-select"
        :value="valueOf(descriptor.key)"
        @change="emit('update-field', descriptor.key, ($event.target as HTMLSelectElement).value)"
      >
        <SelectButton />
        <option
          v-for="option in descriptor.options ?? []"
          :key="option.value"
          :value="option.value"
        >
          {{ option.label }}
        </option>
      </select>
    </template>

    <div class="case-runtime-pills">
      <span v-for="rule in presetRules" :key="rule.label" class="case-filter-pill">
        视图预置 · {{ rule.label }}: {{ rule.value }}
      </span>
      <span v-if="activeTag" class="case-filter-pill">
        标签: #{{ activeTag }}
        <button type="button" aria-label="清除标签筛选" @click="emit('clear-tag')">×</button>
      </span>
      <button
        v-if="hasRuntimeInput"
        type="button"
        class="case-toolbar-btn case-toolbar-btn--xs"
        @click="emit('clear-runtime')"
      >
        清空搜索
      </button>
    </div>
  </div>
</template>
