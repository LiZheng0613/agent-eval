<script setup lang="ts">
import { reactive } from 'vue'
import type {
  CaseColumnConfig,
  CaseFieldDefinition,
  CaseFieldDefinitionPayload,
  CaseFieldType,
} from '../../types'

defineProps<{
  fields: CaseFieldDefinition[]
  columns: CaseColumnConfig[]
  canUpdate: boolean
}>()

const emit = defineEmits<{
  (event: 'close'): void
  (event: 'toggle-column', key: string): void
  (event: 'pin-column', key: string): void
  (event: 'reorder-column', key: string, delta: number): void
  (event: 'create-field', payload: CaseFieldDefinitionPayload): void
  (event: 'delete-field', id: number): void
}>()

const form = reactive<{
  key: string
  label: string
  field_type: CaseFieldType
  applies_to: CaseFieldDefinitionPayload['applies_to']
  optionsText: string
  show_in_list: boolean
}>({
  key: '',
  label: '',
  field_type: 'TEXT',
  applies_to: 'ALL',
  optionsText: '',
  show_in_list: true,
})

function submit(): void {
  if (!form.key.trim() || !form.label.trim()) return
  const options = form.optionsText
    .split('\n')
    .map((line) => line.trim())
    .filter(Boolean)
    .map((line) => {
      const [value, label] = line.split('|').map((item) => item.trim())
      return { value: value || label, label: label || value }
    })
  emit('create-field', {
    key: form.key.trim(),
    label: form.label.trim(),
    field_type: form.field_type,
    applies_to: form.applies_to,
    options: options.length ? options : null,
    show_in_list: form.show_in_list,
  })
  form.key = ''
  form.label = ''
  form.optionsText = ''
}
</script>

<template>
  <div class="case-drawer-overlay" @click.self="emit('close')">
    <section class="case-drawer case-field-drawer">
      <header class="case-drawer__head">
        <h3>字段与列配置</h3>
        <button class="case-icon-btn" @click="emit('close')">×</button>
      </header>

      <div class="case-drawer__body">
        <div class="case-drawer__section-title">表格列</div>
        <div v-for="column in columns" :key="column.key" class="case-field-row">
          <label class="case-field-row__toggle">
            <input
              type="checkbox"
              :checked="column.visible"
              @change="emit('toggle-column', column.key)"
            />
            <span>{{ column.label }}</span>
          </label>
          <button class="case-icon-btn" :class="{ 'is-on': column.pinned }" title="固定列" @click="emit('pin-column', column.key)">
            📌
          </button>
          <button class="case-icon-btn" title="上移" @click="emit('reorder-column', column.key, -1)">↑</button>
          <button class="case-icon-btn" title="下移" @click="emit('reorder-column', column.key, 1)">↓</button>
        </div>

        <div class="case-drawer__section-title">自定义字段</div>
        <div v-for="field in fields" :key="field.id" class="case-field-row">
          <span class="case-field-row__label">{{ field.label }}</span>
          <span class="case-badge-soft">{{ field.field_type }}</span>
          <span v-if="field.required" class="case-badge-soft">必填</span>
          <button
            v-if="canUpdate && !field.is_system"
            class="case-icon-btn"
            title="软删除字段"
            @click="emit('delete-field', field.id)"
          >
            🗑
          </button>
        </div>

        <template v-if="canUpdate">
          <div class="case-drawer__section-title">新建自定义字段</div>
          <div class="case-form-grid">
            <label>字段 key<input v-model="form.key" placeholder="business_line" /></label>
            <label>展示名称<input v-model="form.label" placeholder="业务线" /></label>
            <label>
              类型
              <select v-model="form.field_type">
                <option v-for="type in (['TEXT', 'TEXTAREA', 'NUMBER', 'SELECT', 'MULTI_SELECT', 'DATE', 'DATETIME', 'USER', 'URL', 'BOOLEAN'] as const)" :key="type" :value="type">
                  {{ type }}
                </option>
              </select>
            </label>
            <label>
              适用范围
              <select v-model="form.applies_to">
                <option value="ALL">全部</option>
                <option value="SINGLE">单轮</option>
                <option value="STATIC_MULTI">静态多轮</option>
                <option value="DYNAMIC_MULTI">动态多轮</option>
              </select>
            </label>
            <label v-if="form.field_type === 'SELECT' || form.field_type === 'MULTI_SELECT'" class="case-form-grid__full">
              选项（每行 value|label）
              <textarea v-model="form.optionsText" rows="3" />
            </label>
            <label class="case-form-grid__full case-field-row__toggle">
              <input v-model="form.show_in_list" type="checkbox" />
              <span>默认加入表格列</span>
            </label>
          </div>
          <button class="case-toolbar-btn case-toolbar-btn--primary" @click="submit">创建字段</button>
        </template>
      </div>
    </section>
  </div>
</template>