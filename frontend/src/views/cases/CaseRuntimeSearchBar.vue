<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue'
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

// 多选扩展字段用紧凑下拉面板，避免原生 multiple select 撑成多行列表框。
const openMulti = ref<string | null>(null)

function toggleMulti(key: string): void {
  openMulti.value = openMulti.value === key ? null : key
}

function onDocPointerDown(event: Event): void {
  const target = event.target as Element | null
  if (target && target.closest('.case-multi-select')) return
  openMulti.value = null
}

onMounted(() => document.addEventListener('pointerdown', onDocPointerDown, true))
onBeforeUnmount(() => document.removeEventListener('pointerdown', onDocPointerDown, true))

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

function multiOptions(key: string) {
  return (props.descriptors.find((item) => item.key === key)?.options ?? []).filter(
    (option) => option.value !== '',
  )
}

function multiSummary(key: string): string {
  const selected = valuesOf(key)
  const options = multiOptions(key)
  if (!selected.length) {
    return props.descriptors.find((item) => item.key === key)?.options?.[0]?.label ?? '全部'
  }
  if (selected.length === 1) {
    return options.find((option) => option.value === selected[0])?.label ?? selected[0]
  }
  return `已选 ${selected.length} 项`
}

function toggleMultiValue(key: string, value: string): void {
  const current = valuesOf(key)
  const next = current.includes(value)
    ? current.filter((item) => item !== value)
    : [...current, value]
  emit('update-field', key, next)
}

function clearMulti(key: string): void {
  emit('update-field', key, [])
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
      <div v-else-if="descriptor.control === 'multi'" class="case-multi-select">
        <button
          type="button"
          class="input case-multi-trigger"
          :class="{ 'is-open': openMulti === descriptor.key }"
          :aria-expanded="openMulti === descriptor.key"
          aria-haspopup="listbox"
          @click="toggleMulti(descriptor.key)"
        >
          <span class="case-multi-trigger__label">{{ multiSummary(descriptor.key) }}</span>
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <path d="m6 9 6 6 6-6" />
          </svg>
        </button>
        <div
          v-if="openMulti === descriptor.key"
          class="case-multi-panel"
          role="listbox"
          aria-multiselectable="true"
        >
          <button
            v-for="option in multiOptions(descriptor.key)"
            :key="option.value"
            type="button"
            class="case-multi-option"
            :class="{ 'is-on': valuesOf(descriptor.key).includes(option.value) }"
            role="option"
            :aria-selected="valuesOf(descriptor.key).includes(option.value)"
            @click="toggleMultiValue(descriptor.key, option.value)"
          >
            <span class="case-multi-box" :class="{ 'is-checked': valuesOf(descriptor.key).includes(option.value) }">
              <svg v-if="valuesOf(descriptor.key).includes(option.value)" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                <path d="m5 12 4 4L19 6" />
              </svg>
            </span>
            <span class="case-multi-option__label">{{ option.label }}</span>
          </button>
          <button
            v-if="valuesOf(descriptor.key).length"
            type="button"
            class="case-multi-clear"
            @click="clearMulti(descriptor.key)"
          >
            清空选择
          </button>
        </div>
      </div>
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
